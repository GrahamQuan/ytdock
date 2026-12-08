import asyncio
import functools
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from ytdock import controller, worker
from ytdock.core import UserError, choices
from ytdock.storage import PREFIX, instance_lock, recover
from ytdock.youtube_resume import CACHE_NAME, MAX_AGE, download_checkpoint


def test_real_ytdlp_single_stream_download(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"local fixture" * 1000)
    target = tmp_path / "video.media"
    original = worker.options
    monkeypatch.setattr(
        worker, "options", lambda quickjs: original(quickjs) | {"enable_file_urls": True}
    )
    events = []
    monkeypatch.setattr(worker, "emit", events.append)
    info = dict(
        id="BaW_jenozKc",
        title="Local fixture",
        duration=1,
        extractor="test",
        webpage_url="https://youtube.com/watch?v=BaW_jenozKc",
    )
    fmt = dict(
        format_id="test",
        url=source.as_uri(),
        protocol="file",
        ext="mp4",
        vcodec="avc1.640028",
        acodec="none",
    )
    worker.download_stream(info, fmt, target, "stage.downloading_video", "/unused/qjs")
    assert target.read_bytes() == source.read_bytes()
    assert events[-1]["finished"]
    assert all(event["stage"] == "stage.downloading_video" for event in events)


def test_changed_selection_requires_reselection(monkeypatch):
    from ytdock.core import FormatExpired

    metadata = dict(
        id="BaW_jenozKc",
        title="test",
        duration=1,
        formats=[
            dict(
                format_id="v",
                url="https://example.invalid",
                protocol="https",
                width=1280,
                height=720,
                fps=30,
                vcodec="avc1.640028",
                acodec="none",
            ),
        ],
    )
    monkeypatch.setattr(worker, "extract", lambda url, quickjs: metadata)
    monkeypatch.setattr(worker, "download_stream", lambda *a: pytest.fail("Must not download"))
    with pytest.raises(FormatExpired):
        worker.work(
            dict(
                operation="download",
                url="unused",
                quickjs="unused",
                choice=dict(
                    video_id="v",
                    audio_id=None,
                    width=1920,
                    height=1080,
                    fps=30,
                    transcode=False,
                    has_audio=False,
                ),
            )
        )


def test_subtitles_use_verified_duration_instead_of_metadata(tmp_path, monkeypatch):
    from ytdock import burn, subtitles
    from ytdock.core import Choice

    choice = Choice("v", None, 320, 180, 30, False, None, False, False)
    track = {"kind": "automatic", "language": "en"}
    metadata = dict(id="test", title="Test", duration=9, formats=[{"format_id": "v"}])
    monkeypatch.setattr(worker, "extract", lambda *args: metadata)
    monkeypatch.setattr(worker, "choices", lambda *args: [choice])
    monkeypatch.setattr(subtitles, "caption_track", lambda *args: track)
    monkeypatch.setattr(burn, "capabilities", lambda *args: None)
    raw = tmp_path / "original.srt"
    raw.write_text("1\n00:00:09,500 --> 00:00:10,500\nRetained beyond metadata duration\n")
    monkeypatch.setattr(subtitles, "download_caption", lambda *args: raw)
    monkeypatch.setattr(worker, "download_stream", lambda *args: None)
    monkeypatch.setattr(worker, "process", lambda *args: {})

    def verified_duration(*args, subtitle_duration=False):
        assert subtitle_duration is True
        return 10.25

    monkeypatch.setattr(worker, "verify", verified_duration)
    events = []
    monkeypatch.setattr(worker, "emit", events.append)
    worker.work(
        dict(
            operation="download",
            url="unused",
            quickjs="unused",
            directory=str(tmp_path),
            pass_fds=[],
            ffmpeg="unused",
            ffprobe="unused",
            choice=choice.to_dict(),
            subtitles=True,
            caption=track,
        )
    )
    assert "00:00:10,250" in (tmp_path / "captions.srt").read_text()
    assert events[-1]["result"]["duration"] == 10.25
    assert any("notice" in event for event in events)


