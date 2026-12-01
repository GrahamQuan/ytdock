"""Track feature checks and serialize confirmed exports."""

import asyncio
import os
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

from . import controller
from .controller import Cancelled
from .core import FormatExpired, UserError
from .history import Record
from .i18n import t


@dataclass(eq=False)
class Job:
    record: Record
    inspection: dict
    export: dict | None = None
    info: dict | None = None
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    decision: asyncio.Future | None = None
    delete_after_stop: bool = False


class TaskQueue:
    def __init__(self, screen):
        self.screen = screen
        self.jobs = {}
        self.checks = {}
        self.waiting = []
        self.active = None
        self.paused = ""
        self.closing = False
        self.wake = asyncio.Queue(maxsize=1)
        self.worker = None

    def notify(self):
        self.screen.app.invalidate()

    def signal(self):
        if self.wake.empty():
            self.wake.put_nowait(None)
        self.notify()

    def inspect(self, record, inspection):
        job = Job(record, inspection)
        self.jobs[record.id] = job
        self.start_inspection(job)

    def start_inspection(self, job):
        record = job.record
        record.phase = "inspect"
        record.status = "reading"
        self.screen.notices[record.mode] = record

        async def check():
            try:
                await self.process(job)
            except Exception as exc:
                self.screen.app.terminate(exception=exc)
            finally:
                self.checks.pop(record.id, None)
                self.remove_if_requested(job)
                self.notify()

        self.checks[record.id] = asyncio.create_task(check())
        self.notify()

    def enqueue(self, job):
        if self.closing:
            return
        job.record.status = "queued"
        job.record.phase = "execute"
        job.record.stage = None
        self.waiting.append(job)
        self.screen.notices[job.record.mode] = job.record
        self.signal()

    def promote(self, record):
        job = self.jobs.get(record.id)
        if self.active is not None and job in self.waiting[1:]:
            self.waiting.remove(job)
            self.waiting.insert(0, job)
            self.notify()

    def position(self, record):
        return next((i for i, job in enumerate(self.waiting, 1) if job.record is record), None)

    def cancel_record(self, record):
        job = self.jobs.get(record.id)
        if job is None:
            return
        if job in self.waiting:
            self.waiting.remove(job)
            self.finish(job, "cancelled")
        elif job is self.active or record.id in self.checks:
            job.cancel.set()
            record.status = "cancelling"
            self.answer(record, False)
        elif record.status == "choosing":
            self.screen.close_configuration(record)
            self.finish(job, "not_started")
        self.notify()

    def delete_record(self, record):
        if record.stop_unconfirmed:
            return
        job = self.jobs.get(record.id)
        if job is not None:
            if job is self.active or record.id in self.checks:
                job.delete_after_stop = True
                self.cancel_record(record)
                return
            if job in self.waiting:
                self.waiting.remove(job)
            if record.status == "choosing":
                self.screen.close_configuration(record)
            self.jobs.pop(record.id)
        self.screen.remove_record(record)
        self.notify()

    def remove_if_requested(self, job):
        cleanup = job.record.cleanup
        if job.delete_after_stop and (not cleanup or cleanup["ok"]):
            self.delete_record(job.record)

    def answer(self, record, accepted):
        job = self.active
        if job and job.record is record and job.decision and not job.decision.done():
            if not job.cancel.is_set():
                record.status = "processing" if accepted else "cancelling"
            job.decision.set_result(accepted)
            self.notify()

    def retry(self, record):
        original = self.jobs.get(record.id)
        if self.closing or original is None or record.status != "failed":
            return
        retry = self.screen.begin(record.mode, record.inputs.copy())
        retry.retry_of = record.id
        retry.title = record.title
        phase = record.phase
        job = Job(retry, deepcopy(original.inspection), deepcopy(original.export))
        self.jobs[retry.id] = job
        if phase == "execute":
            retry.parameters = deepcopy(record.parameters)
            self.enqueue(job)
        else:
            self.start_inspection(job)
        return retry

    def selected(self, record, request, parameters):
        job = self.jobs[record.id]
        if request is None:
            self.finish(job, "not_started")
            return
        record.parameters = parameters
        if record.mode == "hls":
            record.title = parameters["filename"]
        job.export = deepcopy(request)
        job.info = None
        self.enqueue(job)
        self.screen.clear_submitted_input(record)

    def finish(self, job, status, reason=""):
        record = job.record
        record.finish(status, reason)
        if status != "failed":
            self.jobs.pop(record.id, None)
        job.info = None
        self.screen.finished(record)
        self.notify()

    def update(self, job, event):
        record = job.record
        record.update(event)
        if outcome := event.get("task_outcome"):
            if outcome.get("stop_unconfirmed"):
                record.stop_unconfirmed = True
                self.paused = t("task.paused")
        if question := event.get("preview_confirmation"):
            job.decision = asyncio.get_running_loop().create_future()
            record.confirmation = question
            if self.closing or job.cancel.is_set():
                job.decision.set_result(False)
            else:
                record.status = "confirming"
            self.notify()
            return job.decision
        self.notify()

    async def process(self, job):
        record = job.record
        inspecting = record.phase == "inspect"
        request = job.inspection if inspecting else job.export
        record.status = "reading" if inspecting else "processing"
        record.stage = {
            "inspect_hls": "stage.hls_read_playlist",
            "download_hls": "stage.hls_verify_selection",
        }.get(
            request["operation"],
            "stage.fetching_information"
            if record.mode == "download"
            else "stage.reading_information",
        )
        record.progress.clear()
        record.cleanup = record.failure_stage = None
        self.notify()
        try:
            if not inspecting and "source" in request:
                from .compression import unchanged

                source = request["source"]
                for item in (source, source.get("captions")):
                    if item and "identity" in item:
                        try:
                            unchanged(item)
                            if not os.access(item["path"], os.R_OK):
                                raise OSError
                        except (UserError, OSError):
                            record.needs_input = True
                            raise UserError(
                                t("the_source_has_changed_or_is_unreadable_enter_it_again")
                            ) from None
            result = await controller.execute(
                self.screen.paths | deepcopy(request),
                self.screen.downloads,
                self.screen.lock,
                job.cancel,
                lambda event: self.update(job, event),
            )
        except FormatExpired as exc:
            if inspecting or self.paused or job.cancel.is_set():
                self.finish(job, "failed", str(exc))
            else:
                record.notices.append(str(exc))
                record.parameters.clear()
                job.export = None
                if record.mode == "hls":
                    record.title = t("task.hls_video")
                if not self.closing:
                    self.start_inspection(job)
        except Cancelled as exc:
            self.finish(job, "cancelled", str(exc))
        except UserError as exc:
            reason = str(exc)
            if record.mode == "hls" and (
                inspecting or record.stage == "stage.hls_verify_selection"
            ):
                reason += "\n" + t("task.hls_refresh")
                record.needs_input = True
            self.finish(job, "failed", reason)
        except OSError:
            self.finish(
                job,
                "failed",
                t("local_file_operation_failed_check_disk_space_and_downloads_permissions"),
            )
        else:
            if inspecting:
                if self.closing or job.cancel.is_set():
                    self.finish(job, "cancelled")
                else:
                    job.info = result
                    if record.mode != "hls":
                        title = result["title"]
                        record.title = Path(title).name if record.mode != "download" else title
                    record.status = "choosing"
                    self.screen.ready(record)
            else:
                record.result = result
                record.saved.update(result.get("saved", {}))
                if result.get("path"):
                    if not record.saved:
                        record.saved["output"] = result["path"]
                    if record.mode == "hls":
                        record.title = Path(result["path"]).name
                self.finish(job, "succeeded")
        finally:
            job.decision = None

    async def run(self):
        while not self.closing:
            await self.wake.get()
            while self.waiting and not self.paused and not self.closing:
                job = self.active = self.waiting.pop(0)
                try:
                    await self.process(job)
                finally:
                    self.active = None
                    self.notify()
                self.remove_if_requested(job)
                del job

    def stop(self):
        self.closing = True
        self.waiting.clear()
        if self.active:
            self.cancel_record(self.active.record)
        for task_id in self.checks:
            if job := self.jobs.get(task_id):
                self.cancel_record(job.record)
        self.signal()

    async def close(self):
        self.stop()
        try:
            await asyncio.gather(*self.checks.values())
            if self.worker:
                await self.worker
        finally:
            self.jobs.clear()
