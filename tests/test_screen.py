import asyncio
from contextlib import asynccontextmanager

import pytest
from prompt_toolkit.application.current import create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from ytdock import controller, ui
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


@pytest.mark.parametrize("fail", [False, True])
def test_hls_tab_keeps_paste_and_selects_resolution_and_filename(tmp_path, monkeypatch, fail):
    from ytdock.hls import parse_request
    from ytdock.hls_diagnostics import ffmpeg_failure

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
        if fail:
            update({"stage": "stage.downloading_video"})
            raise ffmpeg_failure(
                b"[http @ 0x12] HTTP error 403 https://example.test/?sig=signed", 1
            )
        return {"path": str(downloads / "旅行 剪辑 (1).mp4")}

    monkeypatch.setattr(controller, "execute", execute)

    async def scenario():
        async with running(tmp_path) as (screen, pipe):
            await navigate(screen, pipe, "hls")
            pipe.send_text("\x1b[200~" + command + "\x1b[201~")
            await until(lambda: screen.app.current_buffer.text == command)
            await navigate(screen, pipe, "download")
            await navigate(screen, pipe, "hls")
            await until(lambda: screen.app.current_buffer.text == command)
            pipe.send_text("\r")
            await until(lambda: screen.records and screen.records[0].id in screen.config_pages)
            pipe.send_text("\x1b[B\t" + "\x7f" * len("video.mp4") + "旅行 剪辑.mp4\t\r")
            await until(lambda: screen.records[0].status == ("failed" if fail else "succeeded"))
            assert requests[0]["hls"] == parse_request(command)
            assert requests[1]["choice"] == choices[1]
            assert requests[1]["variant"] == {"video_url": "https://example.test/720.m3u8"}
            assert requests[1]["filename"] == "旅行 剪辑.mp4"
            record = screen.records[0]
            details = record.details()
            assert "旅行 剪辑.mp4" in details
            if fail:
                assert "HTTP 403" in details and t("stage.downloading_video") in details
            else:
                assert "100.0%" in screen.notification()
                assert record.title == "旅行 剪辑 (1).mp4"
                assert "旅行 剪辑 (1).mp4" in details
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
def test_task_outcomes_and_cleared_input(tmp_path, monkeypatch, finish):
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

    monkeypatch.setattr(controller, "execute", execute)

    async def scenario():
        async with running(tmp_path) as (screen, pipe):
            pipe.send_text(URL + "\r")
            await until(lambda: screen.records and screen.records[0].id in screen.config_pages)
            pipe.send_text("\t\t\r")
            await entered.wait()
            if finish == "cancel":
                await navigate(screen, pipe, "tasks")
                pipe.send_text(" \r")
                await until(lambda: screen.records[0].status == "cancelling")
                await navigate(screen, pipe, "download")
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
            assert screen.app.layout.current_control.buffer.text == ""
            assert screen.notices["download"] is record
            await navigate(screen, pipe, "tasks")
            pipe.send_text("\x1b[C\r")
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

    monkeypatch.setattr(controller, "execute", execute)

    async def scenario():
        async with running(tmp_path) as (screen, pipe):
            pipe.send_text(URL + "\r")
            await until(lambda: screen.records and screen.records[0].id in screen.config_pages)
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
            await until(lambda: downloads == 1 and screen.records[0].id in screen.config_pages)
            assert len(screen.records) == 1
            pipe.send_text("\x1b")
            await until(lambda: screen.records[0].status == "not_started")
            pipe.send_text(URL + "\r")
            await until(lambda: len(screen.records) == 2)
            assert screen.records[1].status == "not_started"
            assert screen.notices["download"] is screen.records[0]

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
            pipe.send_text("\x1b[C\r")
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
from ytdock import controller
from ytdock.core import UserError
from ytdock.screen import Screen
async def execute(*args):
    if os.environ.get("INJECT_FATAL"): raise RuntimeError("injected failure")
    raise UserError("injected task error")
