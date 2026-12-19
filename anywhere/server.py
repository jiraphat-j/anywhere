"""Unified HTTP server exposing Gemini OAuth 2.0 discovery/pairing and MCP JSON-RPC."""

from __future__ import annotations

import base64
from collections import deque
import hmac
import html
import json
import platform
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlencode, urlparse

from . import __version__
from .config import VALID_MODES, Config
from .control import ADMIN_HEADER, LOOPBACK_IPS, PROXY_HEADERS
from .mcp import McpRuntime
from .oauth import (
    AI_CALLBACK_HOSTS,
    SUPPORTED_AUTH_METHODS,
    OAuthError,
    OAuthStore,
)

MAX_OAUTH_BODY_BYTES = 16384
MAX_MCP_BODY_BYTES = 4 * 1024 * 1024
AUTH_FIELDS = (
    "response_type",
    "client_id",
    "redirect_uri",
    "code_challenge",
    "code_challenge_method",
    "state",
    "resource",
)
PR_METADATA_PATHS = (
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
)
AUTH_METADATA_PATHS = (
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-authorization-server/mcp",
    "/.well-known/openid-configuration",
)
def _csp_header(extra_hosts: tuple[str, ...] = ()) -> str:
    hosts = sorted(AI_CALLBACK_HOSTS | frozenset(h.strip().lower() for h in extra_hosts if h.strip()))
    return (
        "default-src 'none'; "
        "style-src 'unsafe-inline'; "
        "form-action 'self' "
        + " ".join(f"https://{h}" for h in hosts)
        + "; base-uri 'none'; frame-ancestors 'none'"
    )


def _parse_single_values(raw: str) -> dict[str, str]:
    parsed = parse_qs(raw, keep_blank_values=True, strict_parsing=False)
    out: dict[str, str] = {}
    for k, values in parsed.items():
        if len(values) != 1:
            raise OAuthError("duplicate query or form key")
        out[k] = values[0]
    return out


class RateLimiter:
    """Bounded per-(bucket, client_ip) sliding-window rate limiter using stdlib only."""

    def __init__(self, *, max_keys: int = 4096) -> None:
        self._max_keys = max(64, int(max_keys))
        self._lock = threading.Lock()
        self._events: dict[tuple[str, str], deque[float]] = {}

    def allow(self, bucket: str, key: str, *, limit: int, window_seconds: float = 60.0) -> bool:
        now = time.monotonic()
        cutoff = now - window_seconds
        full_key = (bucket, key or "unknown")
        with self._lock:
            q = self._events.get(full_key)
            if q is None:
                if len(self._events) >= self._max_keys:
                    # Prune keys whose window has fully expired first, else drop oldest key.
                    expired = [k for k, dq in self._events.items() if not dq or dq[-1] <= cutoff]
                    for ek in expired[:256]:
                        self._events.pop(ek, None)
                    while len(self._events) >= self._max_keys:
                        self._events.pop(next(iter(self._events)), None)
                q = deque()
                self._events[full_key] = q
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            return True


class AnywhereHttpServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, server_address: tuple[str, int], controller: "AnywhereServer") -> None:
        self.controller = controller
        super().__init__(server_address, _RequestHandler)


