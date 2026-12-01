import asyncio
from contextlib import asynccontextmanager

import pytest
from prompt_toolkit.application.current import create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from ytdock import ui
from ytdock.controller import Cancelled
from ytdock.core import Choice, FormatExpired, UserError
from ytdock.i18n import set_language, t
from ytdock.screen import Screen

URL = "https://youtu.be/BaW_jenozKc"


async def until(predicate):
    for _ in range(300):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Screen did not reach the expected state")


@asynccontextmanager
async def running(tmp_path, output=None):
    set_language("en")
    with (
        create_pipe_input() as pipe,
        create_app_session(input=pipe, output=output or DummyOutput()),
    ):
        screen = Screen({}, tmp_path, 0)
        task = asyncio.create_task(screen.run())
        try:
            await until(lambda: len(screen.pages) == len(ui.MODES) - 1 or task.done())
            if task.done():
                await task
            yield screen, pipe
        finally:
            screen.app.terminate(result=130)
            await asyncio.wait_for(task, 5)


def metadata():
    return dict(
        id="BaW_jenozKc",
        title="Sample video",
        duration=2,
        choices=[Choice("v", None, 640, 360, 30, False, None, False, False).to_dict()],
        caption={"kind": "automatic", "language": "en"},
    )


def outcome(update, status="succeeded", saved=None, cleanup=True):
    update(
        {
            "task_outcome": {
                "status": status,
                "saved": saved or {},
                "cleanup": {"ok": cleanup, "residuals": [] if cleanup else ["/tmp/task-residual"]},
                "failure_stage": "stage.verifying_file" if status != "succeeded" else None,
            }
        }
    )


async def navigate(screen, pipe, mode):
    while screen.app.layout.current_control is not screen.nav_control:
        pipe.send_text("\x1b[Z")
        await asyncio.sleep(0.03)
    row, column = divmod(ui.MODES.index(screen.active), ui.TAB_COLUMNS)
    target_row, target_column = divmod(ui.MODES.index(mode), ui.TAB_COLUMNS)
    if row > target_row:
        pipe.send_text("\x1b[A")
    if column != target_column:
        key = "\x1b[C" if column < target_column else "\x1b[D"
        pipe.send_text(key * abs(column - target_column))
    if row < target_row:
        pipe.send_text("\x1b[B")
    await until(lambda: screen.active == mode)
    assert screen.app.layout.current_control is screen.nav_control
    pipe.send_text("\t")
    await until(lambda: screen.app.layout.current_control is not screen.nav_control)


def test_hls_tab_keeps_paste_and_selects_resolution_and_filename(tmp_path, monkeypatch):
    from ytdock.hls import parse_request

    command = (
        "curl 'https://example.test/master.m3u8?token=signed' "
        + "\\"
        + "\n  -H 'Referer: https://example.test/' -b 'session=secret'"
    )
    requests = []
    choices = [
        Choice(str(i), None, width, height, 30, False, None, False, False).to_dict()
        for i, (width, height) in enumerate(((1920, 1080), (1280, 720)))
    ]

    async def execute(request, downloads, lock, cancel, update):
        requests.append(request)
        if request["operation"] == "inspect_hls":
            return {
                "title": "HLS",
                "duration": None,
                "choices": choices,
                "variants": {"1": {"video_url": "https://example.test/720.m3u8"}},
            }
        return {"path": str(downloads / request["filename"])}

    monkeypatch.setattr(ui, "execute", execute)

    async def scenario():
        async with running(tmp_path) as (screen, pipe):
            await navigate(screen, pipe, "hls")
            pipe.send_text("\x1b[200~" + command + "\x1b[201~")
            await until(lambda: screen.app.current_buffer.text == command)
            await navigate(screen, pipe, "download")
            await navigate(screen, pipe, "hls")
            await until(lambda: screen.app.current_buffer.text == command)
            pipe.send_text("\r")
            await until(lambda: screen.records and screen.records[0].status == "choosing")
            pipe.send_text("\x1b[B\t" + "\x7f" * len("video.mp4") + "旅行 剪辑.mp4\t\r")
            await until(lambda: screen.records[0].status == "succeeded")
            assert requests[0]["hls"] == parse_request(command)
            assert requests[1]["choice"] == choices[1]
            assert requests[1]["variant"] == {"video_url": "https://example.test/720.m3u8"}
            assert requests[1]["filename"] == "旅行 剪辑.mp4"
            assert "100.0%" in screen.notification()
            details = screen.records[0].details()
            assert "secret" not in details and "signed" not in details

    asyncio.run(scenario())


