"""Probe and download one HLS rendition from a browser request."""

import errno
import json
import os
import re
import subprocess
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit

import certifi

from .core import Choice, FormatExpired, UserError, safe_text
from .curl_request import parse_request as parse_request
from .hls_diagnostics import failure, ffmpeg_failure
from .hls_playlist import Variant, read_playlist, source_for, variants_from_playlist
from .i18n import t
from .media import check_source, process, rate, verify, video_duration
from .storage import sync_file


def output_stem(value: str) -> str:
    value = value.strip()
    if value.lower().endswith(".mp4"):
        value = value[:-4].rstrip()
    if (
        not value
        or value.startswith(".")
        or safe_text(value) != value
        or re.search(r'[<>:"/\\|?*]', value)
        or len(value.encode("utf-8")) > 180
    ):
        raise UserError(t("hls.invalid_filename"))
    return value


def input_args(source: dict, executable: str, fds, *, transfer: bool = False) -> list[str]:
    parsed = urlsplit(source["url"])
    args = [
        "-f",
        "hls",
        "-protocol_whitelist",
        "http,https,tcp,tls,crypto,httpproxy",
        "-rw_timeout",
        "45000000" if transfer else "20000000",
        # FFmpeg counts failed segment attempts toward its playlist reload limit.
        "-max_reload",
        "12" if transfer else "3",
    ]
    if transfer:
        args += [
            "-seg_max_retry",
            "3",
            "-reconnect",
            "1",
            "-reconnect_on_network_error",
            "1",
            "-reconnect_on_http_error",
            "408,429,5xx",
            "-reconnect_delay_max",
            "5",
            "-reconnect_max_retries",
            "3",
        ]
    if parsed.scheme == "https":
        args += ["-tls_verify", "1", "-ca_file", certifi.where()]
    if source["headers"]:
        args += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in source["headers"].items())]
    if source["cookies"]:
        host = parsed.hostname
        if parsed.netloc != host:
            # FFmpeg 9.1 matches cookies against the hostname. Older versions
            # match against the HTTP Host header, including any explicit port.
            version = run([executable, "-version"], fds, timeout=5)
            linked = re.search(
                rb"(?m)^libavformat\s+\d+\.\s*\d+\.\d+\s*/\s*(\d+)\.\s*(\d+)", version
            )
            if not linked or tuple(map(int, linked.groups())) < (63, 16):
                host = parsed.netloc
        scope = f"; path=/; domain={host}"
        if parsed.scheme == "https":
            scope += "; secure"
        args += ["-cookies", "\n".join(cookie + scope for cookie in source["cookies"])]
    return args + ["-i", source["url"]]


