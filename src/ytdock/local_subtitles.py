"""Local UTF-8 SRT validation and burning without translation or resegmentation."""

import re
from pathlib import Path

from .compression import identity, unchanged
from .compression import inspect as inspect_video
from .core import UserError, filename
from .i18n import t
from .subtitles import (
    TIMING_LINE_RE,
    SubtitleCue,
    bound_timeline,
    duration_milliseconds,
    format_srt_timestamp,
    parse_subtitle_timestamp,
    write_srt,
)


def prepare(path, target, duration, emit):
    if path.suffix.lower() != ".srt":
        raise UserError(t("local_subtitles.invalid"))
    before = identity(path)
    if before[2] > 20_000_000:
        raise UserError(t("local_subtitles.invalid"))
    try:
        content = path.read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    except (UnicodeError, OSError):
        raise UserError(t("local_subtitles.invalid")) from None
    blocks = re.split(r"\n[ \t]*\n", content.strip())
    cues = []
    previous = 0
    for block in blocks:
        lines = block.splitlines()
        if len(lines) < 3 or not lines[0].strip().isdigit():
            raise UserError(t("local_subtitles.invalid"))
        timing = TIMING_LINE_RE.fullmatch(lines[1].strip())
        text = "\n".join(lines[2:])
        if (
            not timing
            or not text.strip()
            or "{\\" in text
            or any(ord(c) < 32 and c != "\n" for c in text)
        ):
            raise UserError(t("local_subtitles.invalid"))
        start, end = (
            parse_subtitle_timestamp(timing["start"]),
            parse_subtitle_timestamp(timing["end"]),
        )
        if start < previous:
            raise UserError(t("local_subtitles.overlap"))
        cues.append(SubtitleCue(start, end, text))
        previous = end
    last_end = max((cue.end_ms for cue in cues), default=0)
    duration_ms = duration_milliseconds(duration)
    adjusted = bound_timeline(cues, duration_ms)
    shortened_ms = max(0, last_end - duration_ms)
    write_srt(target, cues)
    if identity(path) != before:
        raise UserError(t("the_source_has_changed_or_is_unreadable_enter_it_again"))
    if adjusted:
        emit(
            {
                "notice": t(
                    "subtitle.tail_adjusted",
                    count=adjusted,
                    milliseconds=shortened_ms,
                    duration=format_srt_timestamp(duration_ms),
                )
            }
        )
    return {
        "path": str(path),
        "identity": before,
        "count": len(cues),
        "adjusted": adjusted,
        "shortened_ms": shortened_ms,
    }


def preflight(directory, info, ffmpeg, ffprobe, pass_fds=()):
    from .burn import capabilities, render_samples

    capabilities(ffmpeg, ffprobe, directory, pass_fds)
    blocks = (directory / "captions.srt").read_text().strip().split("\n\n")
    # Every distinct cue is checked, including CJK, multiline text and long translated lines.
    texts = list(dict.fromkeys("\n".join(b.splitlines()[2:]) for b in blocks))
    choice = info["choice"]
    for start in range(0, len(texts), 512):
        if not render_samples(
            directory,
            texts[start : start + 512],
            choice["width"],
            choice["height"],
            ffmpeg,
            pass_fds,
        ):
            raise UserError(t("local_subtitles.overflow"))


def inspect(video, captions, directory, ffmpeg, ffprobe, emit, pass_fds=()):
    info = inspect_video(video, ffprobe, pass_fds)
    info["captions"] = prepare(captions, directory / "captions.srt", info["duration"], emit)
    preflight(directory, info, ffmpeg, ffprobe, pass_fds)
    unchanged(info)
    unchanged(info["captions"])
    return info


def process(info, directory, ffmpeg, ffprobe, emit, pass_fds=()):
    from .burn import burn

    unchanged(info)
    unchanged(info["captions"])
    prepare(Path(info["captions"]["path"]), directory / "captions.srt", info["duration"], emit)
    preflight(directory, info, ffmpeg, ffprobe, pass_fds)
    burn(directory, info["choice"], info["duration"], ffmpeg, ffprobe, emit, pass_fds, local=info)
    unchanged(info)
    unchanged(info["captions"])
    base = filename(Path(info["path"]).stem, "local").removesuffix(" [local]")
    return {"stem": base + "_with-subtitle"}