def test_one_application_tabs_cursor_and_language(tmp_path, monkeypatch):
    monkeypatch.setattr(
        ui, "ToolkitApplication", lambda **kwargs: pytest.fail("Nested Application")
    )

    async def scenario():
        async with running(tmp_path) as (screen, pipe):
            pipe.send_text("draftWS[]\x1b[D\x1b[D")
            await asyncio.sleep(0.05)
            buffer = screen.app.layout.current_control.buffer
            assert buffer.text == "draftWS[]" and buffer.cursor_position == 7
            await navigate(screen, pipe, "compress")
            pipe.send_text("compress-path")
            await navigate(screen, pipe, "subtitles")
            pipe.send_text("video-path\tcaption-path")
            await asyncio.sleep(0.05)
            caption_control = screen.app.layout.current_control
            assert caption_control.buffer.text == "caption-path"
            pipe.send_text("\x0f\x0f")
            await until(lambda: screen.modal is not None)
            pipe.send_text("\t\x1b[B\r")
            await until(lambda: screen.modal is None)
            assert screen.app.layout.current_control is caption_control
            await navigate(screen, pipe, "tasks")
            await navigate(screen, pipe, "download")
            assert screen.app.layout.current_control.buffer is buffer
            assert buffer.cursor_position == 7
            pipe.send_text("\x1b[C")
            await until(lambda: buffer.cursor_position == 8)
            assert screen.active == "download"
            pipe.send_text("\x1b[Z")
            await until(lambda: screen.app.layout.current_control is screen.nav_control)
            for key, mode in (
                ("B", "subtitles"),
                ("C", "preview"),
                ("C", "tasks"),
                ("A", "compress"),
                ("C", "aspect"),
                ("D", "compress"),
                ("D", "hls"),
                ("D", "download"),
            ):
                pipe.send_text(f"\x1b[{key}")
                await until(lambda: screen.active == mode)
                assert screen.app.layout.current_control is screen.nav_control
            assert screen.app.full_screen

    asyncio.run(scenario())


def test_navigation_stops_at_edges_and_empty_cells(tmp_path):
    async def scenario():
        async with running(tmp_path) as (screen, pipe):
            for mode, keys in (
                ("download", "AD"),
                ("aspect", "AC"),
                ("subtitles", "BD"),
                ("preview", "B"),
                ("tasks", "BC"),
            ):
                screen.activate(mode, navigation=True)
                pipe.send_text("".join(f"\x1b[{key}" for key in keys))
                await asyncio.sleep(0.05)
                assert screen.active == mode
                assert screen.app.layout.current_control is screen.nav_control

    asyncio.run(scenario())


