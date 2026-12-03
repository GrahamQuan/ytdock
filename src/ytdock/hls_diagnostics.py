"""Translate HLS failures without exposing provider text or request credentials."""

import errno
import re
import socket
import ssl

from .core import UserError
from .i18n import t


def failure(reason: str, **values) -> UserError:
    return UserError(t("hls.failure_detail", reason=t(reason, **values)))


def network_reason(error) -> str:
    if isinstance(error, TimeoutError):
        return "hls.reason_timeout"
    if isinstance(error, ssl.SSLError):
        return "hls.reason_tls"
    if isinstance(error, socket.gaierror):
        return "hls.reason_dns"
    if isinstance(error, OSError) and error.errno == errno.ENOSPC:
        return "not_enough_disk_space"
    return "hls.reason_connection"


def ffmpeg_failure(stderr: bytes, returncode: int) -> UserError:
    # Match a bounded set of known FFmpeg diagnostics. Never include the
    # matching line, a header value, a URL, or the text of an exception.
    message = stderr.lower()
    for line in message.splitlines():
        if status := re.match(
            rb"(?:\[(?:https?|httpproxy|tls|hls) @ [0-9a-fx]+\]\s+)?"
            rb"(?:https?://\S+:\s+|error opening input files?:\s+)?"
            rb"(?:http error|server returned|http response code)\s+([45]\d\d)\b",
            line,
        ):
            return failure("hls.reason_http", status=int(status[1]))
    for phrases, key in (
        ((b"no space left",), "not_enough_disk_space"),
        ((b"certificate", b"tls handshake", b"certificate verification"), "hls.reason_tls"),
        ((b"timed out", b"operation timeout"), "hls.reason_timeout"),
        ((b"resolve hostname", b"name resolution", b"name or service not known"), "hls.reason_dns"),
        (
            (b"connection refused", b"connection reset", b"network is unreachable"),
            "hls.reason_connection",
        ),
        ((b"non-monoton", b"non monoton", b"invalid dts"), "hls.reason_timestamps"),
        ((b"error muxing", b"error writing trailer", b"could not write header"), "hls.reason_mux"),
        (
            (b"failed to open segment", b"unable to open key", b"failed to load segment"),
            "hls.reason_segment",
        ),
        ((b"option not found", b"unrecognized option"), "hls.reason_ffmpeg_option"),
        ((b"error while decoding", b"invalid data found", b"invalid nal unit"), "hls.reason_media"),
    ):
        if any(phrase in message for phrase in phrases):
            return failure(key)
    return failure("hls.reason_ffmpeg_exit", code=returncode)