@pytest.mark.parametrize("protocol", ["http", "m3u8_native"])
def test_yt_retry_then_resume_and_publish(tmp_path, monkeypatch, protocol):
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("FFmpeg and ffprobe are required")
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    media = tmp_path / "media"
    media.mkdir()
    source = media / "source.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=320x180:r=24",
            "-f",
            "lavfi",
            "-i",
            "sine=f=440",
            "-t",
            "4",
            "-c:v",
            "libx264",
            "-g",
            "24",
            "-c:a",
            "aac",
            str(source),
        ],
        check=True,
    )
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-i",
            str(source),
            "-c",
            "copy",
            "-hls_time",
            "1",
            "-hls_playlist_type",
            "vod",
            str(media / "stream.m3u8"),
        ],
        check=True,
    )
    payload = source.read_bytes()
    cutoff = len(payload) // 2
    requests = []
    unavailable = True

    class IntermittentMedia(SimpleHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/source.mp4":
                start = int(self.headers.get("Range", "bytes=0-").split("=")[1].split("-")[0])
                requests.append((path, start))
                if unavailable and start:
                    self.send_error(503)
                    return
                self.send_response(206 if start else 200)
                self.send_header("Content-Length", str(len(payload) - start))
                if start:
                    self.send_header(
                        "Content-Range", f"bytes {start}-{len(payload) - 1}/{len(payload)}"
                    )
                self.end_headers()
                self.wfile.write(payload[start:cutoff] if unavailable else payload[start:])
                return
            requests.append((path, None))
            if unavailable and path == "/stream2.ts":
                self.send_error(503)
                return
            super().do_GET()

        def log_message(self, *args):
            pass

    try:
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), functools.partial(IntermittentMedia, directory=media)
        )
    except PermissionError:
        pytest.skip("Loopback bind is unavailable in this environment")
    host, port = server.server_address
    print(f"YT test service PID {os.getpid()}, port {port}, directory {media}")
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        info = {
            "id": "BaW_jenozKc",
            "title": "Resume fixture",
            "duration": 4,
            "extractor": "youtube",
            "webpage_url": "https://www.youtube.com/watch?v=BaW_jenozKc",
            "_type": "video",
            "formats": [
                {
                    "format_id": "demo",
                    "url": "https://example.test/temporary",
                    "protocol": protocol,
                    "ext": "mp4",
                    "vcodec": "avc1.64000c",
                    "acodec": "mp4a.40.2",
                    "width": 320,
                    "height": 180,
                    "fps": 24,
                }
            ],
        }
        # Replace extraction only. Exercise the real controller, yt-dlp,
        # stream checkpoint, FFmpeg verification and atomic publication.
        script = tmp_path / "worker_fixture.py"
        script.write_text(
            "from ytdock import worker\n"
            "import yt_dlp\n"
            "class FastYoutubeDL(yt_dlp.YoutubeDL):\n"
            "    def __init__(self, opts, *args, **kwargs):\n"
            "        opts = opts | {'retry_sleep_functions': {}, 'proxy': ''}\n"
            "        super().__init__(opts, *args, **kwargs)\n"
            "yt_dlp.YoutubeDL = FastYoutubeDL\n"
            f"info = {info!r}\n"
            "def extract(url, _):\n"
            "    info['formats'][0]['url'] = url\n"
            "    return info\n"
            "worker.extract = extract\n"
            "raise SystemExit(worker.main())\n"
        )
        monkeypatch.setattr(controller, "worker_command", lambda: [sys.executable, str(script)])
        media_path = "source.mp4" if protocol == "http" else "stream.m3u8"
        request = {
            "operation": "download",
            "url": f"http://{host}:{port}/{media_path}?lmt=42&sig=old",
            "quickjs": "unused",
            "ffmpeg": ffmpeg,
            "ffprobe": ffprobe,
            "choice": choices(info)[0].to_dict(),
        }
        events = []

        async def fail_download(lock):
            with pytest.raises(UserError) as failure:
                await controller.execute(request, downloads, lock, asyncio.Event(), events.append)
            assert not list(downloads.glob("*.mp4"))
            assert not list(downloads.glob(PREFIX + "*"))
            assert len(requests) >= 6, (str(failure.value), requests, events)

        with instance_lock(tmp_path / "state") as lock:
            asyncio.run(fail_download(lock))
        (checkpoint,) = (downloads / CACHE_NAME).iterdir()
        assert {path.name for path in checkpoint.iterdir()} == (
            {"video.media.part"} if protocol == "http" else {"video.media.part", "video.media.ytdl"}
        )
        assert events[-1]["task_outcome"]["status"] == "failed"
        resume_bytes = (checkpoint / "video.media.part").stat().st_size
        assert resume_bytes > 0
        unavailable = False
        requests.clear()
        fresh = request | {"url": request["url"].replace("sig=old", "sig=new")}
        with instance_lock(tmp_path / "state") as lock:
            assert not recover(downloads)
            result = asyncio.run(
                controller.execute(fresh, downloads, lock, asyncio.Event(), events.append)
            )
        if protocol == "http":
            assert resume_bytes <= cutoff
            assert requests[0] == ("/source.mp4", resume_bytes)
        else:
            assert ("/stream2.ts", None) in requests
            assert ("/stream0.ts", None) not in requests
            assert ("/stream1.ts", None) not in requests
        assert result["duration"] == pytest.approx(4, abs=0.1)
        assert list(downloads.glob("*.mp4"))
        assert not list((downloads / CACHE_NAME).iterdir())
        assert any(event.get("stage") == "stage.verifying_file" for event in events)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()
        with socket.socket() as sock:
            assert sock.connect_ex((host, port)) != 0


