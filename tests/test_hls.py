import asyncio
import os
import shutil
import socket
import subprocess
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from ytdock.controller import Cancelled, execute
from ytdock.core import UserError
from ytdock.hls import output_stem, parse_request
from ytdock.hls_diagnostics import ffmpeg_failure
from ytdock.hls_playlist import source_for, variants_from_playlist
from ytdock.media import probe, rate, video_stream
from ytdock.storage import instance_lock
from ytdock.ui import status_text


def test_hls_diagnostics_never_include_provider_text():
    for stderr in (
        b"[http @ 0x123] HTTP error 403 Forbidden: https://example.test/seg?sig=secret\n",
        b"https://example.test/list?sig=secret: Server returned 403 Forbidden\n",
    ):
        message = str(ffmpeg_failure(stderr, 1))
        assert "HTTP 403" in message
        assert "secret" not in message
        assert "example.test" not in message
    assert "24" in str(ffmpeg_failure(b"Cookie: private=secret", 24))
    assert "Cookie" not in str(ffmpeg_failure(b"Cookie: private=secret", 24))


def test_curl_keeps_custom_headers_except_transport_headers():
    source = parse_request(
        "curl 'https://example.test/playlist' -H 'X-Playback-Token: demo' "
        "-H 'Referer: https://example.test/' -H 'Range: bytes=0-5' -b 'session=demo'"
    )
    assert source["headers"] == {"x-playback-token": "demo", "referer": "https://example.test/"}
    assert source_for(source, "https://cdn.example.test/v.m3u8")["headers"] == {
        "referer": "https://example.test/",
    }
    assert source_for(source, "https://cdn.example.test/v.m3u8")["cookies"] == []


@pytest.mark.parametrize(
    "request_text",
    [
        "curl https://example.test/hls ; open file",
        "curl -d payload https://example.test/hls",
        "curl -b cookies.txt https://example.test/hls",
        "curl -H 'Authorization: Bearer secret' https://example.test/hls",
        r"curl -H $'Referer: https://example.test/\r\nCookie: secret=1' https://example.test/hls",
        "curl --insecure https://example.test/hls",
        "curl --header @headers.txt https://example.test/hls",
        "curl https://example.test/hls | other",
        "curl file:///tmp/master.m3u8",
        "https://name:secret@example.test/master.m3u8",
    ],
)
def test_unsupported_curl_requests(request_text):
    with pytest.raises(UserError) as error:
        parse_request(request_text)
    assert "secret" not in str(error.value)


def test_browser_curl_decodes_quotes_empty_headers_and_glob_escapes():
    source = parse_request(
        r"curl --url 'https://example.test/playlist?key=\[a\]' "
        r"-H $'Referer: https://example.test/it\'s\u0021' -b $'sid=abc\u0021;' "
        r"-H 'Accept-Language;' -H 'Sec-Fetch-Mode: cors'"
    )
    assert source == {
        "url": "https://example.test/playlist?key=[a]",
        "headers": {
            "referer": "https://example.test/it's!",
            "accept-language": "",
            "sec-fetch-mode": "cors",
        },
        "cookies": ["sid=abc!"],
    }


def test_curl_head_values_override_options_regardless_of_order():
    source = parse_request(
        "curl -sSL -H'User-Agent: browser' -Aother "
        "-H 'referer: https://example.test/a' -e 'https://example.test/b;auto' "
        "-b 'from_option=1;' --header='Cookie: from_header=2' --cookie=other=3 "
        "https://example.test/playlist"
    )
    assert source["headers"] == {
        "user-agent": "browser",
        "referer": "https://example.test/a",
    }
    assert source["cookies"] == ["from_header=2"]


def test_curl_merges_inline_cookies_and_uses_last_option():
    source = parse_request(
        "curl -A 'first' --user-agent=last --referer='https://example.test/watch;auto' "
        "-bone=1 --cookie 'two=2;' https://example.test/playlist"
    )
    assert source["headers"] == {"user-agent": "last", "referer": "https://example.test/watch"}
    assert source["cookies"] == ["one=1", "two=2"]


@pytest.mark.parametrize("name", ["", " ", "../video", "one/two", ".mp4", ".hidden"])
def test_reject_invalid_output_names(name):
    with pytest.raises(UserError):
        output_stem(name)


def test_manifest_uses_effective_url_and_default_audio():
    variants = variants_from_playlist(
        "https://example.test/cdn/playlist?master=1",
        [
            "#EXTM3U",
            '#EXT-X-STREAM-INF:BANDWIDTH=100,CODECS="avc1.64001f,mp4a.40.2",'
            'RESOLUTION=1280x720,FRAME-RATE=59.94,AUDIO="mix"',
            "video.m3u8?video=2",
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="mix",NAME="Other, language",URI="other.m3u8"',
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="mix",NAME="Main",DEFAULT=YES,URI="../audio.m3u8"',
        ],
    )
    assert len(variants) == 1
    variant = variants[0]
    assert variant.video_url == "https://example.test/cdn/video.m3u8?video=2"
    assert variant.audio_url == "https://example.test/audio.m3u8"
    assert (variant.width, variant.height, variant.fps) == (1280, 720, 59.94)