controller.execute=execute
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
def test_feature_results_leave_submitted_inputs_clear(tmp_path, monkeypatch, mode, finish):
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

    monkeypatch.setattr(controller, "execute", execute)

    async def scenario():
        async with running(tmp_path) as (screen, pipe):
            screen.activate(mode)
            pipe.send_text(str(video))
            if mode == "subtitles":
                pipe.send_text("\t" + str(captions))
            pipe.send_text("\r")
            await until(lambda: screen.records and screen.records[0].id in screen.config_pages)
            pipe.send_text("\x1b" if finish == "back" else "\r")
            if finish == "cancel":
                await entered.wait()
                await navigate(screen, pipe, "tasks")
                pipe.send_text(" \r")
                await until(lambda: screen.records[0].status == "cancelled")
                await navigate(screen, pipe, mode)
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
                [str(video)] + ([str(captions)] if mode == "subtitles" else [])
                if finish == "back"
                else [""] * (2 if mode == "subtitles" else 1)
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

    monkeypatch.setattr(controller, "execute", execute)

    async def scenario():
        async with running(tmp_path, Output()) as (screen, pipe):
            set_language(locale)
            pipe.send_text(URL + "\r")
            await until(lambda: screen.records and screen.records[0].id in screen.config_pages)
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

    monkeypatch.setattr(controller, "execute", execute)

    async def scenario():
        async with running(tmp_path) as (screen, pipe):
            await navigate(screen, pipe, "aspect")
            pipe.send_text(str(video) + "\r")
            await until(lambda: screen.records and screen.records[0].id in screen.config_pages)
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
            "-threads",
            "2",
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
    execute = controller.execute

    async def observe(request, downloads, lock, cancel, update):
        def relay(event):
            events.append(event)
            if event.get("finished"):
                assert (downloads / "sample.preview.mp4").is_file()
            update(event)

        return await execute(request, downloads, lock, cancel, relay)

    monkeypatch.setattr(controller, "execute", observe)

    async def scenario(lock):
        async with running(tmp_path) as (screen, pipe):
            screen.paths.update(ffmpeg=ffmpeg, ffprobe=ffprobe)
            screen.lock = lock
            await navigate(screen, pipe, "preview")
            pipe.send_text(str(source) + "\r")
            await until(lambda: screen.records and screen.records[0].id in screen.config_pages)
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
            assert screen.queue.active is None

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
    execute = controller.execute

    async def observe(request, downloads, lock, cancel, update):
        def relay(event):
            if question := event.get("preview_confirmation"):
                questions.append(question)
            return update(event)

        return await execute(request, downloads, lock, cancel, relay)

    monkeypatch.setattr(controller, "execute", observe)

    async def choose(lock, answer):
        async with running(tmp_path) as (screen, pipe):
            screen.paths.update(ffmpeg=ffmpeg, ffprobe=ffprobe)
            screen.lock = lock
            await navigate(screen, pipe, "preview")
            pipe.send_text(str(source) + "\r")
            await until(lambda: screen.records and screen.records[0].id in screen.config_pages)
            pipe.send_text("\x1b[B\x1b[B\r")
            await until(lambda: questions)
            assert "Actual output" in questions.pop() and not list(tmp_path.glob("*.preview.mp4"))
            await navigate(screen, pipe, "tasks")
            pipe.send_text("\r" + answer)
            await until(lambda: screen.records[0].ended_tick is not None)
            return screen.records[0].status

    with instance_lock(tmp_path / "state") as lock:
        assert asyncio.run(choose(lock, "n")) == "cancelled"
        assert not list(tmp_path.glob("*.preview.mp4"))
        assert asyncio.run(choose(lock, "y")) == "succeeded"
    assert (tmp_path / "small.preview.mp4").stat().st_size * 10 > source.stat().st_size * 15
    assert not list(tmp_path.glob(".ytdock-task-*"))


async def choose_download(screen, pipe, url=URL):
    screen.activate("download")
    pipe.send_text(url + "\r")
    await until(lambda: screen.visible_page().record is not None)
    return screen.visible_page().record