def test_yt_checkpoint_checks_source_revision_and_expires(tmp_path):
    from yt_dlp.utils import DownloadError

    info = {"id": "fixture", "duration": 10}
    video = {"format_id": "v", "protocol": "https", "url": "https://example.test/video?lmt=42"}
    audio = {"format_id": "a", "protocol": "https", "url": "https://example.test/audio"}
    first = tmp_path / "first"
    first.mkdir()
    with pytest.raises(DownloadError):
        with download_checkpoint(first, info, video, audio) as streams:
            (streams / "video.media").write_bytes(b"complete video")
            (streams / "audio.media.part").write_bytes(b"partial audio")
            raise DownloadError("fixture failure")

    retry = tmp_path / "retry"
    retry.mkdir()
    changed_video = video | {"url": video["url"].replace("42", "43")}
    with download_checkpoint(retry, info, changed_video, audio) as streams:
        assert not list(streams.iterdir())
    with pytest.raises(DownloadError):
        with download_checkpoint(retry, info, video, audio) as streams:
            assert (streams / "video.media").read_bytes() == b"complete video"
            assert (streams / "audio.media.part").read_bytes() == b"partial audio"
            raise DownloadError("still offline")

    (checkpoint,) = (tmp_path / CACHE_NAME).iterdir()
    expired = time.time() - MAX_AGE - 60
    os.utime(checkpoint, (expired, expired))
    assert not recover(tmp_path)
    assert not checkpoint.exists()


@pytest.mark.parametrize("index", [2, 4, "invalid"])
def test_failed_yt_checkpoint_discards_uncommitted_fragments(tmp_path, index):
    import json

    from yt_dlp.utils import DownloadError

    task = tmp_path / "task"
    task.mkdir()
    info = {"id": "fixture", "duration": 10}
    video = {"format_id": "v", "protocol": "m3u8_native"}
    audio = {"format_id": "a", "protocol": "https"}
    with pytest.raises(DownloadError):
        with download_checkpoint(task, info, video, audio) as streams:
            (streams / "video.media.part").write_bytes(b"committed segments")
            (streams / "video.media.ytdl").write_text(
                json.dumps(
                    {"downloader": {"current_fragment": {"index": index}, "fragment_count": 3}}
                )
            )
            (streams / "video.media.part-Frag3.part").write_bytes(b"incomplete segment")
            (streams / "audio.media").write_bytes(b"complete audio")
            (streams / "audio.media.part").write_bytes(b"stale partial")
            (streams / "audio.media.ytdl").write_bytes(b"stale state")
            raise DownloadError("fixture failure")

    (checkpoint,) = (tmp_path / CACHE_NAME).iterdir()
    expected = {"audio.media"}
    if index == 2:
        expected.update({"video.media.part", "video.media.ytdl"})
    assert {path.name for path in checkpoint.iterdir()} == expected
