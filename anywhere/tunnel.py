"""Pluggable HTTPS tunnel/ingress adapters for cloudflared, tailscale, and direct URLs."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from .config import TunnelKind

TRYCLOUDFLARE_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com", re.IGNORECASE)
WINDOWS_CLOUDFLARED_PATHS: tuple[str, ...] = (
    r"C:\Program Files\cloudflared\cloudflared.exe",
    r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
)
WINDOWS_TAILSCALE_PATHS: tuple[str, ...] = (
    r"C:\Program Files\Tailscale\tailscale.exe",
    r"C:\Program Files (x86)\Tailscale\tailscale.exe",
)


def _find_binary(name: str, windows_candidates: tuple[str, ...] = ()) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    if os.name == "nt":
        for candidate in windows_candidates:
            if Path(candidate).is_file():
                return candidate
    return None


class TunnelError(Exception):
    """Raised when an HTTPS tunnel or ingress cannot be established."""


@dataclass
class TunnelHandle:
    kind: TunnelKind
    issuer: str
    stop_fn: Callable[[], None]
    note: str = ""

    @property
    def mcp_url(self) -> str:
        return f"{self.issuer.rstrip('/')}/mcp"

    def stop(self) -> None:
        self.stop_fn()


def _validate_https_url(raw_url: str, *, allow_insecure_local: bool = False) -> str:
    cleaned = raw_url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme == "https" and parsed.netloc and parsed.path in ("", "/"):
        return f"https://{parsed.netloc}"
    if allow_insecure_local and parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}:
        return f"http://{parsed.netloc}"
    if parsed.scheme == "https" and parsed.netloc and parsed.path:
        raise TunnelError(f"--url must be an origin without a path (e.g. https://{parsed.netloc}), got {raw_url!r}")
    raise TunnelError(
        f"Invalid --url {raw_url!r}. Gemini requires an https:// origin (or pass --allow-insecure-local for localhost testing)."
    )


def _probe_tunnel_health(issuer: str, *, deadline: float) -> bool:
    """Poll `https://<tunnel>/health` until reachable (200 OK) or deadline expires."""
    health_url = f"{issuer.rstrip('/')}/health"
    while time.monotonic() < deadline:
        try:
            req = urllib.request.Request(health_url, method="GET")
            with urllib.request.urlopen(req, timeout=4) as resp:
                if getattr(resp, "status", 200) == 200:
                    return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(1.0)
    return False


def _start_cloudflared(local_port: int, timeout_seconds: float = 25.0) -> TunnelHandle:
    binary = _find_binary("cloudflared", WINDOWS_CLOUDFLARED_PATHS)
    if not binary:
        raise TunnelError(
            "cloudflared binary not found in PATH. Install cloudflared or use --url https://... / --tunnel tailscale."
        )
    protocol = (os.environ.get("ANYWHERE_CLOUDFLARED_PROTOCOL") or "http2").strip().lower()
    cmd = [binary, "tunnel", "--no-autoupdate"]
    if protocol and protocol != "auto":
        cmd.extend(["--protocol", protocol])
    cmd.extend(["--url", f"http://127.0.0.1:{local_port}"])

    popen_kwargs: dict[str, object] = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        **popen_kwargs,  # type: ignore[arg-type]
    )

    found_url: list[str] = []
    recent_lines: list[str] = []
    ready = threading.Event()
    conn_ready = threading.Event()

    def _reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            recent_lines.append(line.rstrip())
            if len(recent_lines) > 30:
                recent_lines.pop(0)
            m = TRYCLOUDFLARE_RE.search(line)
            if m and not found_url:
                found_url.append(m.group(0).rstrip("/"))
                ready.set()
            if "Registered tunnel connection" in line:
                conn_ready.set()

    thread = threading.Thread(target=_reader, name="anywhere-cloudflared", daemon=True)
    thread.start()

    deadline = time.monotonic() + timeout_seconds
    while not ready.is_set():
        if proc.poll() is not None:
            tail = "\n".join(recent_lines[-8:])
            raise TunnelError(f"cloudflared exited early (code {proc.returncode}):\n{tail}")
        if time.monotonic() >= deadline:
            proc.terminate()
            raise TunnelError("Timed out waiting for cloudflared trycloudflare.com URL.")
        ready.wait(timeout=0.2)

    conn_deadline = time.monotonic() + 8.0
    while not conn_ready.is_set() and time.monotonic() < conn_deadline:
        if proc.poll() is not None:
            break
        conn_ready.wait(timeout=0.2)

    issuer = found_url[0]
    verified = _probe_tunnel_health(issuer, deadline=time.monotonic() + 12.0)

    def _stop() -> None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()

    proto_label = protocol or "auto"
    note = (
        f"Ephemeral Cloudflare Quick Tunnel ({proto_label}, verified reachable)"
        if verified
        else f"Ephemeral Cloudflare Quick Tunnel ({proto_label}; DNS may still be propagating ~10s)"
    )
    return TunnelHandle(
        kind="cloudflared",
        issuer=issuer,
        stop_fn=_stop,
        note=note,
    )


def _start_tailscale(local_port: int, *, auto_funnel: bool = False) -> TunnelHandle:
    binary = _find_binary("tailscale", WINDOWS_TAILSCALE_PATHS)
    if not binary:
        raise TunnelError("tailscale binary not found in PATH.")

    res = subprocess.run(
        [binary, "status", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    if res.returncode != 0:
        raise TunnelError(f"tailscale status failed: {res.stderr.strip() or res.stdout.strip()}")
    try:
        status = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise TunnelError("Could not parse `tailscale status --json` output.") from exc

    dns_name = str(((status.get("Self") or {}).get("DNSName") or "")).rstrip(".")
    if not dns_name:
        raise TunnelError("Tailscale node has no MagicDNS name (Self.DNSName is empty).")
    issuer = f"https://{dns_name}"

    funnel_cmd = [binary, "funnel", "--bg", "--https=443", f"http://127.0.0.1:{local_port}"]
    note = f"Run `{' '.join(funnel_cmd)}` if HTTPS 443 Funnel is not already routed."
    if auto_funnel:
        funnel_res = subprocess.run(
            funnel_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if funnel_res.returncode != 0:
            raise TunnelError(
                f"tailscale funnel failed: {funnel_res.stderr.strip() or funnel_res.stdout.strip()}"
            )
        note = f"Tailscale Funnel active on {issuer}"

    return TunnelHandle(
        kind="tailscale",
        issuer=issuer,
        stop_fn=lambda: None,
        note=note,
    )


def start_tunnel(
    kind: TunnelKind,
    *,
    local_port: int,
    explicit_url: str | None = None,
    allow_insecure_local: bool = False,
    auto_funnel: bool = False,
) -> TunnelHandle | None:
    """Resolve or start the external HTTPS endpoint for Gemini OAuth/MCP."""
    if kind == "cloudflared":
        return _start_cloudflared(local_port)
    if kind == "tailscale":
        return _start_tailscale(local_port, auto_funnel=auto_funnel)
    if explicit_url:
        issuer = _validate_https_url(explicit_url, allow_insecure_local=allow_insecure_local)
        return TunnelHandle(kind="none", issuer=issuer, stop_fn=lambda: None, note="Direct HTTPS ingress")
    if allow_insecure_local:
        issuer = f"http://127.0.0.1:{local_port}"
        return TunnelHandle(
            kind="none",
            issuer=issuer,
            stop_fn=lambda: None,
            note="Local HTTP mode (--allow-insecure-local)",
        )
    return None