class _RequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    timeout = 15.0

    def version_string(self) -> str:
        # Omit Python / BaseHTTPServer version banner from Server response headers.
        return "http"

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress noisy stdlib stderr HTTP logs; CLI/activity stream handles output cleanly.
        return

    def _client_ip(self) -> str:
        peer = self.client_address[0] if self.client_address else ""
        if peer in LOOPBACK_IPS:
            for hdr in ("CF-Connecting-IP", "X-Real-IP"):
                val = (self.headers.get(hdr) or "").strip()
                if val:
                    return val[:128]
            xff = (self.headers.get("X-Forwarded-For") or "").strip()
            if xff:
                first = xff.split(",", 1)[0].strip()
                if first:
                    return first[:128]
        return peer

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("Referrer-Policy", "no-referrer")
        ctrl = getattr(self.server, "controller", None)
        if ctrl is not None and ctrl.oauth is not None and ctrl.oauth.issuer.startswith("https://"):
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if headers:
            for k, v in headers.items():
                self.send_header(k, v)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _notify_http(
        self,
        ctrl: "AnywhereServer",
        method: str,
        path: str,
        status: int,
        detail: str = "",
    ) -> None:
        if ctrl.on_http is None:
            return
        is_known = (
            path.startswith("/.well-known/")
            or path in {"/register", "/authorize", "/token", "/mcp"}
        )
        if path.startswith("/_admin/") or path == "/health":
            return
        if not is_known and status not in {403, 429} and status < 500:
            return
        try:
            ctrl.on_http(method, path, status, detail)
        except Exception:
            pass

    def _send_json(
        self, status: int, data: Any, headers: dict[str, str] | None = None
    ) -> None:
        raw = json.dumps(data).encode("utf-8")
        self._send_bytes(status, raw, "application/json; charset=utf-8", headers=headers)

    def _send_html(
        self, status: int, markup: str, headers: dict[str, str] | None = None
    ) -> None:
        ctrl = getattr(self.server, "controller", None)
        extra_hosts = ctrl.config.extra_redirect_hosts if ctrl is not None else ()
        merged = {
            "Content-Security-Policy": _csp_header(extra_hosts),
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "same-origin",
        }
        if headers:
            merged.update(headers)
        self._send_bytes(status, markup.encode("utf-8"), "text/html; charset=utf-8", headers=merged)

    def _read_body(self, max_bytes: int) -> bytes:
        cl_header = self.headers.get("Content-Length")
        if cl_header is not None:
            try:
                content_len = int(cl_header)
            except ValueError as exc:
                raise OAuthError("invalid content-length") from exc
            if content_len < 0:
                raise OAuthError("invalid content-length")
            if content_len > max_bytes:
                raise OverflowError("payload too large")
            data = self.rfile.read(content_len)
            if len(data) != content_len:
                raise OAuthError("truncated body")
            return data

        # Fallback if Transfer-Encoding: chunked or omitted length
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks: list[bytes] = []
            total = 0
            while True:
                size_line = self.rfile.readline(64)
                if not size_line:
                    raise OAuthError("truncated chunked body")
                size_str = size_line.split(b";", 1)[0].strip()
                try:
                    chunk_len = int(size_str, 16)
                except ValueError as exc:
                    raise OAuthError("invalid chunk header") from exc
                if chunk_len == 0:
                    while True:
                        trailer = self.rfile.readline(256)
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    break
                total += chunk_len
                if total > max_bytes:
                    raise OverflowError("payload too large")
                chunk = self.rfile.read(chunk_len)
                if len(chunk) != chunk_len:
                    raise OAuthError("truncated chunk")
                self.rfile.read(2)  # trailing CRLF
                chunks.append(chunk)
            return b"".join(chunks)

        return b""

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_HEAD(self) -> None:
        self._dispatch("HEAD")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Allow", "GET, POST, HEAD, OPTIONS")
        self.end_headers()

    def _dispatch(self, method: str) -> None:
        ctrl: AnywhereServer = self.server.controller  # type: ignore[attr-defined]
        raw_url = self.path or "/"
        if not raw_url.startswith("/") or raw_url.startswith("//") or len(raw_url) > 4096:
            self._send_json(404, {"error": "not_found"})
            return

        parsed = urlparse(raw_url)
        path = parsed.path

        if method in {"GET", "HEAD"} and path == "/health":
            self._send_json(200, {"ok": True})
            return

        if path == "/mcp":
            self._handle_mcp(method, ctrl)
            return

        if path.startswith("/_admin/"):
            self._handle_admin(method, path, parsed.query, ctrl)
            return

        oauth = ctrl.oauth
        if oauth is None:
            ctrl.record_blocked_probe()
            client_ip = self._client_ip()
            if not ctrl.rate_limiter.allow("not_found", client_ip, limit=30, window_seconds=60.0):
                self._notify_http(ctrl, method, path, 429, "scanner_throttled")
                self._send_json(429, {"error": "rate_limited"}, headers={"Retry-After": "60"})
                return
            self._send_json(404, {"error": "oauth_disabled"})
            return

        try:
            self._handle_oauth(method, path, parsed.query, oauth, ctrl)
        except OverflowError:
            self._notify_http(ctrl, method, path, 413, "payload_too_large")
            self._send_json(413, {"error": "payload_too_large"})
        except OAuthError as exc:
            self._notify_http(ctrl, method, path, 400, str(exc))
            self._send_json(400, {"error": "invalid_request"})
        except Exception:
            self._notify_http(ctrl, method, path, 500, "server_error")
            self._send_json(500, {"error": "server_error"})

    def _authenticate_mcp(self, ctrl: AnywhereServer) -> str | None:
        auth_header = self.headers.get("Authorization") or ""
        m = re.match(r"^Bearer\s+([A-Za-z0-9._~+/-]{8,512})$", auth_header.strip(), re.IGNORECASE)
        if not m:
            return None
        token = m.group(1)
        if ctrl.config.bearer_token and hmac.compare_digest(token, ctrl.config.bearer_token):
            return "bearer-client"
        if ctrl.oauth is not None:
            info = ctrl.oauth.verify_access_token(token)
            if info is not None:
                return info["label"]
        return None

    def _handle_mcp(self, method: str, ctrl: AnywhereServer) -> None:
        client_ip = self._client_ip()
        actor = self._authenticate_mcp(ctrl)
        if actor is None:
            if not ctrl.rate_limiter.allow("mcp_unauth", client_ip, limit=20, window_seconds=60.0):
                ctrl.record_blocked_probe()
                self._notify_http(ctrl, method, "/mcp", 429, "rate_limited")
                self._send_json(429, {"error": "rate_limited"}, headers={"Retry-After": "60"})
                return
            www_auth = (
                f'Bearer resource_metadata="{ctrl.oauth.metadata_url}"'
                if ctrl.oauth is not None
                else "Bearer"
            )
            self._notify_http(ctrl, method, "/mcp", 401, "unauthorized")
            self._send_json(401, {"error": "invalid_token"}, headers={"WWW-Authenticate": www_auth})
            return

        if not ctrl.rate_limiter.allow("mcp", client_ip, limit=300, window_seconds=60.0):
            self._notify_http(ctrl, method, "/mcp", 429, "rate_limited")
            self._send_json(429, {"error": "rate_limited"}, headers={"Retry-After": "60"})
            return

        if method != "POST":
            self._notify_http(ctrl, method, "/mcp", 405, "method_not_allowed")
            self._send_json(405, {"error": "method_not_allowed"}, headers={"Allow": "POST"})
            return

        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._notify_http(ctrl, method, "/mcp", 415, "unsupported_media_type")
            self._send_json(415, {"error": "unsupported_media_type"})
            return

        try:
            raw = self._read_body(MAX_MCP_BODY_BYTES)
            payload = json.loads(raw.decode("utf-8"))
        except OverflowError:
            self._notify_http(ctrl, method, "/mcp", 413, "payload_too_large")
            self._send_json(413, {"error": "payload_too_large"})
            return
        except (OAuthError, UnicodeDecodeError, json.JSONDecodeError):
            self._notify_http(ctrl, method, "/mcp", 400, "invalid_body")
            self._send_json(400, {"error": "invalid_body"})
            return

        status, response = ctrl.runtime.handle_jsonrpc(payload, auth_actor=actor)
        if response is None:
            self._send_bytes(status, b"", "application/json; charset=utf-8")
            return
        self._send_json(status, response)

    def _is_local_admin(self, ctrl: AnywhereServer) -> bool:
        client_ip = self.client_address[0] if self.client_address else ""
        if client_ip not in LOOPBACK_IPS:
            return False
        if any(self.headers.get(h) is not None for h in PROXY_HEADERS):
            return False
        provided = (self.headers.get(ADMIN_HEADER) or "").strip()
        return bool(provided) and hmac.compare_digest(provided, ctrl.admin_token)

    def _read_json_dict(self, max_bytes: int = MAX_OAUTH_BODY_BYTES) -> dict[str, Any]:
        raw = self._read_body(max_bytes)
        if not raw:
            return {}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object.")
        return data

    def _handle_admin(self, method: str, path: str, query: str, ctrl: AnywhereServer) -> None:
        if not self._is_local_admin(ctrl):
            self._send_json(404, {"error": "not_found"})
            return

        oauth = ctrl.oauth

        if method == "GET" and path == "/_admin/status":
            ws = ctrl.runtime._workspace
            self._send_json(
                200,
                {
                    "ok": True,
                    "version": __version__,
                    "mode": ctrl.config.mode,
                    "workspace": str(ws.primary_root),
                    "roots": [{"name": r.name, "path": str(r.path)} for r in ws.roots],
                    "rev": ctrl.runtime._watcher.rev,
                    "board_file": ctrl.runtime._board.path.name,
                    "board_msgs": ctrl.runtime._board.latest_id,
                    "issuer": oauth.issuer if oauth else None,
                    "mcp_url": f"{oauth.issuer}/mcp" if oauth else None,
                    "oauth_active": oauth is not None,
                    "oauth_clients": len(oauth.list_clients()) if oauth else 0,
                    "known_agents": len(ctrl.runtime._board.list_agents()),
                    "host": ctrl.config.host,
                    "port": ctrl.port,
                    "platform": platform.system(),
                    "shell": ctrl.runtime._processes.default_shell_name,
                    "available_shells": ctrl.runtime._processes.available_shells,
                    "computer_use": ctrl.config.computer_use,
                    "allow_sudo": bool(ctrl.config.allow_sudo),
                    "blocked_probes": ctrl.blocked_probes,
                    "queue_counts": ctrl.runtime._queue.counts(),
                },
            )
            return

        if method == "GET" and path == "/_admin/clients":
            self._send_json(
                200,
                {
                    "oauth_active": oauth is not None,
                    "oauth_clients": oauth.list_clients() if oauth else [],
                    "known_agents": ctrl.runtime._board.list_agents(),
                },
            )
            return

        if method == "GET" and path == "/_admin/changes":
            q = parse_qs(query, keep_blank_values=False)
            raw_limit = (q.get("limit") or ["15"])[0]
            try:
                limit = max(1, min(200, int(raw_limit)))
            except ValueError:
                self._send_json(400, {"error": "limit must be an integer."})
                return
            rev, events = ctrl.runtime._watcher.get_changes(limit=limit)
            self._send_json(
                200,
                {
                    "rev": rev,
                    "events": [ev.to_dict() for ev in events],
                },
            )
            return

        if method == "GET" and path == "/_admin/board":
            q = parse_qs(query, keep_blank_values=False)
            raw_limit = (q.get("limit") or ["10"])[0]
            try:
                limit = max(1, min(100, int(raw_limit)))
            except ValueError:
                self._send_json(400, {"error": "limit must be an integer."})
                return
            msgs = ctrl.runtime._board.read(limit=limit)
            self._send_json(
                200,
                {
                    "latest_id": ctrl.runtime._board.latest_id,
                    "board_file": ctrl.runtime._board.path.name,
                    "messages": [m.to_dict() for m in msgs],
                },
            )
            return

        if method == "GET" and path == "/_admin/queue":
            q = parse_qs(query, keep_blank_values=False)
            include_done = (q.get("include_done") or ["0"])[0] in {"1", "true", "yes"}
            items = ctrl.runtime._queue.list_items(include_done=include_done)
            self._send_json(
                200,
                {
                    "counts": ctrl.runtime._queue.counts(),
                    "items": [item.to_dict() for item in items],
                },
            )
            return

        if method == "GET" and path == "/_admin/plan":
            orch = ctrl.runtime._orchestrator
            packet = orch.build_review_packet(ctrl.runtime._workspace)
            self._send_json(
                200,
                {
                    "plan": orch.get_plan(),
                    "roles": orch.list_roles(),
                    "packet": packet,
                    "planner_edit": bool(ctrl.config.planner_edit),
                },
            )
            return

        if method == "GET" and path == "/_admin/roles":
            orch = ctrl.runtime._orchestrator
            self._send_json(200, orch.list_roles())
            return

        if method == "GET" and path == "/_admin/tools":
            q = parse_qs(query, keep_blank_values=False)
            actor = (q.get("actor") or ["worker-1"])[0].strip() or "worker-1"
            self._send_json(200, {"actor": actor, "tools": ctrl.runtime.tool_definitions(actor=actor)})
            return

        if method == "POST" and path in {
            "/_admin/pair",
            "/_admin/mode",
            "/_admin/desktop",
            "/_admin/revoke",
            "/_admin/say",
            "/_admin/steer",
            "/_admin/queue",
            "/_admin/queue/cancel",
            "/_admin/plan/approve",
            "/_admin/plan/claim",
            "/_admin/plan/step",
            "/_admin/roles",
            "/_admin/planner-edit",
            "/_admin/tool",
        }:
            try:
                body = self._read_json_dict()
            except OverflowError:
                self._send_json(413, {"error": "payload_too_large"})
                return
            except Exception:
                self._send_json(400, {"error": "Invalid JSON body."})
                return

            if path == "/_admin/pair":
                if oauth is None:
                    self._send_json(400, {"error": "OAuth is inactive (no HTTPS issuer configured)."})
                    return
                label = body.get("label")
                clean_label = str(label).strip() if label is not None else None
                manual = bool(body.get("manual", False))
                res = dict(oauth.arm(label=clean_label or None, manual=manual))
                res["mcp_url"] = f"{oauth.issuer}/mcp"
                self._send_json(200, res)
                return

            if path == "/_admin/mode":
                mode = str(body.get("mode") or "").strip().lower()
                if mode not in VALID_MODES:
                    self._send_json(400, {"error": f"Invalid mode {mode!r}. Expected one of {VALID_MODES}."})
                    return
                ctrl.config.mode = mode  # type: ignore[assignment]
                self._send_json(200, {"mode": ctrl.config.mode})
                return

            if path == "/_admin/desktop":
                if "enabled" not in body or not isinstance(body.get("enabled"), bool):
                    self._send_json(400, {"error": "'enabled' boolean is required."})
                    return
                ctrl.config.computer_use = bool(body["enabled"])
                self._send_json(200, {"computer_use": ctrl.config.computer_use})
                return

            if path == "/_admin/revoke":
                if oauth is None:
                    self._send_json(400, {"error": "OAuth is inactive."})
                    return
                raw_target = body.get("target")
                target = str(raw_target).strip() if raw_target is not None and str(raw_target).strip() else "all"
                removed = oauth.revoke(target)
                self._send_json(200, {"target": target, "removed": removed})
                return

            if path == "/_admin/say":
                raw_msg = body.get("message")
                message = str(raw_msg).strip() if raw_msg is not None else ""
                if not message:
                    self._send_json(400, {"error": "Message cannot be empty."})
                    return
                raw_to = body.get("to")
                to = str(raw_to).strip() if raw_to is not None and str(raw_to).strip() else "all"
                raw_sender = body.get("sender")
                sender = str(raw_sender).strip() if raw_sender is not None and str(raw_sender).strip() else "human"
                msg = ctrl.runtime._board.post(sender=sender, message=message, to=to)
                self._send_json(
                    200,
                    {
                        "message": msg.to_dict(),
                        "board_file": ctrl.runtime._board.path.name,
                    },
                )
                return

            if path in {"/_admin/steer", "/_admin/queue"}:
                kind = "steer" if path == "/_admin/steer" else "queue"
                raw_msg = body.get("message")
                message = str(raw_msg).strip() if raw_msg is not None else ""
                if not message:
                    self._send_json(400, {"error": f"{kind.capitalize()} message cannot be empty."})
                    return
                raw_to = body.get("to")
                to = str(raw_to).strip() if raw_to is not None and str(raw_to).strip() else "all"
                raw_sender = body.get("sender")
                sender = str(raw_sender).strip() if raw_sender is not None and str(raw_sender).strip() else "human"
                item = ctrl.runtime._queue.add(kind=kind, message=message, to=to, sender=sender)
                self._send_json(200, {"item": item.to_dict()})
                return

            if path == "/_admin/queue/cancel":
                if body.get("clear_all"):
                    cleared = ctrl.runtime._queue.clear_pending()
                    self._send_json(200, {"cleared": cleared})
                    return
                raw_id = body.get("id")
                if raw_id is None or isinstance(raw_id, bool):
                    self._send_json(400, {"error": "Provide 'id' or 'clear_all: true'."})
                    return
                try:
                    item_id = int(raw_id)
                except (TypeError, ValueError):
                    self._send_json(400, {"error": "id must be an integer."})
                    return
                try:
                    item = ctrl.runtime._queue.cancel(item_id)
                except KeyError as exc:
                    self._send_json(404, {"error": str(exc)})
                    return
                self._send_json(200, {"item": item.to_dict()})
                return

            if path == "/_admin/plan/approve":
                orch = ctrl.runtime._orchestrator
                try:
                    plan = orch.approve_plan(by=str(body.get("by") or "human"))
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                self._send_json(200, {"plan": plan})
                return

            if path == "/_admin/plan/claim":
                worker = str(body.get("worker") or "worker-1").strip() or "worker-1"
                wait_seconds = float(body.get("wait_seconds", 0.0))
                claimed = ctrl.runtime._orchestrator.claim_step(worker, wait_seconds=wait_seconds)
                self._send_json(
                    200,
                    {
                        "claimed": claimed,
                        "phase": ctrl.runtime._orchestrator.phase,
                        "workspace": str(ctrl.runtime._workspace.primary_root),
                    },
                )
                return

            if path == "/_admin/plan/step":
                worker = str(body.get("worker") or "worker-1").strip() or "worker-1"
                action = str(body.get("action") or "").strip().lower()
                try:
                    res = ctrl.runtime._orchestrator.report_step(
                        worker=worker,
                        action=action,
                        step_id=str(body["step_id"]) if body.get("step_id") is not None else None,
                        summary=str(body.get("summary") or ""),
                        error=str(body.get("error") or ""),
                        verify_output=str(body.get("verify_output") or ""),
                        files_touched=body.get("files_touched") if isinstance(body.get("files_touched"), list) else None,
                        reason=str(body.get("reason") or ""),
                        question=str(body.get("question") or ""),
                        completed=str(body.get("completed") or ""),
                        blockers=str(body.get("blockers") or ""),
                        release=bool(body.get("release", False)),
                    )
                except (ValueError, KeyError, PermissionError) as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                self._send_json(200, res)
                return

            if path == "/_admin/roles":
                target = str(body.get("agent") or "").strip()
                role = str(body.get("role") or "").strip().lower()
                note = str(body.get("note") or "").strip()
                if not target or not role:
                    self._send_json(400, {"error": "'agent' and 'role' are required."})
                    return
                try:
                    info = ctrl.runtime._orchestrator.set_role(target, role, by="human", note=note)
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                self._send_json(200, info)
                return

            if path == "/_admin/planner-edit":
                if "enabled" not in body or not isinstance(body.get("enabled"), bool):
                    self._send_json(400, {"error": "'enabled' boolean is required."})
                    return
                ctrl.config.planner_edit = bool(body["enabled"])
                self._send_json(200, {"planner_edit": ctrl.config.planner_edit})
                return

            if path == "/_admin/tool":
                actor = str(body.get("actor") or "worker-1").strip() or "worker-1"
                tool_name = str(body.get("name") or "").strip()
                arguments = body.get("arguments")
                if not tool_name:
                    self._send_json(400, {"error": "'name' is required."})
                    return
                if arguments is None:
                    arguments = {}
                if not isinstance(arguments, dict):
                    self._send_json(400, {"error": "'arguments' must be an object."})
                    return
                status, rpc_resp = ctrl.runtime.handle_jsonrpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": arguments},
                    },
                    auth_actor=actor,
                )
                self._send_json(status, rpc_resp or {})
                return

        self._send_json(404, {"error": "not_found"})

    def _render_approval_page(
        self,
        oauth: OAuthStore,
        ctrl: AnywhereServer,
        params: dict[str, str],
        *,
        retry: bool = False,
    ) -> str:
        hidden = "".join(
            f'<input type="hidden" name="{k}" value="{html.escape(params[k], quote=True)}">'
            for k in AUTH_FIELDS
            if k in params
        )
        confirmation = oauth.make_confirmation(params, AUTH_FIELDS)
        ws_name = html.escape(ctrl.runtime._workspace.primary_root.name)
        mode_name = html.escape(ctrl.config.mode)
        alert = (
            '<p role="alert" style="color:#b91c1c;font-weight:600;">'
            "Pairing code rejected or expired. Enter the current 12-character pairing code shown in your Anywhere terminal."
            "</p>"
            if retry
            else ""
        )
        return (
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<title>Pair Anywhere with an AI Client</title>"
            "<style>body{font-family:system-ui,sans-serif;max-width:520px;margin:48px auto;padding:0 16px;line-height:1.5;color:#111}"
            "code{background:#f3f4f6;padding:2px 6px;border-radius:4px}"
            "input[type=password]{font-size:16px;padding:8px 10px;width:220px;letter-spacing:1px}"
            "button{font-size:15px;padding:9px 16px;background:#111;color:#fff;border:0;border-radius:6px;cursor:pointer}</style>"
            "</head><body>"
            "<h1>Connect AI Client to Anywhere</h1>"
            f"<p>Workspace: <strong>{ws_name}</strong> &middot; Mode: <code>{mode_name}</code></p>"
            "<p>Approving grants your AI client (ChatGPT, Gemini, Claude, etc.) access to workspace tools enabled in this mode.</p>"
            f"{alert}"
            "<p>Enter the pairing code displayed in your <code>anywhere</code> CLI:</p>"
            f"<form method='post' action='/authorize'>{hidden}"
            f"<input type='hidden' name='confirmation' value='{html.escape(confirmation, quote=True)}'>"
            "<label>Pairing code <input type='password' name='pin' autocomplete='off' required autofocus></label> "
            "<button type='submit'>Approve</button></form>"
            "</body></html>"
        )

    def _handle_oauth(
        self,
        method: str,
        path: str,
        query: str,
        oauth: OAuthStore,
        ctrl: AnywhereServer,
    ) -> None:
        if method in {"GET", "HEAD"} and path in PR_METADATA_PATHS and not query:
            self._notify_http(ctrl, method, path, 200)
            self._send_json(
                200,
                {
                    "resource": oauth.resource,
                    "authorization_servers": [oauth.issuer],
                    "scopes_supported": ["mcp"],
                    "bearer_methods_supported": ["header"],
                },
            )
            return

        if method in {"GET", "HEAD"} and path in AUTH_METADATA_PATHS and not query:
            self._notify_http(ctrl, method, path, 200)
            self._send_json(
                200,
                {
                    "issuer": oauth.issuer,
                    "authorization_endpoint": f"{oauth.issuer}/authorize",
                    "token_endpoint": f"{oauth.issuer}/token",
                    "registration_endpoint": f"{oauth.issuer}/register",
                    "response_types_supported": ["code"],
                    "grant_types_supported": ["authorization_code", "refresh_token"],
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": list(SUPPORTED_AUTH_METHODS),
                    "scopes_supported": ["mcp"],
                    "authorization_response_iss_parameter_supported": True,
                },
            )
            return

        if path in {"/register", "/authorize", "/token"}:
            client_ip = self._client_ip()
            if not ctrl.rate_limiter.allow("auth", client_ip, limit=25, window_seconds=60.0):
                ctrl.record_blocked_probe()
                self._notify_http(ctrl, method, path, 429, "rate_limited")
                self._send_json(429, {"error": "rate_limited"}, headers={"Retry-After": "60"})
                return

        if method == "POST" and path == "/register" and not query:
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                raise OAuthError("invalid content type")
            raw = self._read_body(MAX_OAUTH_BODY_BYTES)
            body = json.loads(raw.decode("utf-8"))
            if not isinstance(body, dict):
                raise OAuthError("invalid json")
            redirects = body.get("redirect_uris")
            if not isinstance(redirects, list):
                raise OAuthError("missing redirect_uris")
            auth_method = body.get("token_endpoint_auth_method") or "client_secret_basic"
            reg = oauth.register(redirects=redirects, auth_method=auth_method)
            payload: dict[str, Any] = {
                "client_id": reg["client_id"],
                "redirect_uris": redirects,
                "token_endpoint_auth_method": reg["auth_method"],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            }
            if reg["client_secret"]:
                payload["client_secret"] = reg["client_secret"]
                payload["client_secret_expires_at"] = 0
            self._notify_http(ctrl, method, path, 201, f"auth={reg['auth_method']}")
            self._send_json(201, payload)
            return

        if method == "GET" and path == "/authorize":
            params = _parse_single_values(query)
            resource = params.get("resource") or oauth.resource
            if (
                params.get("response_type") != "code"
                or not oauth.accepts_redirect(params.get("redirect_uri", ""))
                or params.get("code_challenge_method") != "S256"
                or resource != oauth.resource
            ):
                raise OAuthError("invalid authorize query")
            if not oauth.is_pairing_active():
                ctrl.record_blocked_probe()
                self._notify_http(ctrl, method, path, 403, "pairing_closed")
                self._send_json(403, {"error": "pairing_closed"})
                return
            self._notify_http(ctrl, method, path, 200, "approval_page")
            self._send_html(200, self._render_approval_page(oauth, ctrl, params, retry=False))
            return

        if method == "POST" and path == "/authorize" and not query:
            origin = self.headers.get("Origin")
            if origin and origin != oauth.issuer and origin != "null":
                raise OAuthError("invalid origin")
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/x-www-form-urlencoded":
                raise OAuthError("invalid content type")
            raw = self._read_body(MAX_OAUTH_BODY_BYTES)
            params = _parse_single_values(raw.decode("utf-8"))
            if (
                not oauth.verify_confirmation(params.get("confirmation", ""), params, AUTH_FIELDS)
                or params.get("response_type") != "code"
                or not oauth.accepts_redirect(params.get("redirect_uri", ""))
            ):
                raise OAuthError("invalid authorization submission")

            try:
                code = oauth.authorize(
                    client_id=params.get("client_id", ""),
                    redirect_uri=params.get("redirect_uri", ""),
                    code_challenge=params.get("code_challenge", ""),
                    code_challenge_method=params.get("code_challenge_method", ""),
                    state=params.get("state", ""),
                    resource=params.get("resource"),
                    pin=params.get("pin", ""),
                )
            except OAuthError as exc:
                if "invalid pairing code" in str(exc):
                    self._notify_http(ctrl, method, path, 400, "invalid_pin")
                    self._send_html(400, self._render_approval_page(oauth, ctrl, params, retry=True))
                    return
                raise

            sep = "&" if "?" in params["redirect_uri"] else "?"
            redirect_target = (
                f"{params['redirect_uri']}{sep}"
                f"{urlencode({'code': code, 'state': params.get('state', ''), 'iss': oauth.issuer})}"
            )
            approved_html = (
                "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                "<title>Anywhere Approved</title>"
                "<style>body{font-family:system-ui,sans-serif;max-width:520px;margin:48px auto;padding:0 16px;line-height:1.5}</style>"
                "</head><body>"
                "<h1>Anywhere approval accepted</h1>"
                "<p>Return to your AI client to finish connecting. Do not submit the pairing code again.</p>"
                f"<p><a id='continue' href='{html.escape(redirect_target, quote=True)}' rel='noreferrer'>Continue to AI Client</a></p>"
                "</body></html>"
            )
            self._notify_http(ctrl, method, path, 200, "code_issued")
            self._send_html(200, approved_html, headers={"Referrer-Policy": "no-referrer"})
            return

        if method == "POST" and path == "/token" and not query:
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/x-www-form-urlencoded":
                raise OAuthError("invalid content type")
            raw = self._read_body(MAX_OAUTH_BODY_BYTES)
            params = _parse_single_values(raw.decode("utf-8"))

            auth_header = self.headers.get("Authorization")
            if auth_header is not None:
                if "client_id" in params or "client_secret" in params:
                    raise OAuthError("duplicate client auth")
                m = re.match(r"^Basic\s+([A-Za-z0-9+/=]+)$", auth_header.strip(), re.IGNORECASE)
                if not m:
                    raise OAuthError("invalid basic auth")
                try:
                    decoded = base64.b64decode(m.group(1), validate=True).decode("utf-8")
                except Exception as exc:
                    raise OAuthError("invalid basic auth") from exc
                if ":" not in decoded:
                    raise OAuthError("invalid basic auth")
                raw_id, raw_secret = decoded.split(":", 1)
                client_id = unquote(raw_id)
                client_secret = unquote(raw_secret)
                auth_method = "client_secret_basic"
            else:
                client_id = params.get("client_id", "")
                client_secret = params.get("client_secret", "")
                auth_method = "none" if "client_secret" not in params else "client_secret_post"

            grant_type = params.get("grant_type")
            if grant_type == "authorization_code":
                tokens = oauth.exchange(
                    client_id=client_id,
                    client_secret=client_secret,
                    auth_method=auth_method,
                    code=params.get("code", ""),
                    code_verifier=params.get("code_verifier", ""),
                    redirect_uri=params.get("redirect_uri", ""),
                    resource=params.get("resource"),
                )
                self._notify_http(ctrl, method, path, 200, "authorization_code")
                self._send_json(200, tokens)
                return

            if grant_type == "refresh_token":
                tokens = oauth.refresh(
                    client_id=client_id,
                    client_secret=client_secret,
                    auth_method=auth_method,
                    refresh_token=params.get("refresh_token", ""),
                    resource=params.get("resource"),
                )
                self._notify_http(ctrl, method, path, 200, "refresh_token")
                self._send_json(200, tokens)
                return

            raise OAuthError("unsupported grant_type")

        ctrl.record_blocked_probe()
        client_ip = self._client_ip()
        if not ctrl.rate_limiter.allow("not_found", client_ip, limit=30, window_seconds=60.0):
            self._notify_http(ctrl, method, path, 429, "scanner_throttled")
            self._send_json(429, {"error": "rate_limited"}, headers={"Retry-After": "60"})
            return
        self._send_json(404, {"error": "not_found"})