def test_queue_promotion_and_retry_order_confirmed_exports(tmp_path, monkeypatch):
    release_export, release_second = asyncio.Event(), asyncio.Event()
    urls = [URL, *(f"https://youtu.be/BaW_jenozK{letter}" for letter in "cdef")]
    started = []

    async def execute(request, downloads, lock, cancel, update):
        video_id = request["url"].rsplit("=", 1)[-1]
        if request["operation"] == "inspect":
            return metadata() | {"title": video_id, "id": video_id}
        started.append(video_id)
        if video_id == urls[0][-11:]:
            update({"stage": "stage.verifying_file", "done": 52, "total": 1000})
            await release_export.wait()
        if video_id == urls[3][-11:] and started.count(video_id) == 1:
            raise UserError("Export failed")
        if video_id == urls[2][-11:]:
            await release_second.wait()
        return {"path": str(downloads / (video_id + ".mp4"))}

    monkeypatch.setattr(controller, "execute", execute)

    async def scenario():
        async with running(tmp_path) as (screen, pipe):
            try:
                a = await choose_download(screen, pipe)
                pipe.send_text("\t\t\r")
                await until(lambda: a.percentage() == "05.2%")

                records = []
                for url in urls[1:]:
                    record = await choose_download(screen, pipe, url)
                    assert screen.queue.position(record) is None
                    pipe.send_text("\t\t\r")
                    await until(lambda: record.status == "queued")
                    records.append(record)
                b, c, d, e = records
                assert screen.task_sections()[0] == [a, b, c, d, e]

                screen.activate("tasks")
                pipe.send_text("\x1b[B" * 2 + " \r")
                await until(lambda: screen.queue.position(c) == 1)
                pipe.send_text("\x1b[B" * 2 + "\r \r")
                await until(lambda: screen.queue.position(d) == 1)
                assert getattr(screen.task_view[0].current_control, "record", None) is None
                assert screen.task_selections[0] == d.id
                assert screen.task_sections()[0] == [a, d, c, b, e]
                pipe.send_text("\x1b[B" * 3 + " \x1b[B\r")
                await until(lambda: e.status == "cancelled")

                release_export.set()
                await until(lambda: c.status == "processing")
                assert d.status == "failed"
                pipe.send_text("\x1b[C\rr")
                await until(lambda: len(screen.records) == 6)
                retry = screen.records[0]
                assert retry.retry_of == d.id and retry.parameters == d.parameters
                assert screen.queue.position(b) == 1 and screen.queue.position(retry) == 2
                release_second.set()
                await until(lambda: retry.status == "succeeded")
                assert started == [
                    url[-11:] for url in (urls[0], urls[3], urls[2], urls[1], urls[3])
                ]
                assert b.saved["output"].endswith(urls[1][-11:] + ".mp4")
            finally:
                release_export.set()
                release_second.set()

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["inspect", "confirmation"])
def test_ctrl_c_drains_active_work_and_releases_session(tmp_path, monkeypatch, phase):
    cleaning, release = asyncio.Event(), asyncio.Event()
    calls = []
    kept = tmp_path / "published.mp4"
    kept.touch()
    source = tmp_path / "source.mov"
    source.touch()

    async def execute(request, downloads, lock, cancel, update):
        calls.append(request["operation"])
        if request["operation"] == "inspect":
            return metadata()
        if phase == "confirmation" and request["operation"] == "inspect_preview":
            return dict(title=source.name, forced=None, audio=None)
        if phase == "confirmation":
            assert not await update({"preview_confirmation": "Accept the larger output?"})
        await cancel.wait()
        cleaning.set()
        await release.wait()
        outcome(update, "cancelled", saved={"source": str(kept)})
        raise Cancelled("cleaned")

    monkeypatch.setattr(controller, "execute", execute)

    async def scenario():
        async with running(tmp_path) as (screen, pipe):
            try:
                screen.activate("preview")
                pipe.send_text(str(source) + "\r")
                await until(lambda: calls)
                if phase == "confirmation":
                    await until(lambda: screen.records[0].id in screen.config_pages)
                    pipe.send_text("\r")
                    await until(lambda: screen.records[0].status == "confirming")
                    assert screen.records[0].percentage() == "--"
                    waiting = await choose_download(screen, pipe)
                    pipe.send_text("\t\t\r")
                    await until(lambda: waiting.status == "queued")
                else:
                    screen.activate("download")
                pipe.send_text("\x03\x03\x03")
                await cleaning.wait()
                assert screen.app.is_running and not screen.queue.waiting
                assert screen.exit_task and not screen.exit_task.done()
            finally:
                release.set()
            await until(lambda: screen.content_layout is None)
            assert not screen.records and not screen.queue.jobs and not screen.pages
            assert kept.exists()
            assert calls == (
                ["inspect_preview", "mac_preview", "inspect"]
                if phase == "confirmation"
                else ["inspect_preview"]
            )

    asyncio.run(scenario())