@pytest.mark.parametrize("finish", ["success", "error", "cancel", "partial", "cleanup"])
def test_task_outcomes_records_and_sticky_input(tmp_path, monkeypatch, finish):
    entered = asyncio.Event()

    async def execute(request, downloads, lock, cancel, update):
        if request["operation"] == "inspect":
            outcome(update)
            return metadata()
        update({"stage": "stage.verifying_file"})
        entered.set()
        if finish == "cancel":
            await cancel.wait()
            await asyncio.sleep(0.08)
            outcome(update, "cancelled")
            raise Cancelled("cancelled")
        await asyncio.sleep(0.1)
        if finish in ("partial", "cleanup"):
            update({"saved": {"source": "/tmp/source.mp4"}})
        if finish != "success":
            outcome(update, "failed", cleanup=finish != "cleanup")
            raise UserError("specific failure")
        outcome(update)
        return {"path": "/tmp/output.mp4"}

    monkeypatch.setattr(ui, "execute", execute)

    async def scenario():
        async with running(tmp_path) as (screen, pipe):
            pipe.send_text(URL + "\r")
            await until(lambda: screen.records and screen.records[0].status == "choosing")
            pipe.send_text("\t\t\r")
            await entered.wait()
            pipe.send_text("\t\x1b[Z\x0f")
            await asyncio.sleep(0.03)
            assert screen.active == "download" and screen.modal is None
            if finish == "cancel":
                pipe.send_text("\x03\x03\x03\t\x1b[Z")
                await asyncio.sleep(0.02)
                assert screen.processing and screen.active == "download"
            await until(lambda: screen.records[0].ended_tick is not None)
            record = screen.records[0]
            assert len(screen.records) == 1
            assert record.status == (
                "succeeded"
                if finish == "success"
                else "cancelled"
                if finish == "cancel"
                else "failed"
            )
            assert record.cleanup["ok"] == (finish != "cleanup")
            assert record.saved if finish in ("success", "partial", "cleanup") else not record.saved
            await until(lambda: hasattr(screen.app.layout.current_control, "buffer"))
            assert screen.app.layout.current_control.buffer.text == (
                "" if finish == "success" else URL
            )
            assert screen.notices["download"] is record
            await navigate(screen, pipe, "tasks")
            pipe.send_text("\r")
            await asyncio.sleep(0.1)
            assert "Elapsed" in screen.task_view[0].current_control.record.details()
            pipe.send_text("\x1b")
            await asyncio.sleep(0.6)
            await navigate(screen, pipe, "download")
            assert screen.notices["download"] is record

    asyncio.run(scenario())


def test_reselection_and_back_share_record(tmp_path, monkeypatch):
    downloads = 0

    async def execute(request, *args):
        nonlocal downloads
        if request["operation"] == "inspect":
            return metadata()
        downloads += 1
        raise FormatExpired("select again")

    monkeypatch.setattr(ui, "execute", execute)

    async def scenario():
        async with running(tmp_path) as (screen, pipe):
            pipe.send_text(URL + "\r")
            await until(lambda: screen.records and screen.records[0].status == "choosing")
            pipe.send_text("\x0f")
            await until(lambda: screen.modal is not None)
            pipe.send_text("\x1b")
            await until(lambda: screen.modal is None)
            selected_control = screen.app.layout.current_control
            selected_text = selected_control.text()
            for key, modes in (
                ("\t", ("compress", "aspect", "subtitles", "preview", "tasks", "download")),
                ("\x1b[Z", ("tasks", "preview", "subtitles", "aspect", "compress", "download")),
            ):
                for mode in modes:
                    await navigate(screen, pipe, mode)
                assert screen.app.layout.current_control is selected_control
                assert selected_control.text() == selected_text
            await until(lambda: screen.active == "download")
            pipe.send_text("\t\t\r")
            await until(lambda: downloads == 1 and screen.records[0].status == "choosing")
            assert len(screen.records) == 1
            pipe.send_text("\x1b")
            await until(lambda: screen.records[0].status == "not_started")
            pipe.send_text("\r")
            await until(lambda: len(screen.records) == 2)
            assert screen.records[1].status == "not_started"
            assert not screen.notices.get("download")

    asyncio.run(scenario())


def test_small_terminal_and_task_detail_scroll(tmp_path):
    class Output(DummyOutput):
        columns, rows = 40, 12

        def get_size(self):
            return Size(rows=self.rows, columns=self.columns)

    output = Output()

    def text(screen):
        return "\n".join(
            "".join(c.char for _, c in sorted(row.items()))
            for _, row in sorted(screen.app.renderer._last_screen.data_buffer.items())
        )

    async def scenario():
        async with running(tmp_path, output) as (screen, pipe):
            await asyncio.sleep(0.1)
            assert "Terminal too small" in text(screen)
            output.columns, output.rows = 80, 24
            screen.app._on_resize()
            await asyncio.sleep(0.1)
            record = screen.begin("download", {"url": URL})
            record.finish("failed", "long-path/" * 200 + "END-OF-DETAIL")
            screen.activate("tasks")
            pipe.send_text("\r")
            await asyncio.sleep(0.1)
            pipe.send_text("\x1b[6~" * 30)
            await asyncio.sleep(0.2)
            assert "END-OF-DETAIL" in text(screen)

    asyncio.run(scenario())


