"""In-memory task records; terminal strings never determine lifecycle state."""

import time
from dataclasses import dataclass, field
from datetime import datetime
from uuid import uuid4

from .core import clock, number, percent, safe_text, size
from .i18n import t


@dataclass
class Record:
    mode: str
    inputs: dict
    started: datetime = field(default_factory=lambda: datetime.now().astimezone())
    started_tick: float = field(default_factory=time.monotonic)
    ended_tick: float | None = None
    status: str = "reading"
    title: str = ""
    stage: str | None = None
    failure_stage: str | None = None
    reason: str = ""
    saved: dict = field(default_factory=dict)
    cleanup: dict | None = None
    notices: list = field(default_factory=list)
    result: dict = field(default_factory=dict)
    id: str = field(default_factory=lambda: uuid4().hex)
    retry_of: str | None = None
    phase: str = "inspect"
    parameters: dict = field(default_factory=dict)
    progress: dict = field(default_factory=dict)
    confirmation: str = ""
    needs_input: bool = False
    stop_unconfirmed: bool = False

    def update(self, event):
        if event.get("stage") and event["stage"] != "stage.cancelling":
            self.stage = event["stage"]
            self.progress = event.copy()
        if event.get("notice"):
            self.notices.append(event["notice"])
        self.saved.update(event.get("saved", {}))
        if outcome := event.get("task_outcome"):
            self.saved.update(outcome.get("saved", {}))
            self.cleanup = outcome.get("cleanup")
            self.failure_stage = outcome.get("failure_stage")

    def finish(self, status, reason=""):
        self.status, self.reason = status, reason
        self.ended_tick = time.monotonic()
        if status in ("failed", "cancelled") and not self.failure_stage:
            self.failure_stage = self.stage

    @property
    def elapsed(self):
        return (self.ended_tick or time.monotonic()) - self.started_tick

    def status_text(self, position=None):
        return (
            t("task.queue_position", position=position)
            if position is not None
            else t("task." + self.status)
        )

    def percentage(self):
        total = number(self.progress.get("total"))
        if self.status != "processing" or not total or self.progress.get("approximate"):
            return "--"
        return percent(
            number(self.progress.get("done")), total, self.progress.get("finished"), padded=True
        )

    def operation_name(self):
        return t(
            {
                "hls": "task.hls_download",
                "subtitles": "task.burn_subtitles",
            }.get(self.mode, "mode." + self.mode)
        )

    def operation(self):
        label = self.operation_name()
        parameters = self.parameters
        if choice := parameters.get("choice"):
            option = f"{min(choice['height'], choice['width'])}p"
        elif profile := parameters.get("profile"):
            from .compression import PROFILES

            option = t(PROFILES[profile]["label"])
        elif preview := parameters.get("option"):
            option = t("task." + preview)
        else:
            option = parameters.get("ratio")
        return f"{label} · {option}" if option else label

    def summary(self):
        symbols = {"succeeded": "✓", "failed": "✗", "cancelled": "⊘", "not_started": "–"}
        result = (
            f"{symbols.get(self.status, '…')} {t('mode.' + self.mode)} · {t('task.' + self.status)}"
        )
        if self.status != "succeeded" and self.saved:
            result += " · " + t("task.retained")
        if self.cleanup and not self.cleanup["ok"]:
            result += " · " + t("task.cleanup_failed")
        return result

    def notification(self):
        if self.ended_tick is None:
            if self.phase == "execute":
                return t("task.enqueued", title=safe_text(self.title))
            return ""
        result = self.summary()
        if self.mode == "preview" and self.status == "succeeded" and self.result.get("path"):
            result += " · 100%\n" + safe_text(self.result["path"])
        if self.mode == "hls" and self.status == "succeeded" and self.result.get("path"):
            result += " · 100.0%\n" + safe_text(self.result["path"])
        if self.status == "cancelled" and self.cleanup and self.cleanup["ok"]:
            result += " · " + t("task.cleanup_ok")
        if self.cleanup and not self.cleanup["ok"]:
            result += "\n" + "\n".join(self.cleanup.get("residuals", []))
        return result + " · " + t("task.see_details")

    def details(self, position=None, pause_reason=""):
        lines = [
            self.summary(),
            self.title,
            t("task.started", value=self.started.strftime("%Y-%m-%d %H:%M:%S %Z")),
            t("task.elapsed", value=clock(self.elapsed)),
            t("task.inputs"),
        ]
        lines += [f"{t('task.input_' + key)}: {value}" for key, value in self.inputs.items()]
        lines.append(self.operation())
        if position is not None:
            lines.append(self.status_text(position) + " · " + t("task.next_" + self.phase))
            if pause_reason:
                lines.append(pause_reason)
        if self.retry_of:
            lines.append(t("task.retry_of", id=self.retry_of))
        if choice := self.parameters.get("choice"):
            lines.append(f"{choice['width']}×{choice['height']} · {choice['fps']:g} fps")
            if self.mode == "download":
                audio = self.parameters.get("audio_language")
                if audio:
                    lines.append(t("task.audio", value=audio))
                elif choice.get("audio_id") or choice.get("has_audio"):
                    lines.append(t("task.audio_available"))
                lines.append(
                    t(
                        "task.download_subtitles",
                        value=t("task.on" if self.parameters.get("subtitles") else "task.off"),
                    )
                )
        if dimensions := self.parameters.get("dimensions"):
            lines.append(t("aspect.output", width=dimensions[0], height=dimensions[1]))
        if target := self.parameters.get("filename"):
            lines.append(f"{t('hls.filename')}: {target}")
        if "burn_forced" in self.parameters:
            lines.append(
                t(
                    "task.forced_subtitles",
                    value=t("task.on" if self.parameters["burn_forced"] else "task.off"),
                )
            )
        if self.confirmation:
            lines.append(self.confirmation)
        if self.stage:
            lines.append(t("task.stage", value=t(self.failure_stage or self.stage)))
        if self.status == "processing":
            if self.percentage() != "--":
                lines.append(self.percentage())
            if self.progress.get("speed"):
                lines.append(t("task.speed", value=size(self.progress["speed"]) + "/s"))
            if self.progress.get("eta") is not None:
                lines.append(t("remaining") + clock(self.progress["eta"]))
        if self.reason:
            lines += [t("task.reason"), self.reason]
        if self.saved:
            lines += [t("task.saved")] + list(self.saved.values())
        if self.cleanup:
            lines += [t("task.cleanup_ok" if self.cleanup["ok"] else "task.cleanup_failed")]
            lines += self.cleanup.get("residuals", [])
        if "input_bytes" in self.result and "output_bytes" in self.result:
            from .compression import summary

            lines.append(summary(self.result))
        if self.notices:
            lines += self.notices
        return "\n".join(safe_text(line) for text in lines for line in str(text).splitlines())
