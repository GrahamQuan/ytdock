"""HEVC subtitle rendering, capability checks, progress and verification."""

import re
import subprocess
import time
from pathlib import Path

from .core import UserError
from .ffmpeg import codec_names, output
from .i18n import t
from .media import probe, run, verify, video_stream
from .subtitles import SubtitleCue, validate_srt, write_srt

STYLE = (
    "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,"
    "Outline=0.7,Shadow=0,WrapStyle=2"
)


def subtitle_filter(path, font_size=16):
    # Use fixed relative filenames in the private task cwd; user directory text never
    # enters FFmpeg's filter parser (which has multiple independent escaping layers).
    if path.name not in ("render-check.srt", "captions.srt"):
        raise ValueError("Unexpected subtitle filename")
    # CoreText may fall back to private PingFang HVF fonts that libass cannot read.
    # Prefer a public CJK font when installed, retaining Arial otherwise.
    font = "Arial"
    for directory in (Path.home() / "Library/Fonts", Path("/Library/Fonts")):
        if (directory / "NotoSansCJK.ttc").is_file():
            font = "Noto Sans CJK SC"
            break
    return (
        f"subtitles=filename='{path.name}':"
        f"force_style='{STYLE},FontName={font},FontSize={font_size:g}'"
    )


def render_samples(directory, texts, width, height, ffmpeg, pass_fds=()):
    # One full-size black frame per cue. bbox runs after grayscale conversion,
    # so the threshold and inclusive coordinates match the raw-frame check.
    result = sample_frames(directory, texts, width, height, ffmpeg, 16, pass_fds, boxes=True)
    boxes = re.findall(
        rb"lavfi.bbox.x1=(\d+)\nlavfi.bbox.x2=(\d+)\nlavfi.bbox.y1=(\d+)\nlavfi.bbox.y2=(\d+)",
        result.stdout,
    )
    if glyph_failure(result) or len(boxes) != len(texts) or width % 2 or height % 2:
        # Minimal FFmpeg builds may lack bbox or metadata. Recheck individually
        # for those builds and for blank frames, preserving the original errors.
        return all(
            render_sample(directory, text, width, height, ffmpeg, 16, pass_fds, strict=True)
            for text in texts
        )
    return all(inside(width, height, *map(int, box)) for box in boxes)


def inside(width, height, left, right, top, bottom):
    return left > 1 and right < width - 2 and top > 1 and bottom < height - 2


def sample_frames(directory, texts, width, height, ffmpeg, font_size, pass_fds, *, boxes):
    sample = directory / "render-check.srt"
    write_srt(sample, (SubtitleCue(i * 1000, (i + 1) * 1000, text) for i, text in enumerate(texts)))
    filters = subtitle_filter(sample, font_size) + ",format=gray"
    if boxes:
        filters += ",bbox=min_val=100,metadata=print:file=-"
    args = [
        ffmpeg,
        "-v",
        "info",
        "-nostdin",
        "-f",
        "lavfi",
        "-i",
        f"color=black:s={width}x{height}:r=1:d={len(texts)}",
        "-vf",
        filters,
        "-frames:v",
        str(len(texts)),
        "-f",
        "null" if boxes else "rawvideo",
        "-",
    ]
    return subprocess.run(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
        pass_fds=pass_fds,
        cwd=directory,
    )


def glyph_failure(result):
    log = result.stderr.lower()
    return (
        result.returncode or b"failed to find any fallback" in log or b"fontselect: failed" in log
    )


def render_sample(directory, text, width, height, ffmpeg, font_size, pass_fds=(), *, strict=False):
    result = sample_frames(
        directory, [text], width, height, ffmpeg, font_size, pass_fds, boxes=False
    )
    if strict and glyph_failure(result):
        raise UserError(t("local_subtitles.glyphs"))
    pixels = result.stdout
    if result.returncode or len(pixels) != width * height or not re.search(rb"[\x65-\xff]", pixels):
        raise UserError(t("local_subtitles.glyphs") if strict else t("subtitle.render_failed"))
    # Only the two outer rows and columns on each side can violate the margin.
    return all(
        max(edge, default=0) <= 100
        for edge in (
            pixels[: 2 * width],
            pixels[-2 * width :],
            pixels[::width],
            pixels[1::width],
            pixels[width - 2 :: width],
            pixels[width - 1 :: width],
        )
    )


