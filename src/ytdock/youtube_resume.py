"""Keep resumable YouTube streams outside disposable task directories."""

import hashlib
import json
import os
import re
import shutil
import stat
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

CACHE_NAME = ".ytdock-youtube-resume"
MAX_AGE = 7 * 24 * 60 * 60


def known_fragments(fmt):
    fragments = fmt.get("fragments")
    return fragments if isinstance(fragments, (list, tuple)) else ()


def stream_identity(fmt):
    if fmt is None:
        return None
    # YouTube rotates hosts, signatures and expiry times between extractions.
    url = urlsplit(fmt.get("url", ""))
    path = dict(re.findall(r"/(lmt|clen|itag)/([^/]+)", url.path))
    query = parse_qs(url.query)
    return {
        "format": [
            fmt.get(field)
            for field in (
                "format_id",
                "protocol",
                "ext",
                "vcodec",
                "acodec",
                "width",
                "height",
                "fps",
                "language",
                "filesize",
                "audio_channels",
            )
        ],
        "representation": [query.get(key, [path.get(key)])[0] for key in ("lmt", "clen", "itag")],
        "fragments": [
            [fragment.get("path"), fragment.get("duration"), fragment.get("byte_range")]
            for fragment in known_fragments(fmt)
        ],
    }


def private_directory(path):
    info = path.lstat()
    return (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and stat.S_IMODE(info.st_mode) == 0o700
    )


def expire_checkpoints(downloads: Path):
    cache = downloads / CACHE_NAME
    cutoff = time.time() - MAX_AGE
    try:
        if not private_directory(cache):
            return
        for entry in cache.iterdir():
            if (
                re.fullmatch(r"[0-9a-f]{64}", entry.name)
                and private_directory(entry)
                and entry.stat().st_mtime < cutoff
            ):
                shutil.rmtree(entry, ignore_errors=True)
    except OSError:
        # Checkpoints are optional and must not stop startup or a fresh download.
        pass


def file_size(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return 0
    return info.st_size if stat.S_ISREG(info.st_mode) else 0


def checkpoint_files(path, fmt):
    if file_size(path):
        return {path}
    partial = path.with_suffix(path.suffix + ".part")
    state = path.with_suffix(path.suffix + ".ytdl")
    size = file_size(partial)
    if not size:
        return set()
    if fmt.get("protocol") in ("http", "https"):
        expected_size = fmt.get("filesize")
        if type(expected_size) is int and 0 < expected_size < size:
            return set()
        return {partial}
    if not 0 < file_size(state) <= 8192:
        return set()
    try:
        progress = json.loads(state.read_bytes())["downloader"]
        index = progress["current_fragment"]["index"]
        count = len(known_fragments(fmt)) or progress.get("fragment_count")
        if (
            type(index) is int
            and index > 0
            and (count is None or (type(count) is int and index <= count))
        ):
            return {partial, state}
    except (ValueError, KeyError, TypeError):
        pass
    return set()


def prune_checkpoint(streams, video, audio):
    keep = checkpoint_files(streams / "video.media", video)
    if audio is not None:
        keep.update(checkpoint_files(streams / "audio.media", audio))
    for path in streams.iterdir():
        if path in keep:
            continue
        if stat.S_ISDIR(path.lstat().st_mode):
            shutil.rmtree(path)
        else:
            path.unlink()
    return bool(keep)


@contextmanager
def download_checkpoint(task: Path, info, video, audio):
    from yt_dlp.networking.exceptions import RequestError
    from yt_dlp.utils import DownloadError

    from .core import UserError

    key = hashlib.sha256(
        json.dumps(
            [
                info["id"],
                info.get("duration"),
                info.get("timestamp"),
                stream_identity(video),
                stream_identity(audio),
            ],
            sort_keys=True,
        ).encode()
    ).hexdigest()
    cache = task.parent / CACHE_NAME
    entry = cache / key
    streams = task / "streams"
    expire_checkpoints(task.parent)
    # The application instance lease serializes tasks. Move the checkpoint into
    # the current task so cancellation and crash recovery can clean it as usual.
    try:
        if private_directory(cache) and private_directory(entry):
            entry.rename(streams)
    except OSError:
        pass
    if streams.exists():
        prune_checkpoint(streams, video, audio)
    else:
        streams.mkdir(mode=0o700)
    try:
        yield streams
    except (DownloadError, RequestError, UserError):
        try:
            if prune_checkpoint(streams, video, audio):
                cache.mkdir(mode=0o700, exist_ok=True)
                if private_directory(cache):
                    os.utime(streams)
                    streams.rename(entry)
        except OSError:
            # Preserve the download error and let ordinary task cleanup run.
            pass
        raise
