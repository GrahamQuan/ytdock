"""Deterministic property checks. Enumerate small domains and seed larger ones."""

import json
import shlex
import shutil
from itertools import permutations, product
from random import Random
from types import SimpleNamespace

import pytest

from ytdock import burn, hls, storage, ui
from ytdock.aspect import dimensions
from ytdock.core import UserError, filename, percent
from ytdock.curl_request import TRANSPORT_HEADERS, parse_request
from ytdock.hls_diagnostics import ffmpeg_failure
from ytdock.hls_playlist import source_for
from ytdock.i18n import LANGUAGES, set_language
from ytdock.path_utils import local_path
from ytdock.preview import filter_names
from ytdock.subtitles import (
    DownloadError,
    SubtitleCue,
    format_srt_timestamp,
    parse_subtitle_timestamp,
    resegment_subtitle_cues,
    split_caption_text,
)
from ytdock.youtube_resume import checkpoint_files, stream_identity


def test_utf8_limit_is_longest_prefix():
    for prefix, tail in product(range(170, 182), product("aé界🎬", repeat=3)):
        title = "a" * prefix + "".join(tail) + "界" * 5
        result = filename(title, "id").removesuffix(" [id]")
        assert title.startswith(result)
        assert len(result.encode()) <= 180 < len(title[: len(result) + 1].encode())


def test_mac_path_spellings(tmp_path):
    for chars in product(" $`'\"\\界\n", repeat=2):
        path = tmp_path / ("clip" + "".join(chars))
        path.touch()
        raw = str(path)
        double = '"' + "".join("\\" + c if c in '\\"$`' else c for c in raw) + '"'
        for spelling in (raw, shlex.quote(raw), double):
            assert local_path(spelling) == path.resolve()
        path.unlink()  # Keep literal path precedence unambiguous.


def test_timing_and_text_conservation():
    for start in (0, 999, 59999, 3599999, 359999999):
        for width, length, duration in product(range(1, 7), range(1, 17), range(1, 10)):
            text = ("界" * length) + " x"
            chunks = split_caption_text(text, width)
            cue = SubtitleCue(start, start + duration, text)
            if len(chunks) > duration:
                with pytest.raises(DownloadError):
                    resegment_subtitle_cues([cue], width)
                continue
            result = resegment_subtitle_cues([cue], width)
            assert "".join(c.text for c in result).replace(" ", "") == text.replace(" ", "")
            cursor = start
            for c in result:
                assert 0 < len(c.text) <= width and cursor == c.start_ms < c.end_ms
                cursor = c.end_ms
                assert parse_subtitle_timestamp(format_srt_timestamp(cursor)) == cursor
            assert cursor == cue.end_ms


def test_frame_mask_matches_scalar_oracle():
    rng = Random(753)
    for n in (1, 255, 256, 257, 1023, 4097):
        plain = rng.randbytes(n)
        for stride in (1, 13, 256, n):
            expected = bytearray(plain)
            for i in range(0, n, stride):
                expected[i] = (plain[i] + rng.choice([0, 40, 41, 255])) % 256
            assert burn.changed_pixels(plain, expected) == [
                i for i in range(n) if abs(plain[i] - expected[i]) > 40
            ]


def test_render_margin_matches_coordinates(monkeypatch, tmp_path):
    frame = SimpleNamespace(returncode=0, stdout=b"")
    monkeypatch.setattr(burn, "sample_frames", lambda *a, **kw: frame)
    for w, h in product(range(2, 10), repeat=2):
        for i in range(w * h):
            frame.stdout = bytes([100]) * i + b"e" + bytes(w * h - i - 1)
            y, x = divmod(i, w)
            assert burn.render_sample(tmp_path, "x", w, h, "ffmpeg", 16) == burn.inside(
                w, h, x, x, y, y
            )


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg required")
def test_batch_matches_single_cues_at_every_position(tmp_path):
    for words in (
        ["one", "two\nlines", "three"],
        ["one", "W" * 300, "three"],
        ["one", "x\u0378", "three"],
    ):
        for i in range(3):
            texts = words[i:] + words[:i]

            def outcome(run):
                try:
                    return run()
                except UserError as exc:
                    return str(exc)

            assert outcome(
                lambda: burn.render_samples(tmp_path, texts, 640, 360, "ffmpeg")
            ) == outcome(
                lambda: all(
                    burn.render_sample(tmp_path, t, 640, 360, "ffmpeg", 16, strict=True)
                    for t in texts
                )
            )