def capabilities(ffmpeg, ffprobe, directory, pass_fds=()):
    if "libx265" not in codec_names(output(Path(ffmpeg), "-hide_banner", "-encoders")):
        raise UserError(t("subtitle.missing_encoder"))
    for tool in (ffmpeg, ffprobe):
        if "hevc" not in codec_names(output(Path(tool), "-hide_banner", "-decoders")):
            raise UserError(t("subtitle.missing_decoder"))
    try:
        if not render_sample(directory, "English subtitles", 320, 180, ffmpeg, 16, pass_fds):
            raise UserError(t("subtitle.render_failed"))
    except UserError:
        raise UserError(t("subtitle.render_failed")) from None


def burn(directory, choice, duration, ffmpeg, ffprobe, emit, pass_fds=(), *, local=None):
    captions = directory / "captions.srt"
    blocks = (
        captions.read_text().strip().split("\n\n") if local else validate_srt(captions, duration)
    )
    # Inspect representative longest text on a black frame, including narrow portrait frames.
    font_size = 16.0
    longest = max(("\n".join(b.splitlines()[2:]) for b in blocks), key=len)
    for _ in range(1 if local else 8):
        if render_sample(
            directory, longest, choice["width"], choice["height"], ffmpeg, font_size, pass_fds
        ):
            break
        font_size *= 0.8
    else:
        raise UserError(t("subtitle.render_failed"))
    source = Path(local["path"]) if local else directory / "verified.mp4"
    output_path = directory / "subtitled.mp4"
    source_stream = local["video"] if local else video_stream(probe(source, ffprobe, pass_fds))
    args = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-n",
        "-noautorotate",
        "-i",
        str(source),
        "-map",
        "0:v:0",
        "-map",
        "0:a?",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-vf",
        subtitle_filter(captions, font_size),
        "-c:v",
        "libx265",
        "-crf",
        "27",
        "-preset",
        "medium",
        "-tag:v",
        "hvc1",
        "-pix_fmt",
        "yuv420p",
        "-fps_mode",
        "passthrough",
        "-c:a",
        "copy",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        "-progress",
        "pipe:1",
        "-nostats",
        str(output_path),
    ]
    if local:
        from .compression import FORMATS

        input_at = args.index("-i")
        args[input_at:input_at] = ["-protocol_whitelist", "file,pipe", "-format_whitelist", FORMATS]
        args[args.index("0:v:0")] = f"0:{local['video']['index']}"
        audio = local["audio"]
        if audio is None:
            index = args.index("0:a?")
            del args[index - 1 : index + 1]
        else:
            args[args.index("0:a?")] = f"0:{audio['index']}"
            if audio.get("codec_name") != "aac":
                args[args.index("-c:a") + 1] = "aac"
                args[-1:-1] = ["-b:a", "192k"]
        if source_stream.get("color_range") == "pc":
            args[args.index("-vf") + 1] = "scale=in_range=pc:out_range=tv," + subtitle_filter(
                captions, font_size
            )
        for key, flag in (
            ("color_range", "-color_range"),
            ("color_space", "-colorspace"),
            ("color_transfer", "-color_trc"),
            ("color_primaries", "-color_primaries"),
        ):
            value = source_stream.get(key)
            if value not in (None, "unknown"):
                args[-1:-1] = [flag, "tv" if key == "color_range" else value]
    emit({"stage": "stage.burning_subtitles"})
    started = last = time.monotonic()
    with (directory / "burn-error.log").open("wb") as error:
        with subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=error,
            text=True,
            shell=False,
            pass_fds=pass_fds,
            cwd=directory,
        ) as process:
            for line in process.stdout:
                now = time.monotonic()
                if line.startswith("out_time_us=") and now - last >= 0.1:
                    try:
                        done = max(0, int(line.split("=", 1)[1])) / 1_000_000
                        event = {
                            "stage": "stage.burning_subtitles",
                            "done": done,
                            "total": duration,
                        }
                        if done > 0:
                            event["eta"] = max(0, (now - started) * (duration - done) / done)
                        emit(event)
                        last = now
                    except ValueError:
                        pass
            if process.wait():
                message = (directory / "burn-error.log").read_bytes()[-8192:]
                raise UserError(
                    t("not_enough_disk_space")
                    if b"No space left" in message
                    else t("subtitle.burn_failed")
                )
    emit({"stage": "stage.burning_subtitles", "finished": True})
    emit({"stage": "stage.verifying_subtitled"})
    verify(
        output_path,
        choice,
        duration,
        source_stream,
        ffmpeg,
        ffprobe,
        pass_fds,
        video_codec="hevc",
        video_tag="hvc1",
    )
    verify_rendered_frames(
        directory,
        choice,
        blocks,
        ffmpeg,
        font_size,
        pass_fds,
        source=source,
        source_index=source_stream.get("index", 0),
    )
    return {"font_size": font_size}


