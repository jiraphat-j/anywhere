"""Tests for headless `anywhere ctl`, `/_admin/*` security, and loopback/poll_interval config."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import http.client
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from anywhere.board import MarkdownBoard
from anywhere.cli import main, parse_config
from anywhere.config import Config
from anywhere.control import (
    ADMIN_HEADER,
    ControlError,
    load_runtime_info,
    remove_runtime_info,
    runtime_file_path,
    write_runtime_info,
)
from anywhere.mcp import McpRuntime
from anywhere.oauth import OAuthStore
from anywhere.server import AnywhereServer
from anywhere.tools.files import write_file
from anywhere.tools.shell import ProcessManager
from anywhere.watcher import WorkspaceWatcher
from anywhere.workspace import Workspace


def _pkce_pair() -> tuple[str, str]:
    verifier = "verifier_" + ("B" * 48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    return verifier, challenge


class TestControlAndVmDefaults(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "work"
        self.state = Path(self.tmp.name) / "state"
        self.root.mkdir()
        self.state.mkdir()

        self.cfg = Config(
            roots=[self.root],
            mode="full",
            host="127.0.0.1",
            port=0,
            state_dir=self.state,
            headless=True,
        )
        self.ws = Workspace([self.root])
        self.watcher = WorkspaceWatcher(self.ws, poll_interval=1.0)
        self.board = MarkdownBoard(self.root / self.cfg.board_file, watcher=self.watcher)
        self.processes = ProcessManager(self.ws, self.watcher)
        self.runtime = McpRuntime(
            config=self.cfg,
            workspace=self.ws,
            watcher=self.watcher,
            board=self.board,
            processes=self.processes,
        )
        self.server = AnywhereServer(config=self.cfg, runtime=self.runtime, oauth=None)
        self.port = self.server.start()
        self.issuer = f"http://127.0.0.1:{self.port}"
        self.oauth = OAuthStore(self.state / "oauth.json", self.issuer)
        self.server.set_oauth(self.oauth)
        write_runtime_info(
            self.state,
            host=self.cfg.host,
            port=self.port,
            admin_token=self.server.admin_token,
            issuer=self.issuer,
            workspace=self.root,
        )

    def tearDown(self) -> None:
        remove_runtime_info(self.state, expected_pid=os.getpid())
        self.watcher.stop()
        self.processes.kill_all()
        self.server.stop()
        self.tmp.cleanup()

    def _run_ctl(self, *ctl_args: str) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main(["ctl", "--state-dir", str(self.state), *ctl_args])
        return rc, out.getvalue(), err.getvalue()

    def _http(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def _complete_pair(self, label: str, pin: str) -> str:
        redirect = "https://oauth-redirect.googleusercontent.com/r/ctl-test"
        st, reg_bytes = self._http(
            "POST",
            "/register",
            body=json.dumps(
                {
                    "redirect_uris": [redirect],
                    "token_endpoint_auth_method": "client_secret_basic",
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st, 201)
        reg = json.loads(reg_bytes)
        verifier, challenge = _pkce_pair()
        auth_q = urlencode(
            {
                "response_type": "code",
                "client_id": reg["client_id"],
                "redirect_uri": redirect,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "s1",
                "resource": f"{self.issuer}/mcp",
            }
        )
        st, html_bytes = self._http("GET", f"/authorize?{auth_q}")
        self.assertEqual(st, 200)
        conf = re.search(r"name='confirmation' value='([^']+)'", html_bytes.decode("utf-8")).group(1)

        st, approved = self._http(
            "POST",
            "/authorize",
            body=urlencode(
                {
                    "response_type": "code",
                    "client_id": reg["client_id"],
                    "redirect_uri": redirect,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": "s1",
                    "resource": f"{self.issuer}/mcp",
                    "confirmation": conf,
                    "pin": pin,
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(st, 200)
        href = re.search(r"href='([^']+)'", approved.decode("utf-8")).group(1).replace("&amp;", "&")
        code = parse_qs(urlparse(href).query)["code"][0]

        creds = base64.b64encode(f"{reg['client_id']}:{reg['client_secret']}".encode("utf-8")).decode("ascii")
        st, tok_bytes = self._http(
            "POST",
            "/token",
            body=urlencode(
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "code_verifier": verifier,
                    "redirect_uri": redirect,
                    "resource": f"{self.issuer}/mcp",
                }
            ).encode("utf-8"),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Authorization": f"Basic {creds}",
            },
        )
        self.assertEqual(st, 200)
        return json.loads(tok_bytes)["access_token"]

    def test_ctl_end_to_end_workflow(self) -> None:
        # status (--json before and after subcommand)
        rc, out, _ = self._run_ctl("status", "--json")
        self.assertEqual(rc, 0)
        st_data = json.loads(out)
        self.assertTrue(st_data["ok"])
        self.assertEqual(st_data["mode"], "full")
        self.assertEqual(st_data["mcp_url"], f"{self.issuer}/mcp")

        rc, out_pre, _ = self._run_ctl("--json", "status")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out_pre)["port"], self.port)

        # pair & complete OAuth flow
        rc, out, _ = self._run_ctl("pair", "gemini-2", "--json")
        self.assertEqual(rc, 0)
        pair_data = json.loads(out)
        self.assertEqual(pair_data["label"], "gemini-2")
        access_token = self._complete_pair("gemini-2", pair_data["pin"])

        # pair --manual
        rc, out, _ = self._run_ctl("pair", "manual-vm", "--manual", "--json")
        self.assertEqual(rc, 0)
        manual_data = json.loads(out)
        self.assertIn("client_id", manual_data)
        self.assertIn("client_secret", manual_data)

        # mode switching live & reflected in MCP tools/list
        rc, out, _ = self._run_ctl("mode", "ro")
        self.assertEqual(rc, 0)
        self.assertIn("ro", out)
        st_code, tools_raw = self._http(
            "POST",
            "/mcp",
            body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {access_token}",
            },
        )
        self.assertEqual(st_code, 200)
        tool_names = {t["name"] for t in json.loads(tools_raw)["result"]["tools"]}
        self.assertNotIn("write_file", tool_names)
        self.assertNotIn("exec_command", tool_names)

        # clients & revoke
        rc, out, _ = self._run_ctl("clients", "--json")
        self.assertEqual(rc, 0)
        clients_data = json.loads(out)
        self.assertEqual(len(clients_data["oauth_clients"]), 1)
        self.assertEqual(clients_data["oauth_clients"][0]["label"], "gemini-2")

        rc, out, _ = self._run_ctl("revoke", "gemini-2")
        self.assertEqual(rc, 0)
        self.assertIn("Revoked 1", out)
        st_revoked, _ = self._http(
            "POST",
            "/mcp",
            body=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {access_token}",
            },
        )
        self.assertEqual(st_revoked, 401)

        # changes, say, and board
        write_file(self.ws, self.watcher, path="hello.txt", content="hi\n", actor="gemini-1")
        rc, out, _ = self._run_ctl("changes", "5")
        self.assertEqual(rc, 0)
        self.assertIn("hello.txt", out)

        rc, out, _ = self._run_ctl("say", "VM deploy verified", "--to", "gemini-1")
        self.assertEqual(rc, 0)
        self.assertIn("Posted #1", out)

        rc, out, _ = self._run_ctl("board", "5")
        self.assertEqual(rc, 0)
        self.assertIn("VM deploy verified", out)

    def test_admin_endpoints_reject_missing_wrong_or_proxied_requests(self) -> None:
        # Missing token -> 404
        st, _ = self._http("GET", "/_admin/status")
        self.assertEqual(st, 404)

        # Wrong token -> 404
        st, _ = self._http("GET", "/_admin/status", headers={ADMIN_HEADER: "wrong-token"})
        self.assertEqual(st, 404)

        # Valid token but proxy forwarding headers present -> 404
        for proxy_header in ("X-Forwarded-For", "Forwarded", "X-Real-IP", "CF-Connecting-IP"):
            st, _ = self._http(
                "GET",
                "/_admin/status",
                headers={ADMIN_HEADER: self.server.admin_token, proxy_header: "203.0.113.9"},
            )
            self.assertEqual(st, 404, f"Expected 404 when {proxy_header} is set")

        # Direct loopback with valid token -> 200
        st, _ = self._http(
            "GET",
            "/_admin/status",
            headers={ADMIN_HEADER: self.server.admin_token},
        )
        self.assertEqual(st, 200)

    def test_runtime_info_pid_cleanup(self) -> None:
        info = load_runtime_info(self.state)
        self.assertEqual(info["port"], self.port)
        self.assertEqual(info["connect_host"], "127.0.0.1")

        # Cleanup with another PID must leave file intact.
        remove_runtime_info(self.state, expected_pid=os.getpid() + 99999)
        self.assertTrue(runtime_file_path(self.state).exists())

        # Cleanup with matching PID removes file, and subsequent load fails clearly.
        remove_runtime_info(self.state, expected_pid=os.getpid())
        self.assertFalse(runtime_file_path(self.state).exists())
        with self.assertRaises(ControlError):
            load_runtime_info(self.state)

    def test_loopback_default_and_poll_interval(self) -> None:
        env_cfg = Config.from_env(
            {
                "ANYWHERE_URL": "https://vm.example.com",
                "ANYWHERE_HEADLESS": "true",
                "ANYWHERE_POLL_INTERVAL": "2.5",
            }
        )
        self.assertEqual(env_cfg.host, "127.0.0.1")
        self.assertEqual(env_cfg.poll_interval, 2.5)

        _, cli_cfg = parse_config(
            [str(self.root), "--url", "https://vm.example.com", "--headless", "--poll-interval", "0.5"]
        )
        self.assertEqual(cli_cfg.host, "127.0.0.1")
        self.assertEqual(cli_cfg.poll_interval, 0.5)


if __name__ == "__main__":
    unittest.main()