@pytest.mark.parametrize("fatal", [False, True])
def test_pty_alternate_screen_and_terminal_restore(tmp_path, fatal):
    import fcntl
    import os
    import pty
    import select
    import struct
    import subprocess
    import sys
    import termios
    import time

    script = tmp_path / "screen_pty.py"
    script.write_text("""import asyncio, os
from pathlib import Path
from ytdock import ui
from ytdock.core import UserError
from ytdock.screen import Screen
async def execute(*args):
    if os.environ.get("INJECT_FATAL"): raise RuntimeError("injected failure")
    raise UserError("injected task error")
ui.execute=execute
print("BEFORE-SCREEN", flush=True)
try:
    result=asyncio.run(Screen({}, Path("/tmp"), 0).run())
    print("AFTER-SCREEN", result, flush=True)
except RuntimeError:
    print("AFTER-SCREEN error", flush=True)
""")
    master, slave = pty.openpty()
    original = termios.tcgetattr(slave)
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    env = os.environ.copy() | {"TERM": "xterm-256color", "NO_COLOR": "1"}
    if fatal:
        env["INJECT_FATAL"] = "1"
    process = subprocess.Popen(
        [sys.executable, str(script)], stdin=slave, stdout=slave, stderr=slave, env=env
    )
    os.close(slave)
    captured = b""

    def read_until(marker):
        nonlocal captured
        end = time.monotonic() + 8
        while marker not in captured and time.monotonic() < end:
            ready, _, _ = select.select([master], [], [], 0.05)
            if ready:
                try:
                    captured += os.read(master, 65536)
                except OSError:
                    break
        assert marker in captured, captured.decode(errors="replace")

    try:
        read_until(b"Download")
        os.write(master, (URL + "\r").encode())
        if not fatal:
            read_until(b"Details in Tasks")
            os.write(master, b"\t\t\t")
            time.sleep(0.1)
            os.write(master, b"\x03")
        read_until(b"AFTER-SCREEN")
        assert process.wait(timeout=5) == 0
        assert captured.count(b"\x1b[?1049h") == 1
        assert captured.count(b"\x1b[?1049l") == 1
        assert captured.index(b"\x1b[?1049l") < captured.index(b"AFTER-SCREEN")
        assert termios.tcgetattr(master) == original
        assert b"\x1b[?25h" in captured
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        os.close(master)


@pytest.mark.parametrize("mode", ["compress", "subtitles", "preview"])
@pytest.mark.parametrize("finish", ["success", "error", "cancel", "back"])
def test_feature_results_keep_or_clear_inputs(tmp_path, monkeypatch, mode, finish):
    video = tmp_path / "source.mp4"
    video.touch()
    captions = tmp_path / "source.srt"
    captions.touch()
    entered = asyncio.Event()

    async def execute(request, downloads, lock, cancel, update):
        if request["operation"].startswith("inspect"):
            outcome(update)
            return dict(
                title="source.mp4",
                path=str(video),
                duration=2,
                input_bytes=100,
                choice=dict(width=640, height=360, fps=30),
                video=dict(index=0, codec_name="h264"),
                audio=None,
                audio_count=0,
                captions=dict(count=1, adjusted=0),
                forced=None,
            )
        entered.set()
        if finish == "cancel":
            await cancel.wait()
            outcome(update, "cancelled")
            raise Cancelled("cleaned")
        if finish == "error":
            outcome(update, "failed")
            raise UserError("failed")
        outcome(update)
        return dict(path="/tmp/result.mp4", input_bytes=100, output_bytes=90)

    monkeypatch.setattr(ui, "execute", execute)

    async def scenario():
        async with running(tmp_path) as (screen, pipe):
            screen.activate(mode)
            pipe.send_text(str(video))
            if mode == "subtitles":
                pipe.send_text("\t" + str(captions))
            pipe.send_text("\r")
            await until(lambda: screen.records and screen.records[0].status == "choosing")
            pipe.send_text("\x1b" if finish == "back" else "\r")
            if finish == "cancel":
                await entered.wait()
                pipe.send_text("\x03\x03")
            await until(lambda: screen.records[0].ended_tick is not None)
            assert (
                screen.records[0].status
                == dict(
                    success="succeeded", error="failed", cancel="cancelled", back="not_started"
                )[finish]
            )
            await until(lambda: hasattr(screen.app.layout.current_control, "buffer"))
            from prompt_toolkit.layout.controls import BufferControl

            fields = [
                c.buffer.text
                for c in screen.pages[mode].layout.find_all_controls()
                if isinstance(c, BufferControl)
            ]
            assert fields == (
                [""] * (2 if mode == "subtitles" else 1)
                if finish == "success"
                else [str(video)] + ([str(captions)] if mode == "subtitles" else [])
            )

    asyncio.run(scenario())


