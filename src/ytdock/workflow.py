"""Input pages and per-task configuration for the six features."""

from pathlib import Path

from .core import UserError, youtube_url
from .hls import output_stem, parse_request
from .i18n import t
from .path_utils import local_path


def inspection(mode, text):
    if mode == "download":
        return {"operation": "inspect", "url": youtube_url(text)}
    if mode == "hls":
        return {"operation": "inspect_hls", "hls": parse_request(text)}
    if mode == "subtitles":
        return {
            "operation": "inspect_subtitles",
            "path": str(local_path(text["video"])),
            "captions_path": str(local_path(text["captions"])),
        }
    if mode == "preview":
        return {"operation": "inspect_preview", "path": str(local_path(text))}
    request = {"operation": "inspect_local", "path": str(local_path(text))}
    return request | {"mode": mode} if mode == "aspect" else request


async def run_mode(screen, mode):
    from . import ui

    draft = {"video": "", "captions": ""} if mode == "subtitles" else ""
    while True:
        action, draft = await ui.read_input(mode, draft)
        if action == "back":
            screen.activate("download")
            continue
        if screen.queue.closing:
            return
        inputs = (
            {"url": t("hls.request_hidden")}
            if mode == "hls"
            else draft.copy()
            if mode == "subtitles"
            else {"url" if mode == "download" else "video": draft}
        )
        record = screen.begin(mode, inputs)
        record.title = (
            t("task.hls_video")
            if mode == "hls"
            else Path(inputs["video"]).name
            if mode != "download"
            else ""
        )
        try:
            request = inspection(mode, draft)
        except (UserError, OSError) as exc:
            screen.submitted.pop(mode, None)
            record.needs_input = True
            record.finish(
                "failed",
                str(exc)
                if isinstance(exc, UserError)
                else t("local_file_operation_failed_check_disk_space_and_downloads_permissions"),
            )
            screen.finished(record)
            continue
        if mode == "download":
            record.inputs["url"] = request["url"]
            record.title = request["url"].rsplit("=", 1)[-1]
        elif mode not in ("hls",):
            record.title = Path(request["path"]).name
        screen.submitted[mode] = record.id
        screen.queue.inspect(record, request)


async def configure(screen, record):
    from . import ui

    job = screen.queue.jobs[record.id]
    mode, info = record.mode, job.info
    request, parameters = None, {}
    downloads = screen.downloads
    if mode in ("download", "hls"):
        settings = screen.selection_settings.setdefault(record.id, {})
        choice = await ui.select(info, downloads, settings, mode=mode)
        if choice:
            subtitles = settings.get("subtitles", False)
            parameters = {"choice": choice.to_dict()}
            if mode == "download":
                parameters["subtitles"] = subtitles
                parameters["audio_language"] = info.get("audio_language")
                request = {
                    "operation": "download",
                    "url": job.inspection["url"],
                    "choice": parameters["choice"],
                    "subtitles": subtitles,
                    "caption": info.get("caption"),
                }
            else:
                parameters["filename"] = output_stem(settings["filename"]) + ".mp4"
                request = {
                    "operation": "download_hls",
                    "hls": job.inspection["hls"],
                    "choice": parameters["choice"],
                    "variant": info["variants"][choice.video_id],
                    "filename": settings["filename"],
                }
    elif mode == "preview":
        option = await ui.select_local_export(info, downloads, preview=True)
        if option and option != "local_subtitles.cancel":
            burn = option in ("preview.burn", "preview.quality_burn", "preview.broad_burn")
            broad = option in ("preview.broad", "preview.broad_burn")
            match_size = option not in ("preview.quality", "preview.quality_burn")
            parameters = {
                "option": "preview.broad"
                if broad
                else "preview.export"
                if match_size
                else "preview.quality",
                "burn_forced": burn,
            }
            request = {
                "operation": "mac_preview",
                "source": info,
                "match_size": match_size,
                "broad_compatibility": broad,
                "burn_forced": burn,
            }
    elif mode == "aspect":
        ratio = await ui.select_aspect(info, downloads)
        if ratio:
            from .aspect import dimensions

            parameters = {"ratio": ratio, "dimensions": dimensions(info["video"], ratio)}
            request = {"operation": "repair_aspect", "source": info, "ratio": ratio}
    elif mode == "compress":
        profile = await ui.select_compression(info, downloads)
        if profile:
            parameters = {"profile": profile}
            request = {"operation": "compress", "source": info, "profile": profile}
    elif await ui.select_local_subtitles(info, downloads):
        request = {"operation": "local_subtitles", "source": info}
    if not screen.queue.closing:
        screen.queue.selected(record, request, parameters)