def test_queue_pauses_when_worker_exit_is_unconfirmed(tmp_path, monkeypatch):
    release = asyncio.Event()
    calls = []

    async def execute(request, downloads, lock, cancel, update):
        calls.append(request["operation"])
        if request["operation"] == "inspect":
            return metadata()
        await release.wait()
        update({"task_outcome": {"stop_unconfirmed": True}})
        raise UserError("Subprocess still running")

    monkeypatch.setattr(controller, "execute", execute)

    async def scenario():
        async with running(tmp_path) as (screen, pipe):
            try:
                record = await choose_download(screen, pipe)
                pipe.send_text("\t\t\r")
                await until(lambda: record.status == "processing")
                waiting = await choose_download(screen, pipe)
                pipe.send_text("\t\t\r")
                await until(lambda: waiting.status == "queued")
                screen.activate("tasks")
                pipe.send_text("d\ry")
                await until(lambda: record.status == "cancelling")
                release.set()
                await until(lambda: screen.queue.paused and screen.queue.active is None)
                assert calls == ["inspect", "download", "inspect"]
                assert record.status == "failed" and record in screen.records
                assert screen.queue.position(screen.records[0]) == 1
                assert "Queue paused" in screen.notification()
            finally:
                release.set()

    asyncio.run(scenario())


def test_task_tables_use_display_width_and_keep_file_extension(tmp_path):
    from prompt_toolkit.formatted_text import fragment_list_to_text
    from prompt_toolkit.utils import get_cwidth

    class Output(DummyOutput):
        columns = 80

        def get_size(self):
            return Size(rows=24, columns=self.columns)

    output = Output()

    async def scenario():
        async with running(tmp_path, output) as (screen, pipe):
            full_name = "一段很长很长的中文字幕视频.mp4"
            active = screen.begin("subtitles", {"video": full_name})
            active.status = "choosing"
            done = screen.begin("compress", {"video": "Short.mov"})
            done.parameters = {"profile": "size"}
            done.finish("succeeded")
            screen.activate("tasks")
            control = screen.task_view[0].current_control

            def text():
                return fragment_list_to_text(screen.task_view[0].current_control.text())

            controls = list(screen.app.layout.find_all_controls())
            strip = next(
                item for item in controls if getattr(item, "text", None) == screen.task_navigation
            )
            assert (
                controls.index(screen.nav_control) < controls.index(strip) < controls.index(control)
            )
            assert "[Active and queued]" in fragment_list_to_text(strip.text())
            assert "Short.mov" not in text()
            assert "Progress" in text()
            output.columns = 52
            lines = text().splitlines()
            assert not any("Progress" in line for line in lines)
            (row,) = [line for line in lines if "Burn subtitles" in line]
            assert "….mp4" in row and full_name not in row
            assert get_cwidth(row) <= 50
            assert "Awaiting selection" in row
            pipe.send_text("\r")
            await until(lambda: screen.task_view[0].current_control is not control)
            assert full_name in screen.task_view[0].current_control.record.details()
            pipe.send_text("\x1b[C")
            await until(lambda: screen.task_tab == 1)
            assert "[Finished]" in fragment_list_to_text(strip.text())
            assert "Short.mov" in text() and "Burn subtitles" not in text()
            pipe.send_text("\x1b[D")
            await until(lambda: screen.task_tab == 0)
            assert "Burn subtitles" in text() and screen.task_selections[0] == active.id

    asyncio.run(scenario())


