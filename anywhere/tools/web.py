"""SSRF-hardened public HTTP/HTTPS fetch tool for documentation and reference lookups."""

from __future__ import annotations

import ipaddress
import re
import socket
import urllib.error
import urllib.request
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

from .shell import truncate_head_tail

MAX_FETCH_BYTES = 512 * 1024
MAX_REDIRECTS = 5
USER_AGENT = "Anywhere-MCP/0.1"
_BLOCK_TAGS = frozenset(
    {"p", "div", "section", "article", "header", "footer", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote"}
)
_SKIP_TAGS = frozenset({"script", "style", "noscript", "svg"})


def _is_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return _is_disallowed_ip(ip_obj.ipv4_mapped)
    return False


def _validate_public_url(raw_url: str) -> str:
    """Validate that `raw_url` uses http/https and resolves only to public IP addresses."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ValueError("url must be a non-empty string.")
    cleaned = raw_url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported URL scheme {parsed.scheme!r}. Only http and https are allowed.")
    if not parsed.hostname:
        raise ValueError("URL must include a hostname.")
    if parsed.username or parsed.password:
        raise ValueError("URLs with embedded credentials are not allowed.")

    host = parsed.hostname.strip().rstrip(".")
    if not host:
        raise ValueError("URL must include a valid hostname.")
    if host.lower() in {"localhost", "metadata.google.internal"} or host.lower().endswith(".localhost"):
        raise ValueError(f"Refusing to fetch private/local host: {host!r}")

    port = parsed.port or (443 if parsed.scheme == "https" else 80)

    # Check literal IPs before DNS lookup.
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        if _is_disallowed_ip(literal_ip):
            raise ValueError(f"Refusing to fetch non-public IP address: {host}")
        return cleaned

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Could not resolve hostname {host!r}: {exc}") from exc

    if not infos:
        raise ValueError(f"Hostname {host!r} resolved to no addresses.")

    for info in infos:
        addr_str = str(info[4][0]).split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(addr_str)
        except ValueError:
            continue
        if _is_disallowed_ip(ip_obj):
            raise ValueError(f"Refusing to fetch {host!r}: resolved to non-public IP {addr_str}.")

    return cleaned


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self) -> None:
        self._redirects = 0

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        self._redirects += 1
        if self._redirects > MAX_REDIRECTS:
            raise urllib.error.HTTPError(newurl, code, "Too many redirects", headers, fp)
        _validate_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _HtmlTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth == 0 and t in _BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth == 0 and t in _BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._chunks.append(data)

    def text(self) -> str:
        joined = "".join(self._chunks)
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in joined.splitlines()]
        compact = "\n".join(ln for ln in lines if ln)
        return compact.strip()


def _extract_html_text(raw_html: str) -> str:
    parser = _HtmlTextExtractor()
    parser.feed(raw_html)
    parser.close()
    return parser.text()


def web_fetch(
    *,
    url: str,
    timeout_seconds: float = 15.0,
    max_chars: int = 24000,
    raw: bool = False,
) -> dict[str, Any]:
    """Fetch a public HTTP/HTTPS URL and return readable text or raw content."""
    validated_url = _validate_public_url(url)
    timeout = max(1.0, min(30.0, float(timeout_seconds)))
    char_cap = max(512, min(100000, int(max_chars)))

    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(
        validated_url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/markdown, text/plain, text/html, application/json;q=0.9, */*;q=0.5",
        },
        method="GET",
    )

    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            final_url = str(resp.geturl() or validated_url)
            ctype = str(resp.headers.get("Content-Type") or "application/octet-stream")
            charset = resp.headers.get_content_charset() or "utf-8"
            raw_bytes = resp.read(MAX_FETCH_BYTES + 1)
    except urllib.error.HTTPError as exc:
        body_err = exc.read(4096).decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"HTTP {exc.code} fetching {validated_url}: {body_err or exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Failed to fetch {validated_url}: {exc.reason}") from exc

    bytes_truncated = len(raw_bytes) > MAX_FETCH_BYTES
    if bytes_truncated:
        raw_bytes = raw_bytes[:MAX_FETCH_BYTES]

    if b"\x00" in raw_bytes[:4096]:
        return {
            "text": f"[web_fetch: {final_url} | status: {status} | content_type: {ctype}]\n<binary response: {len(raw_bytes)} bytes>",
            "status": status,
            "url": final_url,
        }

    decoded = raw_bytes.decode(charset, errors="replace")
    ctype_lower = ctype.split(";", 1)[0].strip().lower()
    if not raw and ctype_lower in {"text/html", "application/xhtml+xml"}:
        body = _extract_html_text(decoded)
    else:
        body = decoded

    body = truncate_head_tail(body, max_chars=char_cap)
    if bytes_truncated:
        body += f"\n[... response truncated at {MAX_FETCH_BYTES} bytes ...]"

    return {
        "text": f"[web_fetch: {final_url} | status: {status} | content_type: {ctype}]\n{body or '<empty response>'}",
        "status": status,
        "url": final_url,
    }