def run(args, fds, *, timeout=None, on_line=None) -> bytes:
    env = os.environ.copy()
    env.pop("FFREPORT", None)
    try:
        # Send diagnostics to a private file so FFmpeg can write progress while
        # stderr is busy. Provider diagnostics can contain signed URLs.
        with tempfile.TemporaryFile() as error:
            with subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=error,
                pass_fds=fds,
                env=env,
            ) as child:
                if on_line is None:
                    try:
                        output, _ = child.communicate(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        raise
                else:
                    output = b""
                    for line in child.stdout:
                        on_line(line)
                code = child.wait()
                if code:
                    length = error.seek(0, os.SEEK_END)
                    error.seek(max(0, length - 8192))
                    raise ffmpeg_failure(error.read(8192), code)
                if on_line is not None:
                    # HLS can skip a segment and still exit successfully.
                    # Duration alone can miss a hole in the packet timeline.
                    error.seek(0)
                    for line in error:
                        if re.search(
                            rb"\[hls @ [0-9a-fx]+\] (?:Segment \d+ of playlist \d+ "
                            rb"failed too many times, skipping|skipping \d+ segments ahead)",
                            line,
                        ):
                            raise failure("hls.reason_segment")
    except subprocess.TimeoutExpired:
        raise failure("hls.reason_timeout") from None
    except OSError as exc:
        key = "not_enough_disk_space" if exc.errno == errno.ENOSPC else "hls.reason_ffmpeg_start"
        raise failure(key) from None
    return output


def probe_rendition(source, url, ffprobe, fds, *, timeout=60):
    try:
        info = json.loads(
            run(
                [
                    ffprobe,
                    "-v",
                    "error",
                    *input_args(source_for(source, url), ffprobe, fds),
                    "-show_streams",
                    "-show_format",
                    "-of",
                    "json",
                ],
                fds,
                timeout=timeout,
            )
        )
        if not isinstance(info.get("streams"), list) or not isinstance(info.get("format"), dict):
            raise ValueError
        return info
    except (AttributeError, ValueError):
        raise failure("hls.reason_probe_output") from None


def picture_streams(info):
    return [
        stream
        for stream in info["streams"]
        if stream["codec_type"] == "video" and not stream.get("disposition", {}).get("attached_pic")
    ]


def audio_stream(info):
    return max(
        (stream for stream in info["streams"] if stream["codec_type"] == "audio"),
        key=lambda stream: stream.get("disposition", {}).get("default", 0),
        default=None,
    )


def measured_choice(variant_id, variant, video, audio):
    fps = rate(video) or rate({"r_frame_rate": video.get("r_frame_rate")})
    width, height = video.get("width", 0), video.get("height", 0)
    if min(width, height, fps) <= 0 or width % 2 or height % 2:
        raise UserError(t("hls.no_variants"))
    transcode = video.get("codec_name") != "h264" or video.get("pix_fmt") != "yuv420p"
    choice = Choice(
        variant_id,
        None,
        width,
        height,
        fps,
        transcode or bool(audio and audio.get("codec_name") != "aac"),
        None,
        False,
        audio is not None or variant.audio_url is not None,
    )
    check_source(video | {"avg_frame_rate": str(fps)}, choice.to_dict())
    return choice


def probe_missing(source, variants, ffprobe, fds, emit):
    counts = Counter(v.video_url for v in variants if not v.has_video_metadata)
    if not counts:
        return {}, None
    total = sum(counts.values())
    progress = {"stage": "stage.hls_probe_variants", "total": total}
    emit(progress | {"done": 0})
    deadline = time.monotonic() + 60

    def probe(url):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise failure("hls.reason_timeout")
        return probe_rendition(source, url, ffprobe, fds, timeout=remaining)

    done = 0
    probes = {}
    first_error = None
    with ThreadPoolExecutor(max_workers=min(4, len(counts))) as pool:
        jobs = {pool.submit(probe, url): url for url in counts}
        for job in as_completed(jobs):
            url = jobs[job]
            try:
                probes[url] = job.result()
            except UserError as exc:
                first_error = first_error or exc
            done += counts[url]
            emit(progress | {"done": done, "finished": done == total})
    return probes, first_error


def inspect(source, ffprobe, fds, emit):
    emit({"stage": "stage.hls_read_playlist"})
    base, lines = read_playlist(source)
    variants = variants_from_playlist(base, lines, media_url=source["url"])
    probes, first_error = probe_missing(source, variants, ffprobe, fds, emit)
    choices = {}
    for index, variant in enumerate(variants):
        variant_id = str(index)
        available = []
        if variant.has_video_metadata:
            available.append(
                (
                    Choice(
                        variant_id,
                        None,
                        variant.width,
                        variant.height,
                        variant.fps,
                        False,
                        None,
                        False,
                        bool(variant.audio_url),
                    ),
                    None,
                )
            )
        elif (info := probes.get(variant.video_url)) is not None:
            audio = audio_stream(info)
            for video in picture_streams(info):
                try:
                    available.append(
                        (
                            measured_choice(variant_id, variant, video, audio),
                            video_duration(info, video),
                        )
                    )
                except UserError as exc:
                    first_error = first_error or exc
        for choice, duration in available:
            if choice.width % 2 or choice.height % 2:
                continue
            previous = choices.get(choice.key)
            if previous is None or (choice.has_audio, not choice.transcode) > (
                previous[0].has_audio,
                not previous[0].transcode,
            ):
                choices[choice.key] = (choice, variant, duration)
    if not choices:
        raise first_error or UserError(t("hls.no_variants"))
    ordered = sorted(
        choices.values(), key=lambda item: (item[0].resolution, item[0].fps), reverse=True
    )
    return {
        "title": t("mode.hls"),
        "duration": ordered[0][2] if len(variants) == 1 else None,
        "choices": [choice.to_dict() for choice, _, _ in ordered],
        "variants": {choice.video_id: asdict(variant) for choice, variant, _ in ordered},
    }


def verify_selection(source, variant, selected, ffmpeg, ffprobe, fds):
    info = probe_rendition(source, variant.video_url, ffprobe, fds)
    candidates = [
        video
        for video in picture_streams(info)
        if (video.get("width"), video.get("height")) == (selected.width, selected.height)
    ]
    if not candidates:
        raise FormatExpired(t("hls.selection_changed"))
    video = min(candidates, key=lambda stream: abs(rate(stream) - selected.fps))
    duration = video_duration(info, video)
    if variant.audio_url:
        audio = audio_stream(probe_rendition(source, variant.audio_url, ffprobe, fds))
        if not audio:
            raise FormatExpired(t("the_actual_audio_streams_differ_from_the_selection_no_output"))
    else:
        audio = audio_stream(info)
    choice = measured_choice(selected.video_id, variant, video, audio)
    tolerance = max(0.06, selected.fps * 0.002)
    # FRAME-RATE in the master is an upper bound. For a probed option both
    # values are measured, so require agreement in either direction.
    if choice.fps - selected.fps > tolerance or (
        not variant.has_video_metadata and abs(choice.fps - selected.fps) > tolerance
    ):
        raise FormatExpired(t("hls.selection_changed"))
    inputs = input_args(source_for(source, variant.video_url), ffmpeg, fds, transfer=True)
    if variant.audio_url:
        # Align the alternate audio to the selected video's HLS timestamps.
        inputs += [
            "-isync",
            "0",
            *input_args(source_for(source, variant.audio_url), ffmpeg, fds, transfer=True),
        ]
    maps = ["-map", f"0:{video['index']}"]
    if audio:
        audio_input = 1 if variant.audio_url else 0
        maps += ["-map", f"{audio_input}:{audio['index']}"]
    return choice, duration, inputs, maps


def work(request, emit):
    fds = tuple(request["pass_fds"])
    source = request["hls"]
    ffmpeg, ffprobe = request["ffmpeg"], request["ffprobe"]
    if request["operation"] == "inspect_hls":
        return inspect(source, ffprobe, fds, emit)
    emit({"stage": "stage.hls_verify_selection"})
    variant = Variant(**request["variant"])
    choice, duration, inputs, maps = verify_selection(
        source, variant, Choice(**request["choice"]), ffmpeg, ffprobe, fds
    )
    stem = output_stem(request["filename"])
    directory = Path(request["directory"])
    # Use FFmpeg's direct MP4 stream-copy path for compatible single inputs.
    # Other streams still need a flexible intermediate for normalization.
    extension = "mkv" if variant.audio_url else "nut" if choice.transcode else "mp4"
    media = directory / f"hls.{extension}"
    output = directory / "verified.mp4"
    progress = {"stage": "stage.downloading_video", "total": duration}
    done = 0.0

    def download_progress(line):
        nonlocal done
        key, _, value = line.partition(b"=")
        if key != b"out_time_us":
            return
        try:
            seconds = int(value) / 1_000_000
        except ValueError:
            return
        if seconds > done:
            done = seconds
            emit(progress | {"done": done})

    emit(progress | {"done": done})
    run(
        [
            ffmpeg,
            "-hide_banner",
            "-v",
            "warning",
            "-nostdin",
            "-n",
            "-xerror",
            *inputs,
            *maps,
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-c",
            "copy",
            "-progress",
            "pipe:1",
            "-stats_period",
            "0.2",
            "-nostats",
            str(media),
        ],
        fds,
        on_line=download_progress,
    )
    emit(progress | {"done": duration, "finished": True})
    details = choice.to_dict()
    original = process(
        media,
        None,
        output,
        details,
        duration,
        ffmpeg,
        ffprobe,
        emit,
        fds,
        report_remux_progress=True,
        diagnose=ffmpeg_failure,
    )
    emit({"stage": "stage.verifying_file"})
    actual = verify(
        output, details, duration, original, ffmpeg, ffprobe, fds, diagnose=ffmpeg_failure
    )
    emit({"stage": "stage.saving_downloads", "done": 0, "total": 1})
    try:
        sync_file(output)
    except OSError as exc:
        key = (
            "not_enough_disk_space"
            if exc.errno == errno.ENOSPC
            else "unable_to_save_the_output_to_downloads_existing_files_were"
        )
        raise UserError(t(key)) from None
    return {"title": stem, "stem": stem, "duration": actual}