def verify_rendered_frames(
    directory, choice, blocks, ffmpeg, font_size, pass_fds=(), *, source=None, source_index=0
):
    """Compare decoded output samples against both plain and subtitle-rendered source frames."""
    import math

    from .compression import FORMATS
    from .subtitles import parse_subtitle_timestamp

    source = source or directory / "verified.mp4"
    samples = []
    for block in blocks:
        start, end = block.splitlines()[1].split(" --> ")
        start, end = parse_subtitle_timestamp(start) / 1000, parse_subtitle_timestamp(end) / 1000
        stamp = math.ceil(start * choice["fps"]) / choice["fps"] + 0.00001
        if stamp < end:
            samples.append(stamp)
    if not samples:
        raise UserError(t("subtitle.render_failed"))
    stamps = sorted({samples[0], samples[len(samples) // 2], samples[-1]})

    def frame(path, stamp, rendered=False):
        args = [
            ffmpeg,
            "-v",
            "error",
            "-nostdin",
            # Preserve subtitle times after input seeking.
            *(["-copyts"] if rendered else []),
            "-ss",
            f"{stamp:.6f}",
            "-protocol_whitelist",
            "file,pipe",
            "-format_whitelist",
            FORMATS,
            "-noautorotate",
            "-i",
            str(path),
            "-map",
            f"0:{source_index}" if path == source else "0:v:0",
        ]
        if rendered:
            args += ["-vf", subtitle_filter(directory / "captions.srt", font_size)]
        return run(
            args + ["-frames:v", "1", "-pix_fmt", "gray", "-f", "rawvideo", "-"],
            pass_fds,
            cwd=directory,
        )

    checked = 0
    for stamp in stamps:
        plain = frame(source, stamp)
        expected = frame(source, stamp, rendered=True)
        actual = frame(directory / "subtitled.mp4", stamp)
        if not (len(plain) == len(expected) == len(actual) == choice["width"] * choice["height"]):
            raise UserError(t("subtitle.render_failed"))
        mask = changed_pixels(plain, expected)
        if not mask:
            continue
        rendered_error = sum(abs(actual[i] - expected[i]) for i in mask)
        plain_error = sum(abs(actual[i] - plain[i]) for i in mask)
        if rendered_error >= plain_error:
            raise UserError(t("subtitle.render_failed"))
        checked += 1
    if not checked:
        raise UserError(t("subtitle.render_failed"))


def changed_pixels(plain, expected):
    """Skip unchanged runs in native bytes comparisons before testing individual pixels."""
    mask = []
    for start in range(0, len(plain), 256):
        left, right = plain[start : start + 256], expected[start : start + 256]
        if left != right:
            mask.extend(start + i for i, (a, b) in enumerate(zip(left, right)) if abs(a - b) > 40)
    return mask