def test_hls_download_with_protected_segments_and_separate_audio(tmp_path):
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("FFmpeg and ffprobe are required")
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    media = tmp_path / "media"
    media.mkdir()
    referer = "https://example.test/watch"
    requested = []
    failed_requests = []
    failures_remaining = 0
    disconnect_once = False

    class ProtectedMedia(SimpleHTTPRequestHandler):
        def do_GET(self):
            nonlocal disconnect_once, failures_remaining
            path = urlsplit(self.path).path
            requested.append(path)
            if (
                self.headers.get("Referer") != referer
                or self.headers.get("Cookie") != "sid=demo!"
                or self.headers.get("Accept-Language") != ""
            ):
                self.send_error(403)
                return
            if path == "/protected.m3u8" and self.headers.get("X-Playback-Token") != "demo":
                self.send_error(403)
                return
            if path == "/small8.ts" and failures_remaining:
                failures_remaining -= 1
                failed_requests.append(path)
                if disconnect_once:
                    disconnect_once = False
                    self.close_connection = True
                else:
                    self.send_error(503)
                return
            super().do_GET()

        def log_message(self, *args):
            pass

    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(ProtectedMedia, directory=media))
    except PermissionError:
        pytest.skip("Loopback bind is unavailable in this environment")
    host, port = server.server_address
    print(f"HLS test service PID {os.getpid()}, port {port}, directory {media}")
    thread = threading.Thread(target=server.serve_forever)
    thread.start()

    def make_hls(name, *args, duration="3"):
        subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-nostdin",
                "-f",
                "lavfi",
                *args,
                "-t",
                duration,
                "-f",
                "hls",
                "-hls_playlist_type",
                "vod",
                str(media / f"{name}.m3u8"),
            ],
            check=True,
        )

    try:
        make_hls("large", "-i", "testsrc2=s=640x360:r=30", "-c:v", "libx264")
        make_hls(
            "small",
            "-i",
            "testsrc2=s=320x180:r=24",
            "-c:v",
            "libx264",
            "-g",
            "24",
            "-hls_time",
            "1",
            duration="12",
        )
        make_hls("fast", "-i", "testsrc2=s=320x180:r=30", "-c:v", "libx264")
        make_hls("mono", "-i", "sine=f=440", "-ac", "1", "-c:a", "aac", duration="12")
        make_hls("stereo", "-i", "sine=f=880", "-ac", "2", "-c:a", "aac")
        master = (
            "#EXTM3U\n"
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="wide",NAME="Stereo",'
            'DEFAULT=YES,URI="stereo.m3u8"\n'
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="narrow",NAME="Alternate",'
            'DEFAULT=NO,URI="stereo.m3u8"\n'
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="narrow",NAME="Mono",'
            'DEFAULT=YES,URI="mono.m3u8"\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=500000,RESOLUTION=640x360,FRAME-RATE=30,AUDIO="wide"\n'
            "large.m3u8\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=150000,RESOLUTION=320x180,FRAME-RATE=24,AUDIO="narrow"\n'
            "small.m3u8\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=160000,RESOLUTION=320x180,FRAME-RATE=30,AUDIO="narrow"\n'
            "fast.m3u8\n"
        )
        (media / "master.m3u8").write_text(master)
        (media / "only.m3u8").write_text(
            "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=150000,RESOLUTION=320x180,FRAME-RATE=24\n"
            "protected.m3u8\n"
        )
        shutil.copyfile(media / "small.m3u8", media / "protected.m3u8")
        (media / "partial.m3u8").write_text(
            master.replace("640x360,FRAME-RATE=30", "640x360").replace(",FRAME-RATE=24", "")
        )
        base = f"http://{host}:{port}"
        command = (
            f"curl --url '{base}/master.m3u8?sig=test' "
            + "\\"
            + f"\n  -H'Referer: {referer}' -H 'Accept-Language;' "
            + r"-b $'sid=demo\u0021' --compressed"
        )
        source = parse_request(command)

        async def scenario(lock):
            nonlocal disconnect_once, failures_remaining
            request = {"ffmpeg": ffmpeg, "ffprobe": ffprobe, "hls": source}
            events = []

            async def perform(operation, **fields):
                return await execute(
                    request | {"operation": operation} | fields,
                    downloads,
                    lock,
                    asyncio.Event(),
                    events.append,
                )

            metadata = await perform("inspect_hls")
            assert requested == ["/master.m3u8"]
            assert [(c["height"], c["fps"]) for c in metadata["choices"]] == [
                (360, 30),
                (180, 30),
                (180, 24),
            ]
            requested.clear()
            events.clear()
            partial = await perform("inspect_hls", hls=source | {"url": f"{base}/partial.m3u8"})
            assert partial["choices"][-1]["fps"] == 24
            assert set(requested) == {
                "/partial.m3u8",
                "/small.m3u8",
                "/small0.ts",
                "/large.m3u8",
                "/large0.ts",
            }
            checking = [
                event for event in events if event.get("stage") == "stage.hls_probe_variants"
            ]
            assert [(event["done"], event["total"]) for event in checking] == [
                (0, 2),
                (1, 2),
                (2, 2),
            ]
            single = await perform("inspect_hls", hls=source | {"url": f"{base}/small.m3u8"})
            assert len(single["choices"]) == 1
            existing = downloads / "旅行 剪辑.mp4"
            existing.write_bytes(b"untouched")
            choice = metadata["choices"][-1]
            selected = {
                "choice": choice,
                "variant": metadata["variants"][choice["video_id"]],
                "filename": existing.name,
            }
            events.clear()
            requested.clear()
            failures_remaining = 2
            disconnect_once = True
            result = await perform("download_hls", **selected)
            assert failed_requests == ["/small8.ts"] * 2
            assert requested.count("/small8.ts") == 3
            assert {path for path in requested if path.endswith(".m3u8")} == {
                "/small.m3u8",
                "/mono.m3u8",
            }
            assert events[0]["stage"] == "stage.hls_verify_selection"
            target = downloads / "旅行 剪辑 (1).mp4"
            assert result["path"] == str(target)
            transfer = [e for e in events if e.get("stage") == "stage.downloading_video"]
            assert status_text(transfer[0], 0, padded=True).endswith("00.0%")
            assert any(0 < e["done"] and not e.get("finished") for e in transfer)
            assert status_text(transfer[-1], 0, padded=True).endswith("100.0%")
            packing = [e for e in events if e.get("stage") == "stage.packaging_mp4"]
            assert status_text(packing[0], 0, padded=True).endswith("00.0%")
            assert status_text(packing[-1], 0, padded=True).endswith("100.0%")
            saving = [e for e in events if e.get("stage") == "stage.saving_downloads"]
            assert [status_text(e, 0, padded=True).rsplit(" · ", 1)[1] for e in saving] == [
                "00.0%",
                "100.0%",
            ]
            assert events.index({"saved": {"source": str(target)}}) < events.index(saving[-1])
            info = probe(target, ffprobe)
            video = video_stream(info)
            assert (video["width"], video["height"]) == (320, 180)
            assert rate(video) == pytest.approx(24, abs=0.01)
            assert int(video["nb_frames"]) == 12 * 24
            assert [s["channels"] for s in info["streams"] if s["codec_type"] == "audio"] == [1]

            failed_target = downloads / "Missing segment.mp4"
            failures_remaining = 20
            failed_requests.clear()
            events.clear()
            with pytest.raises(UserError, match="HLS 分片|HLS segment|HTTP 503"):
                await perform("download_hls", **(selected | {"filename": failed_target.name}))
            assert 1 < len(failed_requests) < 20
            assert not any(e.get("stage") == "stage.packaging_mp4" for e in events)
            assert not failed_target.exists()
            failures_remaining = 0

            with pytest.raises(UserError, match="HTTP 403"):
                await perform("inspect_hls", hls=source | {"cookies": []})

            for stage in ("stage.downloading_video", "stage.saving_downloads"):
                cancel = asyncio.Event()
                events.clear()

                def cancel_download(event):
                    events.append(event)
                    if event.get("stage") == stage:
                        cancel.set()

                with pytest.raises(Cancelled):
                    await execute(
                        request | {"operation": "download_hls"} | selected,
                        downloads,
                        lock,
                        cancel,
                        cancel_download,
                    )
                assert not any(e.get("stage") == stage and e.get("finished") for e in events)
                assert set(downloads.iterdir()) == {existing, target}
            assert existing.read_bytes() == b"untouched"

            only_command = command.replace("/master.m3u8?sig=test", "/only.m3u8?sig=secret")
            only_source = parse_request(only_command)
            only = await perform("inspect_hls", hls=only_source)
            assert len(only["choices"]) == 1
            only_choice = only["choices"][0]
            only_selected = {
                "choice": only_choice,
                "variant": only["variants"][only_choice["video_id"]],
                "filename": "My clip with spaces.mp4",
            }
            with pytest.raises(UserError, match="HTTP 403") as error:
                await perform("download_hls", hls=only_source, **only_selected)
            assert "secret" not in str(error.value)
            assert not (downloads / only_selected["filename"]).exists()
            only_source = parse_request(only_command + " -H 'X-Playback-Token: demo'")
            result = await perform("download_hls", hls=only_source, **only_selected)
            assert result["path"] == str(downloads / only_selected["filename"])
            assert (
                video_stream(probe(downloads / only_selected["filename"], ffprobe))["width"] == 320
            )

        with instance_lock(tmp_path / "state") as lock:
            asyncio.run(scenario(lock))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()
        with socket.socket() as sock:
            assert sock.connect_ex((host, port)) != 0
