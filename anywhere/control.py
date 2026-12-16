"""Local headless control-plane metadata and HTTP client for `anywhere ctl`."""

from __future__ import annotations

import http.client
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from .fsutil import atomic_replace, chmod_private
from .watcher import format_iso_utc

RUNTIME_FILENAME = "runtime.json"
ADMIN_HEADER = "X-Anywhere-Admin"
LOOPBACK_IPS: frozenset[str] = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})
PROXY_HEADERS: tuple[str, ...] = (
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "forwarded",
    "x-real-ip",
    "cf-connecting-ip",
)


class ControlError(Exception):
    """Raised when local admin discovery or control requests fail."""


def runtime_file_path(state_dir: Path) -> Path:
    """Return the path to `runtime.json` inside `state_dir`."""
    return Path(state_dir).expanduser().resolve() / RUNTIME_FILENAME


def write_runtime_info(
    state_dir: Path,
    *,
    host: str,
    port: int,
    admin_token: str,
    issuer: str | None,
    workspace: Path,
) -> Path:
    """Atomically persist local runtime connection info and admin token."""
    target = runtime_file_path(state_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    connect_host = "127.0.0.1" if host in {"0.0.0.0", "", "::"} else host
    payload = {
        "version": 1,
        "pid": os.getpid(),
        "host": host,
        "connect_host": connect_host,
        "port": int(port),
        "admin_token": admin_token,
        "issuer": issuer,
        "workspace": str(workspace),
        "started_at": format_iso_utc(time.time()),
    }
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        chmod_private(tmp)
        atomic_replace(tmp, target)
        chmod_private(target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return target


def remove_runtime_info(state_dir: Path, *, expected_pid: int | None = None) -> None:
    """Remove `runtime.json` if present (and owned by `expected_pid` when given)."""
    target = runtime_file_path(state_dir)
    if not target.exists():
        return
    if expected_pid is not None:
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = None
        if isinstance(data, dict) and data.get("pid") not in (None, expected_pid):
            return
    try:
        target.unlink()
    except OSError:
        pass


def load_runtime_info(state_dir: Path) -> dict[str, Any]:
    """Load and validate `runtime.json` from `state_dir`."""
    target = runtime_file_path(state_dir)
    if not target.exists():
        raise ControlError(
            f"No running Anywhere instance found at {target}. "
            "Start Anywhere first, or pass --state-dir / --root for its workspace."
        )
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ControlError(f"Could not read runtime metadata at {target}: {exc}") from exc

    if not isinstance(data, dict):
        raise ControlError(f"Invalid runtime metadata at {target}.")
    connect_host = data.get("connect_host")
    port = data.get("port")
    admin_token = data.get("admin_token")
    if (
        not isinstance(connect_host, str)
        or not connect_host
        or not isinstance(port, int)
        or not (1 <= port <= 65535)
        or not isinstance(admin_token, str)
        or not admin_token
    ):
        raise ControlError(f"Incomplete runtime metadata at {target}.")
    return data


def admin_request(
    state_dir: Path,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Send an authenticated localhost admin request to the running Anywhere server."""
    info = load_runtime_info(state_dir)
    connect_host = str(info["connect_host"])
    port = int(info["port"])
    pid = info.get("pid")
    headers: dict[str, str] = {ADMIN_HEADER: str(info["admin_token"])}
    raw_body: bytes | None = None
    if body is not None:
        raw_body = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(raw_body))

    conn = http.client.HTTPConnection(connect_host, port, timeout=timeout)
    try:
        conn.request(method, path, body=raw_body, headers=headers)
        resp = conn.getresponse()
        raw_resp = resp.read()
    except OSError as exc:
        raise ControlError(
            f"Could not connect to running Anywhere server at {connect_host}:{port} (pid {pid}). Is it running?"
        ) from exc
    finally:
        conn.close()

    try:
        resp_data = json.loads(raw_resp.decode("utf-8")) if raw_resp else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ControlError(f"Invalid JSON response from Anywhere admin endpoint (HTTP {resp.status}).") from exc

    if not isinstance(resp_data, dict):
        raise ControlError(f"Unexpected response from Anywhere admin endpoint (HTTP {resp.status}).")

    if resp.status >= 400:
        raise ControlError(str(resp_data.get("error") or f"HTTP {resp.status}"))
    return resp_data
