"""Read the lightweight playlist metadata used before selecting an HLS stream."""

import http.client
import ssl
import time
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

import certifi

from .core import number
from .curl_request import HEADERS
from .hls_diagnostics import failure, network_reason

MAX_PLAYLIST_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class Variant:
    video_url: str
    audio_url: str | None = None
    width: int = 0
    height: int = 0
    fps: float = 0.0

    @property
    def has_video_metadata(self) -> bool:
        return self.width > 0 and self.height > 0 and self.fps > 0


def origin(url: str) -> tuple:
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.port == 0
    ):
        raise ValueError
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


def source_for(source: dict, url: str) -> dict:
    if origin(url) == origin(source["url"]):
        return source | {"url": url}
    return source | {
        "url": url,
        "cookies": [],
        "headers": {name: value for name, value in source["headers"].items() if name in HEADERS},
    }


def read_playlist(source: dict) -> tuple[str, list[str]]:
    url = source["url"]
    cookie = "; ".join(source["cookies"])

    class Redirects(HTTPRedirectHandler):
        def redirect_request(self, request, fp, code, msg, headers, newurl):
            same_origin = origin(newurl) == origin(url)
            redirected = super().redirect_request(request, fp, code, msg, headers, newurl)
            if redirected is not None:
                if same_origin and cookie:
                    redirected.add_unredirected_header("Cookie", cookie)
                if not same_origin:
                    for name in source["headers"].keys() - HEADERS:
                        redirected.remove_header(name.capitalize())
            return redirected

    try:
        request = Request(url, headers=source["headers"])
        if cookie:
            request.add_unredirected_header("Cookie", cookie)
        opener = build_opener(
            Redirects(), HTTPSHandler(context=ssl.create_default_context(cafile=certifi.where()))
        )
        deadline = time.monotonic() + 60
        with opener.open(request, timeout=20) as response:
            effective_url = response.geturl()
            body = bytearray()
            while time.monotonic() < deadline:
                chunk = response.read1(65536)
                if not chunk:
                    break
                body.extend(chunk)
                if len(body) > MAX_PLAYLIST_BYTES:
                    raise failure("hls.reason_playlist_size")
            else:
                raise TimeoutError
        lines = [line.strip() for line in body.decode("utf-8-sig").splitlines() if line.strip()]
        if not lines or lines[0] != "#EXTM3U":
            raise failure("hls.reason_invalid_playlist")
        return effective_url, lines
    except HTTPError as exc:
        raise failure("hls.reason_http", status=exc.code) from None
    except URLError as exc:
        raise failure(network_reason(exc.reason)) from None
    except (OSError, http.client.HTTPException) as exc:
        raise failure(network_reason(exc)) from None
    except ValueError:
        raise failure("hls.reason_invalid_playlist") from None


def variants_from_playlist(url: str, lines: list[str], *, media_url=None) -> list[Variant]:
    from yt_dlp.utils import parse_codecs, parse_m3u8_attributes

    def resolve(uri):
        resolved = urljoin(url, uri)
        origin(resolved)
        return resolved

    audio_groups = {}
    for line in lines:
        if line.startswith("#EXT-X-MEDIA:"):
            attrs = parse_m3u8_attributes(line)
            group = attrs.get("GROUP-ID")
            if attrs.get("TYPE") == "AUDIO" and group:
                previous = audio_groups.get(group)
                preferred = attrs.get("DEFAULT") == "YES"
                if previous is None or (preferred and not previous[0]):
                    audio_groups[group] = preferred, attrs.get("URI")

    variants = []
    is_master = False
    for declaration, uri in zip(lines, lines[1:]):
        if not declaration.startswith("#EXT-X-STREAM-INF:"):
            continue
        is_master = True
        if uri.startswith("#"):
            continue
        attrs = parse_m3u8_attributes(declaration)
        codecs = parse_codecs(attrs.get("CODECS"))
        if (
            codecs.get("vcodec") == "none"
            and not attrs.get("RESOLUTION")
            and not attrs.get("VIDEO")
        ):
            continue
        width, _, height = attrs.get("RESOLUTION", "").lower().partition("x")
        _, audio = audio_groups.get(attrs.get("AUDIO"), (False, None))
        variants.append(
            Variant(
                resolve(uri),
                resolve(audio) if audio else None,
                int(number(width)),
                int(number(height)),
                number(attrs.get("FRAME-RATE")),
            )
        )
    return variants if is_master else [Variant(media_url or url)]
