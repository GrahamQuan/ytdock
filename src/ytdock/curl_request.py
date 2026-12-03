"""Parse a single browser cURL request as data, with no shell evaluation."""

import re
from urllib.parse import urlsplit

from .core import UserError
from .i18n import t

OPTIONS = {
    "-H": "header",
    "--header": "header",
    "-b": "cookie",
    "--cookie": "cookie",
    "-A": "user-agent",
    "--user-agent": "user-agent",
    "-e": "referer",
    "--referer": "referer",
    "-X": "method",
    "--request": "method",
    "--url": "url",
}
FLAGS = {
    "--location",
    "--compressed",
    "--globoff",
    "--http1.1",
    "--http2",
    "--silent",
    "--show-error",
}
HEADERS = {
    "accept",
    "accept-language",
    "cache-control",
    "dnt",
    "origin",
    "pragma",
    "priority",
    "referer",
    "sec-ch-ua",
    "sec-ch-ua-mobile",
    "sec-ch-ua-platform",
    "sec-fetch-dest",
    "sec-fetch-mode",
    "sec-fetch-site",
    "sec-fetch-user",
    "user-agent",
}
# These belong to the HTTP client, a previous cached response, or a single
# resource. Applying them to every HLS request can change the response body.
TRANSPORT_HEADERS = {
    "accept-encoding",
    "connection",
    "content-encoding",
    "content-length",
    "expect",
    "host",
    "if-match",
    "if-modified-since",
    "if-none-match",
    "if-range",
    "if-unmodified-since",
    "keep-alive",
    "proxy-connection",
    "range",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
SHELL_PART = re.compile(
    r"""(?P<ansi>\$'(?:[^'\\]|\\[\s\S])*')"""
    r"""|(?P<single>'[^']*')|(?P<double>"(?:[^"\\]|\\[\s\S])*")"""
    r"""|(?P<escape>\\(?:\r?\n|[^\r\n]))|(?P<space>\s+)"""
    r"""|(?P<literal>[^\s'"\\$;&|<>()`]+|\$(?!'))"""
)
ANSI_ESCAPE = re.compile(
    r"\\(u[0-9a-fA-F]{1,4}|U[0-9a-fA-F]{1,8}|x[0-9a-fA-F]{1,2}|[0-7]{1,3}|.)", re.S
)
DOUBLE_ESCAPE = re.compile(r'\\(\r?\n|["\\$`])')


def ansi_escape(match: re.Match) -> str:
    code = match[1]
    if len(code) > 1 and code[0] in "uUx":
        return chr(int(code[1:], 16))
    if code[0] in "01234567":
        return chr(int(code, 8) % 256)
    controls = {
        "a": "\a",
        "b": "\b",
        "e": "\x1b",
        "E": "\x1b",
        "f": "\f",
        "n": "\n",
        "r": "\r",
        "t": "\t",
        "v": "\v",
    }
    if code in "'\"\\?":
        return code
    return controls.get(code, match[0])


def shell_words(text: str):
    parts = []
    end = 0
    for match in SHELL_PART.finditer(text):
        if match.start() != end:
            raise ValueError
        end = match.end()
        value = match[0]
        kind = match.lastgroup
        if kind == "space":
            if parts:
                yield "".join(parts)
                parts.clear()
        elif kind == "escape":
            if not value.endswith("\n"):
                parts.append(value[1:])
        elif kind == "ansi":
            parts.append(ANSI_ESCAPE.sub(ansi_escape, value[2:-1]))
        elif kind == "double":
            parts.append(DOUBLE_ESCAPE.sub(lambda m: m[1].strip("\r\n"), value[1:-1]))
        elif kind == "single":
            parts.append(value[1:-1])
        else:
            parts.append(value)
    if end != len(text):
        raise ValueError
    if parts:
        yield "".join(parts)


def inline_cookies(value: str) -> list[str]:
    cookies = []
    for field in value.split(";"):
        field = field.strip()
        if not field:
            continue
        name, equals, content = field.partition("=")
        if not equals or not HEADER_NAME.fullmatch(name):
            raise ValueError
        cookies.append(f"{name}={content}")
    return cookies


def header_argument(argument: str) -> tuple[str, str]:
    name, colon, value = argument.partition(":")
    if not colon and name.endswith(";"):
        name = name[:-1]
    elif not colon:
        raise ValueError
    name = name.lower()
    if not HEADER_NAME.fullmatch(name):
        raise ValueError
    if name in ("authorization", "proxy-authorization"):
        raise UserError(t("hls.authorization"))
    return name, value.strip()


def read_options(command: str):
    words = iter(shell_words(command))
    next(words)
    urls, cookies = [], []
    explicit_headers, option_headers = {}, {}
    for word in words:
        if word in FLAGS or re.fullmatch(r"-[LsSg]+", word):
            continue
        option, equals, argument = word.partition("=")
        if option.startswith("--"):
            kind = OPTIONS.get(option)
            if kind is not None and not equals:
                argument = next(words)
        else:
            kind = OPTIONS.get(word[:2])
            if kind is not None:
                argument = word[2:] or next(words)
        if kind is None:
            if word.startswith("-"):
                raise ValueError
            urls.append(word)
            continue
        if any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in argument):
            raise ValueError
        if kind == "header":
            name, value = header_argument(argument)
            if name not in TRANSPORT_HEADERS:
                explicit_headers[name] = value
        elif kind == "cookie":
            values = inline_cookies(argument)
            if not values:
                raise ValueError
            cookies.extend(values)
        elif kind == "url":
            urls.append(argument)
        elif kind == "method":
            if argument.upper() != "GET":
                raise ValueError
        elif kind == "referer":
            if referer := argument.removesuffix(";auto"):
                option_headers[kind] = referer
        else:
            option_headers[kind] = argument
    if "cookie" in explicit_headers:
        cookies = inline_cookies(explicit_headers.pop("cookie"))
    headers = option_headers | explicit_headers
    if any(not value.isascii() for value in (*headers.values(), *cookies)):
        raise ValueError
    return urls, headers, cookies


def parse_request(text: str) -> dict:
    try:
        value = text.strip()
        if re.match(r"curl(?:\s|$)", value):
            urls, headers, cookies = read_options(value)
            # Chromium escapes cURL glob characters even in quoted URLs.
            urls = [re.sub(r"\\(?=[\[\]{}])", "", url) for url in urls]
        else:
            urls, headers, cookies = [value], {}, []
        if len(urls) != 1 or any(c.isspace() or ord(c) < 32 for c in urls[0]):
            raise ValueError
        url = urls[0]
        parsed = urlsplit(url)
        if (
            parsed.scheme not in ("http", "https")
            or parsed.username is not None
            or not re.fullmatch(r"[a-zA-Z0-9.:-]+", parsed.hostname or "")
            or parsed.port == 0
        ):
            raise ValueError
    except (ValueError, StopIteration):
        raise UserError(t("hls.invalid_request")) from None
    return {"url": url, "headers": headers, "cookies": cookies}
