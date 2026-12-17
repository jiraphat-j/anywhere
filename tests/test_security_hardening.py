"""Tests for public exposure hardening, rate limiting, pairing lock, and Funnel teardown."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

from anywhere.board import MarkdownBoard
from anywhere.cli import _handle_slash_command, parse_config
from anywhere.config import Config
from anywhere.control import ADMIN_HEADER
from anywhere.mcp import McpRuntime
from anywhere.oauth import OAuthStore
from anywhere.queue import OperatorQueue
from anywhere.server import AnywhereServer
from anywhere.tools.shell import ProcessManager
from anywhere.tunnel import _start_tailscale
from anywhere.watcher import WorkspaceWatcher
from anywhere.workspace import Workspace


def _challenge() -> str:
    verifier = "security-test-verifier-string-over-43-characters-long"
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


class TestPublicSecurityHardening(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "work"
        self.state = Path(self.tmp.name) / "state"
        self.root.mkdir()
        self.state.mkdir()

        self.issuer = "https://vm.tail123.ts.net"
        self.cfg = Config(roots=[self.root], mode="full", state_dir=self.state, headless=True)
        self.ws = Workspace([self.root])
        self.watcher = WorkspaceWatcher(self.ws, poll_interval=5.0)
        self.board = MarkdownBoard(self.root / self.cfg.board_file, watcher=self.watcher)
        self.queue = OperatorQueue(self.state / "queue.json")
        self.processes = ProcessManager(self.ws, self.watcher, headless=True)
        self.runtime = McpRuntime(
            config=self.cfg,
            workspace=self.ws,
            watcher=self.watcher,
            board=self.board,
            processes=self.processes,
            queue=self.queue,
        )
        self.oauth = OAuthStore(self.state / "oauth.json", self.issuer)
        self.http_events: list[tuple[str, str, int, str]] = []
        self.server = AnywhereServer(
            config=self.cfg,
            runtime=self.runtime,
            oauth=self.oauth,
            on_http=lambda m, p, s, d: self.http_events.append((m, p, s, d)),
        )
        self.port = self.server.start()

    def tearDown(self) -> None:
        self.server.stop()
        self.watcher.stop()
        self.processes.kill_all()
        self.tmp.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, hdrs, data
        finally:
            conn.close()

    def test_minimal_health_and_hardened_response_headers(self) -> None:
        status, headers, raw = self._req("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw), {"ok": True})
        self.assertEqual(headers.get("server"), "http")
        self.assertNotIn("python", headers.get("server", "").lower())
        self.assertNotIn("basehttp", headers.get("server", "").lower())
        self.assertEqual(headers.get("x-robots-tag"), "noindex, nofollow")
        self.assertIn("max-age=", headers.get("strict-transport-security", ""))

    def test_authorize_locked_when_closed_and_via_slash_lock(self) -> None:
        query = urlencode(
            {
                "response_type": "code",
                "client_id": "any-client",
                "redirect_uri": "https://oauth-redirect.googleusercontent.com/r/app1",
                "code_challenge": _challenge(),
                "code_challenge_method": "S256",
                "state": "abc",
                "resource": f"{self.issuer}/mcp",
            }
        )
        # Closed initially -> 403 pairing_closed (does not render approval HTML)
        st1, _, d1 = self._req("GET", f"/authorize?{query}")
        self.assertEqual(st1, 403)
        self.assertEqual(json.loads(d1)["error"], "pairing_closed")

        # Armed -> 200 renders approval HTML
        self.oauth.arm(label="gemini-1")
        st2, _, _ = self._req("GET", f"/authorize?{query}")
        self.assertEqual(st2, 200)

        # /lock closes pairing window immediately -> 403 again
        keep = _handle_slash_command(
            "/lock",
            cfg=self.cfg,
            oauth=self.oauth,
            watcher=self.watcher,
            board=self.board,
            queue=self.queue,
            processes=self.processes,
            server=self.server,
        )
        self.assertTrue(keep)
        st3, _, _ = self._req("GET", f"/authorize?{query}")
        self.assertEqual(st3, 403)

    def test_scanner_404_quiet_logs_rate_limit_and_admin_unaffected(self) -> None:
        bot_headers = {"X-Forwarded-For": "198.51.100.77"}
        for i in range(30):
            st, _, _ = self._req("GET", f"/.env.{i}", headers=bot_headers)
            self.assertEqual(st, 404)

        # Scanner 404 probes must NOT spam terminal HTTP events.
        self.assertFalse(any(status == 404 for _, _, status, _ in self.http_events))

        # 31st probe from same proxied bot IP triggers 429 rate_limited
        st_429, hdr_429, body_429 = self._req("GET", "/wp-admin/setup-config.php", headers=bot_headers)
        self.assertEqual(st_429, 429)
        self.assertEqual(hdr_429.get("retry-after"), "60")
        self.assertEqual(json.loads(body_429)["error"], "rate_limited")
        self.assertTrue(any(status == 429 and det == "scanner_throttled" for _, _, status, det in self.http_events))

        # Auth endpoint burst from separate IP hits 429 after 25 requests
        auth_headers = {"Content-Type": "application/json", "X-Forwarded-For": "203.0.113.9"}
        for _ in range(25):
            st, _, _ = self._req("POST", "/register", body=b"{}", headers=auth_headers)
            self.assertEqual(st, 400)
        st_auth_429, hdr_auth_429, _ = self._req("POST", "/register", body=b"{}", headers=auth_headers)
        self.assertEqual(st_auth_429, 429)
        self.assertEqual(hdr_auth_429.get("retry-after"), "60")

        # Direct loopback /_admin/status (no proxy headers) works and reports blocked_probes count
        st_admin, _, raw_admin = self._req("GET", "/_admin/status", headers={ADMIN_HEADER: self.server.admin_token})
        self.assertEqual(st_admin, 200)
        self.assertGreaterEqual(json.loads(raw_admin)["blocked_probes"], 32)

    def test_tailscale_funnel_auto_close_and_keep_funnel_flag(self) -> None:
        cfg_default = Config.from_env({})
        self.assertFalse(cfg_default.keep_funnel)
        cfg_env = Config.from_env({"ANYWHERE_KEEP_FUNNEL": "1"})
        self.assertTrue(cfg_env.keep_funnel)
        _, parsed = parse_config([str(self.root), "--keep-funnel"])
        self.assertTrue(parsed.keep_funnel)

        fake_status = json.dumps({"BackendState": "Running", "Self": {"DNSName": "vm.tail123.ts.net."}})
        ok = subprocess.CompletedProcess(args=[], returncode=0, stdout=fake_status, stderr="")
        ok_empty = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return ok if len(calls) == 1 else ok_empty

        # Default keep_funnel=False -> stop() turns off Funnel on port 443
        with mock.patch("anywhere.tunnel._find_binary", return_value="/usr/bin/tailscale"), mock.patch(
            "anywhere.tunnel.subprocess.run", side_effect=fake_run
        ), mock.patch("anywhere.tunnel._probe_tunnel_health", return_value=True):
            handle = _start_tailscale(8787, auto_funnel=True, keep_funnel=False)
        self.assertIn("auto-closes on exit", handle.note)
        with mock.patch("anywhere.tunnel.subprocess.run", side_effect=fake_run):
            handle.stop()
        self.assertEqual(calls[-1], ["/usr/bin/tailscale", "funnel", "--https=443", "off"])

        # keep_funnel=True -> stop() does NOT tear down Funnel
        calls.clear()
        with mock.patch("anywhere.tunnel._find_binary", return_value="/usr/bin/tailscale"), mock.patch(
            "anywhere.tunnel.subprocess.run", side_effect=fake_run
        ), mock.patch("anywhere.tunnel._probe_tunnel_health", return_value=True):
            handle_keep = _start_tailscale(8787, auto_funnel=True, keep_funnel=True)
        self.assertIn("--keep-funnel", handle_keep.note)
        count_before_stop = len(calls)
        with mock.patch("anywhere.tunnel.subprocess.run", side_effect=fake_run):
            handle_keep.stop()
        self.assertEqual(len(calls), count_before_stop)


if __name__ == "__main__":
    unittest.main()