def test_curl_precedence_and_transport_headers():
    for order in permutations(
        ["-A old", "-H 'User-Agent: explicit'", "-b a=b", "-H 'Cookie: c=d'"]
    ):
        for header in sorted(TRANSPORT_HEADERS):
            request = parse_request(
                f"curl https://example.test/ {' '.join(order)} -H '{header.title()}: value'"
            )
            assert request["headers"] == {"user-agent": "explicit"}
            assert request["cookies"] == ["c=d"]


def test_origin_credential_scope():
    source = parse_request("curl https://example.test/a -b a=b -H 'X-Key: secret'")
    for scheme, host, port in product(
        ("http", "https"), ("example.test", "cdn.test"), ("", ":443", ":80", ":0")
    ):
        url = f"{scheme}://{host}{port}/b"
        if port == ":0":
            with pytest.raises(ValueError):
                source_for(source, url)
            continue
        same = scheme == "https" and host == "example.test" and port in ("", ":443")
        derived = source_for(source, url)
        assert bool(derived["cookies"]) == same == ("x-key" in derived["headers"])


def test_hls_version_boundary(monkeypatch):
    for major, minor, port in product((62, 63, 64), (0, 15, 16, 100), (80, 443, 8123)):
        linked = f"libavformat  63. 16.100 / {major}. {minor}.100".encode()
        monkeypatch.setattr(hls, "run", lambda *a, **kw: linked)
        source = parse_request(f"curl https://example.test:{port}/a -b a=b")
        args = hls.input_args(source, "ffmpeg", ())
        domain = "example.test" + (f":{port}" if (major, minor) < (63, 16) else "")
        assert args[args.index("-cookies") + 1] == f"a=b; path=/; domain={domain}; secure"


def test_provider_errors_redacted():
    for language, status in product(LANGUAGES, range(400, 600)):
        set_language(language)
        msg = str(ffmpeg_failure(f"HTTP error {status} private-token-{status}".encode(), 1))
        assert str(status) in msg and "private-token" not in msg


def test_resume_representation_and_fragment_bounds(tmp_path):
    base = "https://a.test/file?lmt=1&clen=2&itag=3"
    original = stream_identity({"url": base})
    assert stream_identity({"url": base.replace("a.test", "b.test") + "&sig=abc"}) == original
    for field in ("lmt", "clen", "itag"):
        assert stream_identity({"url": base.replace(field + "=", field + "=9")}) != original
    path = tmp_path / "video.media"
    partial, state = tmp_path / "video.media.part", tmp_path / "video.media.ytdl"
    partial.write_bytes(b"x")
    for count, index in product(range(1, 6), [None, True, 1.0, "1", *range(-1, 8)]):
        state.write_text(json.dumps({"downloader": {"current_fragment": {"index": index}}}))
        files = checkpoint_files(path, {"fragments": [{}] * count})
        assert files == ({partial, state} if type(index) is int and 0 < index <= count else set())


def test_unrecognized_ownership_is_preserved(tmp_path):
    task = tmp_path / (storage.PREFIX + "a" * 32)
    task.mkdir()
    for marker in (None, False, 1, "text", [], {}, {"token": "a" * 32}):
        (task / "owner.json").write_text(json.dumps(marker))
        assert storage.recover(tmp_path) == [task] and task.is_dir()