def test_centered_header_resize_languages_and_monochrome(tmp_path):
    from prompt_toolkit.output import ColorDepth
    from prompt_toolkit.utils import get_cwidth

    class Output(DummyOutput):
        columns, rows = 80, 30

        def get_size(self):
            return Size(rows=self.rows, columns=self.columns)

        def get_default_color_depth(self):
            return ColorDepth.DEPTH_1_BIT

    output = Output()

    def rows(screen):
        data = screen.app.renderer._last_screen.data_buffer
        return [
            "".join(data[y][x].char for x in range(output.columns)).rstrip()
            for y in range(output.rows)
        ]

    def centered(line):
        left = len(line) - len(line.lstrip())
        assert abs(left - (output.columns - get_cwidth(line.strip())) // 2) <= 1

    async def scenario():
        async with running(tmp_path, output) as (screen, pipe):
            for language in ("en", "zh-CN"):
                set_language(language)
                for mode in ui.MODES:
                    screen.activate(mode)
                    await asyncio.sleep(0.06)
                    rendered = rows(screen)
                    assert not rendered[0]
                    assert rendered[1].strip() == "█▄█ ▀█▀ █▀▄ █▀█ █▀▀ █▄▀"
                    assert not rendered[4] and not rendered[7]
                    for row in rendered[1:4] + [rendered[5]]:
                        centered(row)
                    top, bottom = rendered[5:7]
                    tabs = top + bottom
                    assert tabs.count("[") == tabs.count("]") == 1
                    assert f"[{t('mode.' + mode)}]" in tabs
                    for row, modes in (
                        (top, ("download", "hls", "compress", "aspect")),
                        (bottom, ("subtitles", "preview", "tasks")),
                    ):
                        labels = [t("mode." + key) for key in modes]
                        positions = [row.index(label) for label in labels]
                        assert positions == sorted(positions)
                    for first, second in zip(ui.MODES[:3], ui.MODES[4:]):
                        assert get_cwidth(top[: top.index(t("mode." + first))]) == get_cwidth(
                            bottom[: bottom.index(t("mode." + second))]
                        )
                    assert "Ctrl+C" in "\n".join(rendered)
                    (tmp_path / f"{language}-{mode}.txt").write_text("\n".join(rendered))
            for width, height in ((52, 20), (65, 30), (100, 20), (80, 30)):
                output.columns, output.rows = width, height
                screen.app._on_resize()
                await asyncio.sleep(0.08)
                rendered = rows(screen)
                if width < 70 or height < 24:
                    assert rendered[0].strip() == "YTDock"
                    centered(rendered[0])
                else:
                    assert rendered[1].strip().startswith("█▄█")
                assert "Ctrl+C" in "\n".join(rendered)
                assert "Terminal too small" not in "\n".join(rendered)
            set_language("en")
            output.columns, output.rows = 52, 20
            screen.activate("tasks", navigation=True)
            for width, tab_rows in ((52, 3), (65, 2)):
                output.columns = width
                screen.app._on_resize()
                await asyncio.sleep(0.08)
                top, *tabs, bottom = [row.strip() for row in rows(screen)[1 : 3 + tab_rows]]
                assert top.startswith("╭") and top.endswith("╮")
                assert bottom.startswith("╰") and bottom.endswith("╯")
                assert all(row.startswith("│") and row.endswith("│") for row in tabs)
                assert "YT Download" in tabs[0] and "cURL/hls Download" in tabs[0]
                assert "[Tasks]" in tabs[-1]
            output.columns = 52
            screen.app._on_resize()
            screen.activate("download", navigation=True)
            pipe.send_text("\x1b[B")
            await until(lambda: screen.active == "aspect")

    asyncio.run(scenario())


@pytest.mark.parametrize("captions", [False, True])
@pytest.mark.parametrize("locale", ["en", "zh-CN"])
def test_navigation_focus_cycle_download_render(tmp_path, monkeypatch, captions, locale):
    class Output(DummyOutput):
        def get_size(self):
            return Size(rows=45, columns=110)

    async def execute(request, *args):
        info = metadata()
        if not captions:
            info["caption"] = None
        return info

    monkeypatch.setattr(ui, "execute", execute)

    async def scenario():
        async with running(tmp_path, Output()) as (screen, pipe):
            set_language(locale)
            pipe.send_text(URL + "\r")
            await until(lambda: screen.records and screen.records[0].status == "choosing")
            resolution = screen.app.layout.current_control
            pipe.send_text("ws[]\r")
            await asyncio.sleep(0.05)
            assert screen.records[0].status == "choosing"
            assert screen.app.layout.current_control is resolution
            controls = [resolution]
            for _ in range(2 if captions else 1):
                pipe.send_text("\t")
                await asyncio.sleep(0.05)
                controls.append(screen.app.layout.current_control)
            assert len(set(controls)) == len(controls)
            await asyncio.sleep(0.1)
            rendered = "\n".join(
                "".join(c.char for _, c in sorted(row.items()))
                for _, row in sorted(screen.app.renderer._last_screen.data_buffer.items())
            )
            label = "Enter to Confirm" if locale == "en" else "回车确认"
            assert label in rendered and f"[{label}]" not in rendered
            assert ("[YT Download]" if locale == "en" else "[YT 下载]") in rendered
            (tmp_path / f"focus-{locale}-{captions}.txt").write_text(rendered)
            pipe.send_text("\t")
            await until(lambda: screen.app.layout.current_control is screen.nav_control)
            await asyncio.sleep(0.1)
            nav_render = "\n".join(
                "".join(c.char for _, c in sorted(row.items()))
                for _, row in sorted(screen.app.renderer._last_screen.data_buffer.items())
            )
            assert "╭" in nav_render and "╰" in nav_render
            assert f"❯ [{t('mode.download')}]" not in nav_render
            (tmp_path / f"navigation-{locale}-{captions}.txt").write_text(nav_render)
            pipe.send_text("\x0f\t\x1b")
            await asyncio.sleep(0.6)
            assert screen.app.layout.current_control is screen.nav_control
            pipe.send_text("\x1b[Z")
            await until(lambda: screen.app.layout.current_control is controls[-1])
            for control in reversed(controls[:-1]):
                pipe.send_text("\x1b[Z")
                await until(lambda: screen.app.layout.current_control is control)
            pipe.send_text("\x1b[Z")
            await until(lambda: screen.app.layout.current_control is screen.nav_control)
            pipe.send_text("\t")
            await until(lambda: screen.app.layout.current_control is resolution)

    asyncio.run(scenario())


def test_aspect_custom_input_in_main_screen(tmp_path, monkeypatch):
    video = tmp_path / "source.mp4"
    video.touch()
    submitted = []

    async def execute(request, downloads, lock, cancel, update):
        outcome(update)
        if request["operation"] == "inspect_local":
            return {"title": video.name, "video": {"width": 1920, "height": 1080}}
        submitted.append(request["ratio"])
        return {"path": "/tmp/ratio-fixed.mp4"}

    monkeypatch.setattr(ui, "execute", execute)

    async def scenario():
        async with running(tmp_path) as (screen, pipe):
            await navigate(screen, pipe, "aspect")
            pipe.send_text(str(video) + "\r")
            await until(lambda: screen.records and screen.records[0].status == "choosing")
            pipe.send_text("\x1b[B" * 4)
            await until(lambda: hasattr(screen.app.layout.current_control, "buffer"))
            pipe.send_text("\x01\x0b7:5")
            await until(lambda: screen.app.layout.current_control.buffer.text == "7:5")
            screen.activate("download")
            screen.activate("aspect")
            assert screen.app.layout.current_control.buffer.text == "7:5"
            pipe.send_text("\r")
            await until(lambda: submitted == ["7:5"])

    asyncio.run(scenario())


def test_mac_preview_tui_exports_report_2_profile(tmp_path, monkeypatch):
    import shutil
    import subprocess
    from pathlib import Path

    from ytdock.storage import instance_lock

    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("requires FFmpeg and ffprobe")
    encoders = subprocess.check_output([ffmpeg, "-v", "error", "-encoders"])
    if b"libaom-av1" not in encoders:
        pytest.skip("requires AV1 fixture encoder")
    source = tmp_path / "sample.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=1920x1080:r=30:d=2",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=stereo",
            "-shortest",
            "-c:v",
            "libaom-av1",
            "-cpu-used",
            "8",
            "-usage",
            "realtime",
            "-c:a",
            "aac",
            str(source),
        ],
        check=True,
    )
    original = source.read_bytes()
    events = []
    execute = ui.execute

    async def observe(request, downloads, lock, cancel, update):
        def relay(event):
            events.append(event)
            if event.get("finished"):
                assert (downloads / "sample.preview.mp4").is_file()
            update(event)

        return await execute(request, downloads, lock, cancel, relay)

    monkeypatch.setattr(ui, "execute", observe)

    async def scenario(lock):
        async with running(tmp_path) as (screen, pipe):
            screen.paths.update(ffmpeg=ffmpeg, ffprobe=ffprobe)
            screen.lock = lock
            await navigate(screen, pipe, "preview")
            pipe.send_text(str(source) + "\r")
            await until(lambda: screen.records and screen.records[0].status == "choosing")
            pipe.send_text("\r")
            async with asyncio.timeout(40):
                while screen.records[0].ended_tick is None:
                    await asyncio.sleep(0.03)
            record = screen.records[0]
            assert record.status == "succeeded", record.reason
            output = Path(record.result["path"])
            assert output == tmp_path / "sample.preview.mp4"
            assert output.stat().st_size <= source.stat().st_size * 1.5
            assert "100%" in screen.notification()
            assert record.result["path"] in screen.notification()
            assert not screen.processing

    with instance_lock(tmp_path / "state") as lock:
        asyncio.run(scenario(lock))
    percentages = [event["done"] for event in events if "done" in event]
    assert percentages == sorted(percentages)
    assert percentages[0] == 0 and percentages[-1] == 100
    assert any(5 < value <= 85 for value in percentages)
    assert source.read_bytes() == original
    assert not list(tmp_path.glob(".ytdock-task-*"))


