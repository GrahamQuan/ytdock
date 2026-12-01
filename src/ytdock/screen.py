"""One alternate-screen Application with retained pages and an in-memory task tab."""

import asyncio
import sys
from contextvars import ContextVar
from pathlib import PurePath

from prompt_toolkit.application import Application
from prompt_toolkit.data_structures import Point
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import fragment_list_to_text
from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings
from prompt_toolkit.key_binding.key_bindings import ConditionalKeyBindings
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.containers import WindowAlign
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.utils import get_cwidth

from .core import safe_text
from .history import Record
from .i18n import LANGUAGES, get_language, language_name, set_language, t
from .task_queue import TaskQueue

_CURRENT = ContextVar("ytdock_screen", default=None)
_MODE = ContextVar("ytdock_mode", default="download")
_RECORD = ContextVar("ytdock_record", default=None)


def current_screen():
    return _CURRENT.get()


class Page:
    """A layout and completion future; not a terminal Application."""

    def __init__(self, screen, layout, key_bindings=None, **kwargs):
        self.screen, self.layout, self.key_bindings = screen, layout, key_bindings or KeyBindings()
        self.mode = _MODE.get()
        self.record = _RECORD.get()
        self.future = None

    @property
    def is_running(self):
        return bool(self.future and not self.future.done() and self.screen.app.is_running)

    def exit(self, result=None, exception=None):
        if self.future and not self.future.done():
            if exception:
                self.future.set_exception(exception)
            else:
                self.future.set_result(result)

    def invalidate(self):
        self.screen.app.invalidate()

    async def run_async(self):
        self.future = asyncio.get_running_loop().create_future()
        if self.record is None:
            self.screen.restore_input(self)
            self.buffers = [
                control.buffer
                for control in self.layout.find_all_controls()
                if isinstance(control, BufferControl)
            ]
            self.initial_text = [buffer.text for buffer in self.buffers]
            self.screen.pages[self.mode] = self
        else:
            self.screen.config_pages[self.record.id] = self
        try:
            if self is self.screen.visible_page() and not self.screen.queue.closing:
                self.screen.show()
            return await self.future
        finally:
            if self.record is None:
                self.screen.save_input(self)

    def draft_unchanged(self):
        return (
            self.future
            and not self.future.done()
            and ([buffer.text for buffer in self.buffers] == self.initial_text)
        )

    def clear_draft(self):
        for buffer in self.buffers:
            buffer.reset()
        self.initial_text = [buffer.text for buffer in self.buffers]
        self.screen.input_snapshots.pop(self.mode, None)


class TerminalApplication(Application):
    def __init__(self, owner, **kwargs):
        self.owner = owner
        super().__init__(**kwargs)

    def exit(self, result=None, exception=None, style=""):
        if isinstance(exception, (KeyboardInterrupt, EOFError)):
            return self.owner.request_exit()
        page = self.owner.visible_page()
        if page:
            self.owner.capture_focus()
            page.exit(result, exception)

    def terminate(self, result=None, exception=None):
        if self.is_running and self.future is not None and not self.future.done():
            super().exit(result=result, exception=exception)


class DetailControl(FormattedTextControl):
    def __init__(self, record):
        self.record, self.row, self.count = record, 0, 1
        self.details = record.details
        super().__init__(
            "", focusable=True, show_cursor=False, get_cursor_position=lambda: Point(0, self.row)
        )

    def create_content(self, width, height):
        lines = []
        for line in self.details().splitlines():
            chunk, cells = "", 0
            for char in line:
                size = get_cwidth(char)
                if cells + size > max(1, width) and chunk:
                    lines.append(chunk)
                    chunk, cells = "", 0
                chunk += char
                cells += size
            lines.append(chunk)
        self.count = len(lines)
        self.row = min(self.row, max(0, self.count - 1))
        self.text = "\n".join(lines)
        return super().create_content(width, height)


def focus_controls(container):
    if isinstance(container, ConditionalContainer):
        child = container.content if container.filter() else container.alternative_content
        return focus_controls(child) if child else []
    if isinstance(container, Window):
        return [container.content] if container.content.is_focusable() else []
    return list(
        dict.fromkeys(c for child in container.get_children() for c in focus_controls(child))
    )