def test_filter_flag_variations():
    for length in range(1, 6):
        for flags in product(".TSC", repeat=length):
            for gap in (" ", "  ", "\t"):
                row = gap.join(("", "".join(flags), "scale", "V->V", "description"))
                assert filter_names("Filters:\n" + row) == {"scale"}


def test_navigation_across_widths():
    for lang, mode, width in product(LANGUAGES, ui.MODES, range(35, 151)):
        set_language(lang)
        rows = ui.navigation(mode, available_width=width)
        active = [s for style, s in rows if style == "class:navigation.active"]
        assert len(active) == 1 and active[0].startswith("[")


def test_ratio_and_progress_bounds():
    for a, b in product(range(1, 33), repeat=2):
        if a <= 10 * b and b <= 10 * a:
            w, h = dimensions({"width": 1920, "height": 1080}, f"{a}:{b}")
            assert w * b == h * a and w % 2 == h % 2 == 0 and 0 < max(w, h) <= 1920
        assert float(percent(a, b).rstrip("%")) < 100


def test_font_preference_and_filter_isolation(tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for user, system in product((False, True), repeat=2):
        installed = set()
        if user:
            installed.add(tmp_path / "Library/Fonts/NotoSansCJK.ttc")
        if system:
            installed.add(Path("/Library/Fonts/NotoSansCJK.ttc"))
        monkeypatch.setattr(Path, "is_file", lambda self: self in installed)
        for name in ("captions.srt", "render-check.srt"):
            value = burn.subtitle_filter(tmp_path / "unsafe:[]'" / name)
            assert "unsafe" not in value
            assert ("FontName=Noto Sans CJK SC," in value) == (user or system)


def test_upgrade_asset_set(monkeypatch):
    from ytdock import upgrade

    monkeypatch.setattr(upgrade.sys, "platform", "darwin")
    monkeypatch.setattr(upgrade.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(upgrade.platform, "mac_ver", lambda: ("15.0", "", ""))
    root = "ytdock-v1.2.3-macos-arm64"
    names = [root + s for s in (".tar.gz", ".tar.gz.sha256", ".zip", ".zip.sha256")]
    for counts in product(range(3), repeat=4):
        assets = [
            dict(
                name=name,
                browser_download_url=f"{upgrade.REPOSITORY}/releases/download/v1.2.3/{name}",
            )
            for name, n in zip(names, counts)
            for _ in range(n)
        ]
        data = dict(tag_name="v1.2.3", assets=assets[::-1])
        if counts in ((1, 1, 0, 0), (1, 1, 1, 1)):
            assert upgrade.package_urls(data) == (root, [a["browser_download_url"] for a in assets])
        else:
            with pytest.raises(UserError):
                upgrade.package_urls(data)


def test_queue_promotion_preserves_other_positions():
    from ytdock.history import Record
    from ytdock.task_queue import Job, TaskQueue

    queue = TaskQueue(SimpleNamespace(app=SimpleNamespace(invalidate=lambda: None)))
    jobs = [Job(Record("compress", {}), {}) for _ in range(5)]
    queue.jobs = {job.record.id: job for job in jobs}
    queue.active = jobs[0]
    for order in permutations(jobs[1:]):
        for job in jobs:
            queue.waiting = list(order)
            queue.promote(job.record)
            expected = (
                list(order) if job is queue.active else [job] + [j for j in order if j != job]
            )
            assert queue.waiting == expected
            assert [queue.position(j.record) for j in expected] == [1, 2, 3, 4]


def test_unsafe_lease_does_not_block_next_recovery(tmp_path):
    import os

    task = storage.Task(tmp_path)
    os.close(task.lease)
    (tmp_path / "alias").hardlink_to(task.path / "lease")
    assert storage.recover(tmp_path.resolve()) == [task.path]
    (tmp_path / "alias").unlink()
    assert not storage.recover(tmp_path.resolve()) and not task.path.exists()