def test_mac_preview_oversize_decision(tmp_path, monkeypatch):
    import shutil
    import subprocess

    from ytdock.storage import instance_lock

    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("requires FFmpeg and ffprobe")
    source = tmp_path / "small.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=320x180:r=25:d=4",
            "-c:v",
            "libx264",
            "-crf",
            "42",
            str(source),
        ],
        check=True,
    )
    questions = []
    execute = ui.execute

    async def observe(request, downloads, lock, cancel, update):
        def relay(event):
            if question := event.get("preview_confirmation"):
                questions.append(question)
            return update(event)

        return await execute(request, downloads, lock, cancel, relay)

    monkeypatch.setattr(ui, "execute", observe)

    async def choose(lock, answer):
        async with running(tmp_path) as (screen, pipe):
            screen.paths.update(ffmpeg=ffmpeg, ffprobe=ffprobe)
            screen.lock = lock
            await navigate(screen, pipe, "preview")
            pipe.send_text(str(source) + "\r")
            await until(lambda: screen.records and screen.records[0].status == "choosing")
            pipe.send_text("\x1b[B\x1b[B\r")
            await until(lambda: questions)
            assert "Actual output" in questions.pop() and not list(tmp_path.glob("*.preview.mp4"))
            pipe.send_text(answer)
            await until(lambda: screen.records[0].ended_tick is not None)
            return screen.records[0].status

    with instance_lock(tmp_path / "state") as lock:
        assert asyncio.run(choose(lock, "n")) == "cancelled"
        assert not list(tmp_path.glob("*.preview.mp4"))
        assert asyncio.run(choose(lock, "y")) == "succeeded"
    assert (tmp_path / "small.preview.mp4").stat().st_size * 10 > source.stat().st_size * 15
    assert not list(tmp_path.glob(".ytdock-task-*"))