class AnywhereServer:
    """Lifecycle wrapper around the threaded HTTP server."""

    def __init__(
        self,
        *,
        config: Config,
        runtime: McpRuntime,
        oauth: OAuthStore | None = None,
        admin_token: str | None = None,
        on_http: Callable[[str, str, int, str], None] | None = None,
    ) -> None:
        self.config = config
        self.runtime = runtime
        self.oauth = oauth
        self.admin_token = admin_token or secrets.token_urlsafe(32)
        self.on_http = on_http
        self.rate_limiter = RateLimiter()
        self._probe_lock = threading.Lock()
        self._blocked_probes = 0
        self._httpd: AnywhereHttpServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def blocked_probes(self) -> int:
        with self._probe_lock:
            return self._blocked_probes

    def record_blocked_probe(self) -> int:
        with self._probe_lock:
            self._blocked_probes += 1
            return self._blocked_probes

    @property
    def port(self) -> int:
        if self._httpd is None:
            return self.config.port
        return int(self._httpd.server_address[1])

    def set_oauth(self, oauth: OAuthStore | None) -> None:
        self.oauth = oauth

    def start(self) -> int:
        if self._httpd is not None:
            return self.port
        self._httpd = AnywhereHttpServer((self.config.host, self.config.port), self)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="anywhere-http",
            daemon=True,
        )
        self._thread.start()
        return self.port

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