def test_enqueue_clears_input_and_delete_waits_for_active_cleanup(tmp_path, monkeypatch):
    cleaning, release = asyncio.Event(), asyncio.Event()
    calls = []
    source = tmp_path / "source.mov"
    source.touch()
    published = tmp_path / "published.mp4"
    published.touch()

    async def execute(request, downloads, lock, cancel, update):
        operation = request["operation"]
        calls.append(operation)
        if operation == "inspect_preview":
            return dict(title=source.name, forced=None, audio=None)
        if operation == "mac_preview":
            assert not await update({"preview_confirmation": "Accept the larger output?"})
            assert cancel.is_set()
            cleaning.set()
            await release.wait()
            outcome(update, "cancelled", saved={"source": str(published)})
            raise Cancelled("cleaned")
        if operation == "download":
            return {"path": str(published)}
        info = metadata()
        info["choices"].append(
            Choice("other", None, 480, 270, 30, False, None, False, False).to_dict()
        )
        return info

    monkeypatch.setattr(controller, "execute", execute)

    async def scenario():
        async with running(tmp_path) as (screen, pipe):
            try:
                screen.activate("preview")
                pipe.send_text(str(source) + "\r")
                await until(lambda: screen.records and screen.records[0].id in screen.config_pages)
                active = screen.records[0]
                pipe.send_text("\r")
                await until(lambda: active.status == "confirming")
                first = await choose_download(screen, pipe)
                assert screen.pages["download"].buffers[0].text == URL
                assert "Added to queue" not in screen.notification()
                assert not screen.queue.waiting
                pipe.send_text("\x1b[B\t\x1b[B")
                assert first.status == "choosing"
                pipe.send_text("\t\r")
                await until(lambda: first.status == "queued")
                assert first.parameters["choice"]["height"] == 270
                assert first.parameters["subtitles"] is True
                assert screen.app.current_buffer.text == ""
                assert "Added to queue" in screen.notification()

                second = await choose_download(screen, pipe, "https://youtu.be/BaW_jenozKd")
                pipe.send_text("\t\t\r")
                await until(lambda: second.status == "queued")
                assert screen.app.current_buffer.text == ""
                unconfirmed = await choose_download(screen, pipe, "https://youtu.be/BaW_jenozKe")
                assert len(screen.queue.waiting) == 2

                screen.activate("tasks")
                # Active export, unconfirmed selection, and then the queue.
                pipe.send_text("\x1b[B\x1b[Bd\ry")
                await until(lambda: first not in screen.records)
                assert first.id not in screen.queue.jobs
                assert screen.queue.position(second) == 1
                pipe.send_text("\x1b[A\r ")
                await until(lambda: screen.modal is not None)
                from prompt_toolkit.formatted_text import fragment_list_to_text

                menu = fragment_list_to_text(screen.app.layout.current_control.text())
                assert menu.splitlines()[-1].strip() == "Cancel"
                pipe.send_text("\x1b[B" * 2 + "\r")
                await until(lambda: screen.modal is None)
                assert active.status == "confirming" and active in screen.records
                assert getattr(screen.task_view[0].current_control, "record", None) is None

                pipe.send_text("\r")
                await until(
                    lambda: getattr(screen.task_view[0].current_control, "record", None) is active
                )
                pipe.send_text(" \x1b[B\r")
                await until(lambda: len(screen.modal_stack) == 2)
                pipe.send_text("\r")
                await asyncio.sleep(0.05)
                assert len(screen.modal_stack) == 2 and not cleaning.is_set()
                pipe.send_text("n")
                await until(lambda: len(screen.modal_stack) == 1)
                assert active.status == "confirming" and active in screen.records
                pipe.send_text("\ry")
                await until(cleaning.is_set)
                assert screen.modal is None
                assert active.status == "cancelling" and active in screen.records
                assert calls == ["inspect_preview", "mac_preview", "inspect", "inspect", "inspect"]
                assert getattr(screen.task_view[0].current_control, "record", None) is None
                assert screen.task_tab == 0 and screen.task_selections[0] == active.id

                release.set()
                await until(lambda: second.status == "succeeded")
                assert active not in screen.records
                assert active.id not in screen.queue.jobs
                assert calls[-1] == "download" and calls.count("download") == 1
                assert published.is_file()
                pipe.send_text("d\ry")
                await until(lambda: unconfirmed not in screen.records)
                assert unconfirmed.id not in screen.config_pages
                assert not screen.queue.jobs
                screen.activate("download")
                assert screen.app.current_buffer.text == "https://youtu.be/BaW_jenozKe"
            finally:
                release.set()

    asyncio.run(scenario())


def test_delete_finished_record_keeps_published_file(tmp_path, monkeypatch):
    published = tmp_path / "published.mp4"
    published.touch()

    async def scenario():
        async with running(tmp_path) as (screen, pipe):
            record = screen.begin("compress", {"video": "source.mov"})
            record.saved["output"] = str(published)
            record.finish("succeeded")
            screen.activate("tasks")
            pipe.send_text("\x1b[C\x1b[3~\ry")
            await until(lambda: not screen.records)
            assert published.is_file()

    asyncio.run(scenario())


def test_check_finishes_on_its_own_tab_without_enqueuing(tmp_path, monkeypatch):
    release = asyncio.Event()

    async def execute(request, downloads, lock, cancel, update):
        assert request["operation"] == "inspect"
        await release.wait()
        return metadata()

    monkeypatch.setattr(controller, "execute", execute)

    async def scenario():
        async with running(tmp_path) as (screen, pipe):
            try:
                pipe.send_text(URL + "\r")
                await until(lambda: screen.records and screen.queue.checks)
                record = screen.records[0]
                assert record.status == "reading"
                assert not screen.queue.waiting and screen.queue.active is None
                screen.activate("hls")
                release.set()
                await until(lambda: record.id in screen.config_pages)
                assert screen.active == "hls"
                screen.activate("download")
                assert screen.visible_page().record is record
                assert screen.pages["download"].buffers[0].text == URL
                assert not screen.queue.waiting and screen.queue.active is None
            finally:
                release.set()

    asyncio.run(scenario())