def required_height(container, width, height):
    """Reserve text/footer height while allowing focused lists to scroll."""
    width = max(1, width)
    if isinstance(container, ConditionalContainer):
        child = container.content if container.filter() else container.alternative_content
        return required_height(child, width, height) if child else 0
    if isinstance(container, Window):
        if container.content.is_focusable():
            if isinstance(container.content, (BufferControl, DetailControl)):
                return 1
            content = container.content.create_content(width, height)
            line = fragment_list_to_text(content.get_line(content.cursor_position.y))
            return max(1, (get_cwidth(line) + width - 1) // width) if container.wrap_lines() else 1
        return container.preferred_height(width, height).preferred
    children = container.get_children()
    if isinstance(container, VSplit):
        return max(
            (required_height(child, max(1, width - 2), height) for child in children), default=0
        )
    if isinstance(container, HSplit):
        return sum(required_height(child, width, height) for child in children)
    return max((required_height(child, width, height) for child in children), default=0)


def table_cell(value, width, *, filename=False, right=False):
    value = safe_text(value)
    if get_cwidth(value) > width:
        suffix = PurePath(value).suffix if filename else ""
        if get_cwidth(suffix) + 2 > width:
            suffix = ""
        budget = width - get_cwidth(suffix) - 1
        prefix = ""
        for char in value:
            budget -= get_cwidth(char)
            if budget < 0:
                break
            prefix += char
        value = prefix + "…" + suffix
    padding = " " * (width - get_cwidth(value))
    return padding + value if right else value + padding


class Screen:
    def __init__(self, paths, downloads, lock):
        from .ui import STYLE

        self.paths, self.downloads, self.lock = paths, downloads, lock
        self.active = "download"
        self.pages, self.records, self.submitted = {}, [], {}
        self.config_pages, self.config_tasks, self.config_ids = {}, {}, {}
        self.selection_settings = {}
        self.notices, self.input_snapshots = {}, {}
        self.deleted_cleanup_reports = []
        self.queue = TaskQueue(self)
        self.exit_task = None
        self.modal_stack, self.modal = [], None
        self.nav_focus = False
        self.nav_control = FormattedTextControl(
            "",
            focusable=Condition(lambda: self.modal is None),
            show_cursor=False,
        )
        self.task_tab = 0
        self.task_selections = [None, None]
        self.task_view = None
        self.tasks = []
        self.keys = KeyBindings()

        can_focus = Condition(lambda: not self.queue.closing)
        on_nav = Condition(
            lambda: (
                not self.queue.closing
                and self.modal is None
                and self.app.layout.current_control is self.nav_control
            )
        )

        def move_focus(event, direction):
            if self.modal:
                candidates = [c for c in self.modal[0].get_focusable_windows()]
                if candidates:
                    event.app.layout.focus(candidates[0])
                return
            candidates = list(
                dict.fromkeys([self.nav_control] + focus_controls(self.content_layout.container))
            )
            current = event.app.layout.current_control
            index = candidates.index(current) if current in candidates else 0
            target = candidates[(index + direction) % len(candidates)]
            event.app.layout.focus(target)
            self.nav_focus = target is self.nav_control
            self.capture_focus()

        @self.keys.add("tab", eager=True, filter=can_focus)
        def next_focus(event):
            move_focus(event, 1)

        @self.keys.add("s-tab", eager=True, filter=can_focus)
        def previous_focus(event):
            move_focus(event, -1)

        def switch(row_offset, column_offset):
            from .ui import MODES, navigation_columns

            columns = navigation_columns(self.app.output.get_size().columns)
            row, column = divmod(MODES.index(self.active), columns)
            column += column_offset
            target = (row + row_offset) * columns + column
            if 0 <= column < columns and 0 <= target < len(MODES):
                self.activate(MODES[target], navigation=True)

        @self.keys.add("left", eager=True, filter=on_nav)
        def left(event):
            switch(0, -1)

        @self.keys.add("right", eager=True, filter=on_nav)
        def right(event):
            switch(0, 1)

        @self.keys.add("up", eager=True, filter=on_nav)
        def up(event):
            switch(-1, 0)

        @self.keys.add("down", eager=True, filter=on_nav)
        def down(event):
            switch(1, 0)

        for key in ("enter", "escape"):
            self.keys.add(key, eager=True, filter=on_nav)(lambda event: None)

        @self.keys.add("c-o", eager=True, filter=can_focus)
        def language(event):
            self.open_language()

        @self.keys.add(
            "c-n",
            eager=True,
            filter=Condition(lambda: self.active in self.pages and self.modal is None) & can_focus,
        )
        def new_input(event):
            self.capture_focus()
            configured_id = self.config_ids.pop(self.active, None)
            page = self.pages[self.active]
            if not configured_id:
                page.clear_draft()
            self.submitted.pop(self.active, None)
            self.nav_focus = False
            self.show()

        for key in ("c-c", "<sigint>"):
            self.keys.add(key, eager=True)(lambda event: self.request_exit())
        self.app = TerminalApplication(
            self,
            layout=Layout(Window()),
            key_bindings=self.keys,
            style=STYLE,
            full_screen=True,
            refresh_interval=0.1,
        )

    def page(self, **kwargs):
        return Page(self, **kwargs)

    def begin(self, mode, inputs):
        record = Record(mode, inputs)
        record.stage = (
            "stage.fetching_information"
            if mode in ("download", "hls")
            else "stage.reading_information"
        )
        record.title = next(iter(inputs.values()), "")
        self.records.insert(0, record)
        self.notices.pop(mode, None)
        return record

    def visible_page(self):
        if task_id := self.config_ids.get(self.active):
            if page := self.config_pages.get(task_id):
                return page
        return self.pages.get(self.active)

    def ready(self, record):
        page = self.pages.get(record.mode)
        if (
            record.mode not in self.config_ids
            and self.submitted.get(record.mode) == record.id
            and page
            and page.draft_unchanged()
        ):
            self.open_configuration(record, activate=False)

    def clear_submitted_input(self, record):
        if self.submitted.get(record.mode) == record.id:
            page = self.pages.get(record.mode)
            if page and page.draft_unchanged():
                page.clear_draft()

    def finished(self, record):
        self.selection_settings.pop(record.id, None)
        current = self.notices.get(record.mode)
        if current is None or current.started_tick <= record.started_tick:
            self.notices[record.mode] = record
        self.app.invalidate()

    def remove_record(self, record):
        if record.cleanup and not record.cleanup["ok"]:
            self.deleted_cleanup_reports.append((record.reason, record.cleanup["residuals"]))
        self.records.remove(record)
        self.selection_settings.pop(record.id, None)
        if self.submitted.get(record.mode) == record.id:
            self.submitted.pop(record.mode)
        if self.notices.get(record.mode) is record:
            self.notices.pop(record.mode)
        if self.task_view and getattr(self.task_view[0].current_control, "record", None) is record:
            self.task_view = None
            if self.active == "tasks" and self.modal is None and not self.queue.closing:
                self.show()

    def open_configuration(self, record, *, activate=True):
        from .workflow import configure

        if activate:
            self.capture_focus()
        self.config_ids[record.mode] = record.id
        if activate:
            self.activate(record.mode, capture=False)
        if record.id in self.config_tasks:
            return

        async def run():
            _CURRENT.set(self)
            _MODE.set(record.mode)
            _RECORD.set(record)
            try:
                await configure(self, record)
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                self.app.terminate(exception=exc)
            finally:
                self.config_tasks.pop(record.id, None)
                self.config_pages.pop(record.id, None)
                if self.config_ids.get(record.mode) == record.id:
                    self.config_ids.pop(record.mode)
                    if self.active == record.mode and not self.queue.closing:
                        self.show()

        self.config_tasks[record.id] = asyncio.create_task(run())

    def close_configuration(self, record):
        if task := self.config_tasks.pop(record.id, None):
            task.cancel()
        self.config_pages.pop(record.id, None)
        if self.config_ids.get(record.mode) == record.id:
            self.config_ids.pop(record.mode)
            if self.active == record.mode and not self.queue.closing:
                self.show()

    def save_input(self, page):
        controls = [c for c in page.layout.find_all_controls() if isinstance(c, BufferControl)]
        if controls:
            focused = page.layout.current_control
            self.input_snapshots[page.mode] = (
                [c.buffer.document for c in controls],
                controls.index(focused) if focused in controls else 0,
            )

    def restore_input(self, page):
        controls = [c for c in page.layout.find_all_controls() if isinstance(c, BufferControl)]
        if controls and page.mode in self.input_snapshots:
            documents, focused = self.input_snapshots[page.mode]
            for control, document in zip(controls, documents):
                if control.buffer.text == document.text:
                    control.buffer.document = document
            if focused < len(controls) and all(
                c.buffer.text == d.text for c, d in zip(controls, documents)
            ):
                page.layout.focus(controls[focused])

    def capture_focus(self):
        if self.modal is None and (page := self.visible_page()):
            focused = self.app.layout.current_control
            if focused.is_focusable() and focused in page.layout.find_all_controls():
                page.layout.focus(focused)

    def activate(self, mode, *, navigation=False, capture=True):
        if self.queue.closing:
            return
        if capture:
            self.capture_focus()
        self.active = mode
        self.nav_focus = navigation
        self.modal, self.modal_stack = None, []
        self.show()

    def notification(self):
        if self.active == "tasks":
            return self.queue.paused
        if (page := self.visible_page()) and page.record and page.record.notices:
            return page.record.notices[-1]
        value = self.notices.get(self.active)
        if value and value.status == "reading":
            from .ui import status_text

            elapsed = value.elapsed
            return status_text(
                value.progress or {"stage": value.stage}, int(elapsed * 10), elapsed=elapsed
            )
        return value.notification() if value else ""

    def show(self):
        from .ui import Label, navigation, shortcuts

        if self.modal:
            layout, keys = self.modal
        elif self.active == "tasks":
            if self.task_view is None:
                self.task_view = self.task_list()
            layout, keys = self.task_view
        elif page := self.visible_page():
            layout, keys = page.layout, page.key_bindings
        else:
            return
        self.content_layout = layout
        children = (
            list(layout.container.children)
            if isinstance(layout.container, HSplit)
            else [layout.container]
        )
        footer = children.pop() if len(children) > 1 else Window(height=0)
        if self.active in self.pages and self.modal is None:
            footer = HSplit([footer, shortcuts(lambda: t("task.new_input"))])
        body = HSplit(children + [Window(height=Dimension(min=0))])
        notice = ConditionalContainer(
            Label(self.notification), filter=Condition(lambda: bool(self.notification()))
        )
        footer = ConditionalContainer(
            shortcuts(lambda: t("focus.navigation_hint")),
            filter=Condition(
                lambda: self.modal is None and self.app.layout.current_control is self.nav_control
            ),
            alternative_content=footer,
        )
        content = HSplit([body, notice, footer])
        show_task_tabs = self.active == "tasks" and self.modal is None

        def header():
            size = self.app.output.get_size()
            roomy = (
                size.columns >= 70
                and size.rows >= 24
                and required_height(content, size.columns, size.rows) + 10 + show_task_tabs
                <= size.rows
            )
            title = (
                "\n█▄█ ▀█▀ █▀▄ █▀█ █▀▀ █▄▀\n █   █  █ █ █ █ █   █▀▄\n ▀   ▀  ▀▀  ▀▀▀ ▀▀▀ ▀ ▀\n\n"
                if roomy
                else "YTDock\n"
            )
            focused = self.app.layout.current_control is self.nav_control and not self.modal
            tabs = navigation(self.active, focused=focused, available_width=size.columns)
            return [("class:title", title)] + tabs + ([("", "\n")] if roomy else [])

        self.nav_control.text = header
        normal = HSplit(
            [
                Window(
                    self.nav_control,
                    align=WindowAlign.CENTER,
                    height=lambda: Dimension.exact(fragment_list_to_text(header()).count("\n") + 1),
                    wrap_lines=False,
                ),
                ConditionalContainer(
                    Window(
                        FormattedTextControl(self.task_navigation),
                        height=1,
                        align=WindowAlign.CENTER,
                    ),
                    filter=Condition(lambda: show_task_tabs),
                ),
                content,
            ]
        )

        def too_small():
            size = self.app.output.get_size()
            return (
                size.columns < 52
                or size.rows < 20
                or required_height(normal, size.columns, size.rows) > size.rows
            )

        root = ConditionalContainer(
            normal,
            filter=Condition(lambda: not too_small()),
            alternative_content=Window(
                FormattedTextControl(lambda: t("screen.too_small")), wrap_lines=True
            ),
        )
        focus = (
            self.nav_control if self.nav_focus and self.modal is None else layout.current_control
        )
        self.app.layout = Layout(root)
        if focus.is_focusable() and focus in self.app.layout.find_all_controls():
            self.app.layout.focus(focus)
        page_keys = ConditionalKeyBindings(
            keys,
            Condition(
                lambda: (
                    self.modal is not None
                    or self.app.layout.current_control is not self.nav_control
                )
            ),
        )
        self.app.key_bindings = merge_key_bindings([page_keys, self.keys])
        self.app.invalidate()

    def open_modal(self, layout, keys):
        self.capture_focus()
        self.modal_stack.append(self.modal)
        self.modal = (layout, keys)
        self.show()

    def close_modal(self):
        self.modal = self.modal_stack.pop() if self.modal_stack else None
        self.show()

    def open_language(self):
        if self.modal and getattr(self.modal[0], "language_picker", False):
            return
        from .ui import Label, choice_window, shortcuts

        selected = LANGUAGES.index(get_language())
        keys = KeyBindings()

        @keys.add("up")
        def up(event):
            nonlocal selected
            selected = max(0, selected - 1)

        @keys.add("down")
        def down(event):
            nonlocal selected
            selected = min(len(LANGUAGES) - 1, selected + 1)

        @keys.add("enter")
        def confirm(event):
            set_language(LANGUAGES[selected])
            self.close_modal()

        @keys.add("escape")
        def cancel(event):
            self.close_modal()

        def rows():
            result = []
            for index, code in enumerate(LANGUAGES):
                if index == selected:
                    result.append(("[SetCursorPosition]", ""))
                result.append(
                    (
                        "class:selected" if index == selected else "",
                        ("❯ " if index == selected else "  ")
                        + language_name(code)
                        + ("\n" if index + 1 < len(LANGUAGES) else ""),
                    )
                )
            return result

        control = FormattedTextControl(rows, focusable=True, show_cursor=False)
        layout = Layout(
            HSplit(
                [
                    Label(lambda: t("language.select_title")),
                    choice_window(control),
                    shortcuts(lambda: t("language.select_hint")),
                ]
            ),
            focused_element=control,
        )
        layout.language_picker = True
        self.open_modal(layout, keys)

    def task_sections(self):
        active = self.queue.active
        working = [active.record] if active else []
        working.extend(
            record
            for record in self.records
            if record.id in self.queue.checks and record.status in ("reading", "cancelling")
        )
        working.extend(record for record in self.records if record.status == "choosing")
        working.extend(job.record for job in self.queue.waiting)
        ended = sorted(
            (record for record in self.records if record.ended_tick is not None),
            key=lambda record: record.ended_tick,
            reverse=True,
        )
        return working, ended

    def task_navigation(self):
        tabs = []
        for index, key in enumerate(("task.current", "task.ended")):
            label = t(key)
            if index == self.task_tab:
                tabs.append(("class:navigation.active", f"[{label}]"))
            else:
                tabs.append(("class:hint", f" {label} "))
            if index == 0:
                tabs.append(("", "  "))
        return tabs

    def task_keys(self):
        keys = KeyBindings()

        def select_tab(index):
            if index != self.task_tab:
                self.task_tab = index
                self.task_view = self.task_list()
                self.show()

        @keys.add("left")
        def current(event):
            select_tab(0)

        @keys.add("right")
        def ended(event):
            select_tab(1)

        return keys

    def task_actions(self, record):
        actions = []
        if self.queue.active and (self.queue.position(record) or 0) > 1:
            actions.append("promote")
        if record.status in ("queued", "reading", "processing", "confirming", "choosing"):
            actions.append("cancel")
        if not record.stop_unconfirmed:
            actions.append("delete")
        return actions

    def bind_task_actions(self, keys, selected_record):
        @keys.add(" ", filter=Condition(lambda: self.task_tab == 0))
        def actions(event):
            if record := selected_record():
                self.open_task_actions(record)

        @keys.add("delete")
        @keys.add("d")
        def delete(event):
            if (record := selected_record()) and not record.stop_unconfirmed:
                self.open_task_actions(record, initial="delete")

    def close_task_actions(self):
        if self.task_tab == 0:
            self.task_view = self.task_list()
        self.close_modal()

    def open_task_actions(self, record, *, initial=None):
        from .ui import Label, choice_window, shortcuts

        actions = self.task_actions(record)
        if not actions:
            return
        actions.append("back")
        selected = actions.index(initial) if initial in actions else 0
        keys = KeyBindings()

        @keys.add("up")
        def up(event):
            nonlocal selected
            selected = max(0, selected - 1)

        @keys.add("down")
        def down(event):
            nonlocal selected
            selected = min(len(actions) - 1, selected + 1)

        @keys.add("escape")
        def back(event):
            self.close_task_actions()

        @keys.add("enter")
        def confirm(event):
            action = actions[selected]
            if (
                action == "back"
                or record not in self.records
                or action not in self.task_actions(record)
            ):
                self.close_task_actions()
            elif action == "delete":
                self.confirm_task_delete(record)
            else:
                self.close_task_actions()
                if action == "promote":
                    self.queue.promote(record)
                else:
                    self.queue.cancel_record(record)

        def rows():
            result = []
            for index, action in enumerate(actions):
                active = index == selected
                if active:
                    result.append(("[SetCursorPosition]", ""))
                result.append(
                    (
                        "class:selected" if active else "",
                        ("❯ " if active else "  ")
                        + t("task.action_" + action)
                        + ("\n" if index < len(actions) - 1 else ""),
                    )
                )
            return result

        control = FormattedTextControl(rows, focusable=True, show_cursor=False)
        self.open_modal(
            Layout(
                HSplit(
                    [
                        Label(lambda: t("task.actions_title", title=safe_text(record.title))),
                        choice_window(control),
                        shortcuts(lambda: t("task.actions_controls")),
                    ]
                ),
                focused_element=control,
            ),
            keys,
        )

    def confirm_task_delete(self, record):
        from .ui import shortcuts

        keys = KeyBindings()

        @keys.add("n")
        @keys.add("N")
        @keys.add("escape")
        def no(event):
            self.close_modal()

        @keys.add("y")
        @keys.add("Y")
        def yes(event):
            self.close_modal()
            self.close_task_actions()
            if record in self.records:
                self.queue.delete_record(record)

        control = FormattedTextControl(
            lambda: t("task.delete_confirm", title=safe_text(record.title)),
            focusable=True,
            show_cursor=False,
        )
        self.open_modal(
            Layout(
                HSplit(
                    [
                        Window(control, wrap_lines=True, dont_extend_height=True),
                        shortcuts(lambda: t("task.delete_controls")),
                    ]
                ),
                focused_element=control,
            ),
            keys,
        )

    def task_list(self):
        from .ui import Frame, shortcuts

        keys = self.task_keys()
        tab = self.task_tab

        def selection(records):
            selected_id = self.task_selections[tab]
            record = next((record for record in records if record.id == selected_id), None)
            if record is None:
                record = records[0] if records else None
                self.task_selections[tab] = record.id if record else None
            return record

        def selected_record():
            return selection(self.task_sections()[tab])

        self.bind_task_actions(keys, selected_record)

        def move(delta):
            records = self.task_sections()[tab]
            if record := selection(records):
                index = min(len(records) - 1, max(0, records.index(record) + delta))
                self.task_selections[tab] = records[index].id

        @keys.add("up")
        def up(event):
            move(-1)

        @keys.add("down")
        def down(event):
            move(1)

        @keys.add("enter")
        def details(event):
            if record := selected_record():
                self.task_view = self.task_detail(record)
                self.show()

        def rows():
            records = self.task_sections()[tab]
            selected_record = selection(records)
            if selected_record is None:
                return t("task.current_empty" if tab == 0 else "task.ended_empty")
            columns = self.app.output.get_size().columns - 2
            progress_width = 10 if columns >= 72 else 0
            status_width = max(
                get_cwidth(t("task.status_column")),
                *(
                    get_cwidth(record.status_text(self.queue.position(record)))
                    for record in records
                ),
            )
            available = columns - status_width - progress_width - 6
            operation_width = max(
                available * 4 // 9,
                get_cwidth(t("task.operation_column")),
                *(get_cwidth(record.operation_name()) for record in records),
            )
            filename_width = max(6, available - operation_width)

            def line(title, operation, status, progress, *, header=False):
                cells = [
                    table_cell(title, filename_width, filename=not header),
                    table_cell(operation, operation_width),
                    table_cell(status, status_width),
                ]
                if progress_width:
                    cells.append(table_cell(progress, progress_width - 2, right=True))
                return "  ".join(cells)

            result = [
                (
                    "class:hint",
                    "  "
                    + line(
                        t("task.file_column"),
                        t("task.operation_column"),
                        t("task.status_column"),
                        t("task.progress_column"),
                        header=True,
                    )
                    + "\n",
                )
            ]
            for record in records:
                selected = record is selected_record
                if selected:
                    result.append(("[SetCursorPosition]", ""))
                result.append(
                    (
                        "class:selected" if selected else "",
                        ("❯ " if selected else "  ")
                        + line(
                            record.title,
                            record.operation(),
                            record.status_text(self.queue.position(record)),
                            record.percentage(),
                        )
                        + "\n",
                    )
                )
            return result

        def hints():
            record = selected_record()
            actions = []
            if record and tab == 0 and self.task_actions(record):
                actions.append(t("task.actions_hint"))
            if record and tab == 1 and not record.stop_unconfirmed:
                actions.append(t("task.delete_hint"))
            return " · ".join([t("task.list_hint"), *actions])

        control = FormattedTextControl(rows, focusable=True, show_cursor=False)
        return Layout(
            HSplit(
                [
                    Frame(Window(control, wrap_lines=False)),
                    shortcuts(hints),
                ]
            ),
            focused_element=control,
        ), keys

    def task_detail(self, record):
        from .ui import Frame, shortcuts

        control, keys = DetailControl(record), self.task_keys()
        self.bind_task_actions(keys, lambda: record)
        control.details = lambda: record.details(self.queue.position(record), self.queue.paused)

        @keys.add("enter")
        def configure(event):
            if record.status == "choosing":
                self.open_configuration(record)
            elif record.needs_input:
                self.config_ids.pop(record.mode, None)
                self.submitted.pop(record.mode, None)
                self.activate(record.mode)

        @keys.add("r")
        def retry(event):
            self.queue.retry(record)

        @keys.add("y")
        def confirm(event):
            self.queue.answer(record, True)

        @keys.add("n")
        def decline(event):
            self.queue.answer(record, False)

        @keys.add("up")
        def up(event):
            control.row = max(0, control.row - 1)

        @keys.add("down")
        def down(event):
            control.row = min(control.count - 1, control.row + 1)

        @keys.add("pageup")
        def pageup(event):
            control.row = max(0, control.row - max(1, self.app.output.get_size().rows - 4))

        @keys.add("pagedown")
        def pagedown(event):
            control.row = min(
                control.count - 1, control.row + max(1, self.app.output.get_size().rows - 4)
            )

        @keys.add("escape")
        def back(event):
            self.task_view = self.task_list()
            self.show()

        def hints():
            actions = []
            if self.task_tab == 0 and self.task_actions(record):
                actions.append(t("task.actions_hint"))
            if self.task_tab == 1 and not record.stop_unconfirmed:
                actions.append(t("task.delete_hint"))
            if record.status == "choosing":
                actions.append(t("task.configure_hint"))
            elif record.needs_input:
                actions.append(t("task.input_hint"))
            if record.status == "failed" and record.id in self.queue.jobs:
                actions.append(t("task.retry_hint"))
            if record.status == "confirming":
                actions.append(t("task.confirm_hint"))
            return " · ".join([t("task.detail_hint"), *actions])

        return Layout(
            HSplit(
                [
                    Frame(Window(control, wrap_lines=True)),
                    shortcuts(hints),
                ]
            ),
            focused_element=control,
        ), keys

    def request_exit(self):
        if self.exit_task is not None:
            return
        self.queue.stop()
        for task in self.config_tasks.values():
            task.cancel()
        self.app.layout = Layout(Window(FormattedTextControl(lambda: t("task.exiting"))))
        self.app.key_bindings = self.keys
        self.app.invalidate()

        async def exit_after_cleanup():
            try:
                await self.queue.close()
            except Exception as exc:
                self.app.terminate(exception=exc)
            else:
                self.app.terminate(result=130)

        self.exit_task = asyncio.create_task(exit_after_cleanup())

    async def run(self, startup=None):
        token = _CURRENT.set(self)
        loop = asyncio.get_running_loop()
        previous_handler = loop.get_exception_handler()

        def handle_exception(loop, context):
            self.app.terminate(
                exception=context.get("exception") or RuntimeError("UI callback failed")
            )

        loop.set_exception_handler(handle_exception)

        async def feature(mode):
            from .workflow import run_mode

            _MODE.set(mode)
            try:
                await run_mode(self, mode)
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                self.app.terminate(exception=exc)

        def start_features():
            from .ui import MODES

            self.queue.worker = asyncio.create_task(self.queue.run())

            def worker_finished(worker):
                if not worker.cancelled() and (exc := worker.exception()):
                    self.app.terminate(exception=exc)

            self.queue.worker.add_done_callback(worker_finished)
            self.tasks.extend(
                asyncio.create_task(feature(mode)) for mode in MODES if mode != "tasks"
            )

        async def initialize():
            from .check_process import CheckCancelled

            try:
                await startup.run(self)
                start_features()
            except CheckCancelled:
                self.app.terminate(result=130)
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                self.app.terminate(exception=exc)

        def start():
            if startup:
                self.tasks.append(asyncio.create_task(initialize()))
            else:
                start_features()

        try:
            return await self.app.run_async(pre_run=start, set_exception_handler=False)
        finally:
            self.queue.stop()
            tasks = self.tasks + list(self.config_tasks.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self.exit_task:
                await self.exit_task
            else:
                await asyncio.gather(self.queue.close(), return_exceptions=True)
            reports = self.deleted_cleanup_reports
            reports.extend(
                (record.reason, record.cleanup["residuals"])
                for record in self.records
                if record.cleanup and not record.cleanup["ok"]
            )
            for reason, residuals in reports:
                paths = "\n".join(safe_text(path) for path in residuals)
                print(f"{t('task.cleanup_failed')}\n{safe_text(reason)}\n{paths}", file=sys.stderr)
            reports.clear()
            self.records.clear()
            self.pages.clear()
            self.config_pages.clear()
            self.config_tasks.clear()
            self.config_ids.clear()
            self.selection_settings.clear()
            self.input_snapshots.clear()
            self.submitted.clear()
            self.notices.clear()
            self.tasks.clear()
            self.task_view = self.modal = None
            self.modal_stack.clear()
            self.app.layout = Layout(Window())
            self.app.key_bindings = self.keys
            self.content_layout = None
            self.queue.worker = self.exit_task = None
            if startup:
                startup.close()
            loop.set_exception_handler(previous_handler)
            _CURRENT.reset(token)


async def run(paths, downloads, lock):
    return await Screen(paths, downloads, lock).run()
