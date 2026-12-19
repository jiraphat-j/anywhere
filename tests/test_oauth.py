"""Tests for Gemini OAuth 2.0 + PKCE + multi-client pairing over HTTP."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import re
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from anywhere.board import MarkdownBoard
from anywhere.config import Config
from anywhere.mcp import McpRuntime
from anywhere.oauth import OAuthStore, is_valid_google_callback
from anywhere.server import AnywhereServer
from anywhere.tools.shell import ProcessManager
from anywhere.watcher import WorkspaceWatcher
from anywhere.workspace import Workspace


def _pkce_pair() -> tuple[str, str]:
    verifier = "verifier_" + ("A" * 48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    return verifier, challenge


class TestOAuthFlow(unittest.TestCase):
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
        self.workspace = Workspace([self.root])
        self.watcher = WorkspaceWatcher(self.workspace, poll_interval=1.0)
        self.board = MarkdownBoard(self.root / self.cfg.board_file, watcher=self.watcher)
        self.processes = ProcessManager(self.workspace, self.watcher)
        self.runtime = McpRuntime(
            config=self.cfg,
            workspace=self.workspace,
            watcher=self.watcher,
            board=self.board,
            processes=self.processes,
        )
        self.server = AnywhereServer(config=self.cfg, runtime=self.runtime, oauth=None)
        self.port = self.server.start()
        self.issuer = f"http://127.0.0.1:{self.port}"
        self.oauth = OAuthStore(self.state / "oauth.json", self.issuer)
        self.server.set_oauth(self.oauth)

    def tearDown(self) -> None:
        self.watcher.stop()
        self.processes.kill_all()
        self.server.stop()
        self.tmp.cleanup()

    def _request(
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
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    def _pair_dcr_client(self, label: str, redirect_uri: str, auth_method: str = "client_secret_basic") -> dict[str, str]:
        armed = self.oauth.arm(label=label)
        pin = armed["pin"]

        reg_body = json.dumps(
            {
                "redirect_uris": [redirect_uri],
                "token_endpoint_auth_method": auth_method,
            }
        ).encode("utf-8")
        status, _, data = self._request(
            "POST",
            "/register",
            body=reg_body,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 201, data.decode("utf-8", errors="replace"))
        reg = json.loads(data)
        client_id = reg["client_id"]
        client_secret = reg.get("client_secret", "")

        verifier, challenge = _pkce_pair()
        auth_query = urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": f"state-{label}",
                "resource": f"{self.issuer}/mcp",
            }
        )
        status, _, html_bytes = self._request("GET", f"/authorize?{auth_query}")
        self.assertEqual(status, 200)
        html_text = html_bytes.decode("utf-8")
        conf_match = re.search(r"name='confirmation' value='([^']+)'", html_text)
        self.assertIsNotNone(conf_match)
        confirmation = conf_match.group(1)

        form = urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": f"state-{label}",
                "resource": f"{self.issuer}/mcp",
                "confirmation": confirmation,
                "pin": pin,
            }
        ).encode("utf-8")
        status, _, approved_bytes = self._request(
            "POST",
            "/authorize",
            body=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 200)
        link_match = re.search(r"href='([^']+)'", approved_bytes.decode("utf-8"))
        self.assertIsNotNone(link_match)
        callback_url = urlparse(link_match.group(1).replace("&amp;", "&"))
        code = parse_qs(callback_url.query)["code"][0]

        token_headers = {"Content-Type": "application/x-www-form-urlencoded"}
        token_params = {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
            "resource": f"{self.issuer}/mcp",
        }
        if auth_method == "client_secret_basic":
            creds = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
            token_headers["Authorization"] = f"Basic {creds}"
        else:
            token_params["client_id"] = client_id
            if auth_method == "client_secret_post":
                token_params["client_secret"] = client_secret

        status, _, tok_bytes = self._request(
            "POST",
            "/token",
            body=urlencode(token_params).encode("utf-8"),
            headers=token_headers,
        )
        self.assertEqual(status, 200, tok_bytes.decode("utf-8", errors="replace"))
        tokens = json.loads(tok_bytes)
        return {
            "client_id": client_id,
            "client_secret": client_secret,
            "access_token": tokens["access_token"],
            "refresh_token": tokens["refresh_token"],
            "auth_method": auth_method,
        }

    def test_google_callback_validation(self) -> None:
        self.assertTrue(is_valid_google_callback("https://oauth-redirect.googleusercontent.com/r/abc123"))
        self.assertTrue(is_valid_google_callback("https://oauth-redirect-sandbox.googleusercontent.com/a/app"))
        self.assertTrue(is_valid_google_callback("https://vertexaisearch.cloud.google.com/oauth-redirect"))
        self.assertFalse(is_valid_google_callback("https://vertexaisearch.cloud.google.com/other"))
        self.assertFalse(is_valid_google_callback("https://evil.example.com/r/abc"))
        self.assertFalse(is_valid_google_callback("http://oauth-redirect.googleusercontent.com/r/abc"))
        self.assertFalse(is_valid_google_callback("https://oauth-redirect.googleusercontent.com/r/abc?foo=1"))

    def test_discovery_and_unauthorized_mcp(self) -> None:
        http_events: list[tuple[str, str, int, str]] = []
        self.server.on_http = lambda m, p, s, d: http_events.append((m, p, s, d))

        s1, _, d1 = self._request("GET", "/.well-known/oauth-protected-resource/mcp")
        self.assertEqual(s1, 200)
        self.assertEqual(json.loads(d1)["resource"], f"{self.issuer}/mcp")

        for meta_path in (
            "/.well-known/oauth-authorization-server",
            "/.well-known/oauth-authorization-server/mcp",
            "/.well-known/openid-configuration",
        ):
            s2, _, d2 = self._request("GET", meta_path)
            self.assertEqual(s2, 200, meta_path)
            meta = json.loads(d2)
            self.assertEqual(meta["registration_endpoint"], f"{self.issuer}/register")

        sh1, _, dh1 = self._request("HEAD", "/.well-known/oauth-protected-resource/mcp")
        self.assertEqual(sh1, 200)
        self.assertEqual(dh1, b"")

        sh2, _, dh2 = self._request("HEAD", "/health")
        self.assertEqual(sh2, 200)
        self.assertEqual(dh2, b"")

        s3, h3, _ = self._request(
            "POST",
            "/mcp",
            body=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(s3, 401)
        self.assertIn("resource_metadata=", h3.get("www-authenticate", ""))

        s_bad, _, _ = self._request("GET", "/authorize?response_type=token")
        self.assertEqual(s_bad, 400)
        self.assertTrue(any(p == "/authorize" and st == 400 and "invalid authorize query" in det for _, p, st, det in http_events))

    def test_multi_client_pairing_refresh_and_selective_revoke(self) -> None:
        redirect = "https://oauth-redirect.googleusercontent.com/r/gemini-custom-app"
        c1 = self._pair_dcr_client("gemini-1", redirect, auth_method="client_secret_basic")
        c2 = self._pair_dcr_client("gemini-2", redirect, auth_method="client_secret_post")

        # Both paired clients can call /mcp simultaneously.
        for client in (c1, c2):
            status, _, data = self._request(
                "POST",
                "/mcp",
                body=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {client['access_token']}",
                },
            )
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(data)["result"], {})

        # Refresh client 2 token
        status, _, ref_bytes = self._request(
            "POST",
            "/token",
            body=urlencode(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": c2["refresh_token"],
                    "client_id": c2["client_id"],
                    "client_secret": c2["client_secret"],
                    "resource": f"{self.issuer}/mcp",
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 200)
        new_c2_access = json.loads(ref_bytes)["access_token"]

        # Revoking client 1 leaves client 2 active.
        self.assertEqual(self.oauth.revoke("gemini-1"), 1)
        s_revoked, _, _ = self._request(
            "POST",
            "/mcp",
            body=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {c1['access_token']}",
            },
        )
        self.assertEqual(s_revoked, 401)

        s_active, _, _ = self._request(
            "POST",
            "/mcp",
            body=b'{"jsonrpc":"2.0","id":2,"method":"ping"}',
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {new_c2_access}",
            },
        )
        self.assertEqual(s_active, 200)

    def test_wrong_pin_rejected_and_locks_after_five_tries(self) -> None:
        redirect = "https://oauth-redirect.googleusercontent.com/r/pin-test"
        armed = self.oauth.arm(label="tester")
        reg = self.oauth.register(redirects=[redirect], auth_method="none")
        _, challenge = _pkce_pair()

        query = urlencode(
            {
                "response_type": "code",
                "client_id": reg["client_id"],
                "redirect_uri": redirect,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "xyz",
                "resource": f"{self.issuer}/mcp",
            }
        )
        status, _, html_bytes = self._request("GET", f"/authorize?{query}")
        self.assertEqual(status, 200)
        conf = re.search(r"name='confirmation' value='([^']+)'", html_bytes.decode("utf-8")).group(1)

        for attempt in range(5):
            form = urlencode(
                {
                    "response_type": "code",
                    "client_id": reg["client_id"],
                    "redirect_uri": redirect,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": "xyz",
                    "resource": f"{self.issuer}/mcp",
                    "confirmation": conf,
                    "pin": "2222-2222-2222",
                }
            ).encode("utf-8")
            st, _, _ = self._request(
                "POST",
                "/authorize",
                body=form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            self.assertEqual(st, 400)

        # Even the real PIN is now rejected because max tries (5) were exhausted.
        form_real = urlencode(
            {
                "response_type": "code",
                "client_id": reg["client_id"],
                "redirect_uri": redirect,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "xyz",
                "resource": f"{self.issuer}/mcp",
                "confirmation": conf,
                "pin": armed["pin"],
            }
        ).encode("utf-8")
        st_after, _, _ = self._request(
            "POST",
            "/authorize",
            body=form_real,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(st_after, 400)

    def test_manual_client_pairing(self) -> None:
        armed = self.oauth.arm(label="manual-ai", manual=True)
        verifier, challenge = _pkce_pair()
        redirect = "https://oauth-redirect.googleusercontent.com/r/manual"
        code = self.oauth.authorize(
            client_id=armed["client_id"],
            redirect_uri=redirect,
            code_challenge=challenge,
            code_challenge_method="S256",
            state="manual-state",
            resource=f"{self.issuer}/mcp",
            pin=armed["pin"],
        )
        tokens = self.oauth.exchange(
            client_id=armed["client_id"],
            client_secret=armed["client_secret"],
            auth_method="client_secret_basic",
            code=code,
            code_verifier=verifier,
            redirect_uri=redirect,
            resource=f"{self.issuer}/mcp",
        )
        verified = self.oauth.verify_access_token(tokens["access_token"])
        self.assertIsNotNone(verified)
        self.assertEqual(verified["label"], "manual-ai")

    def test_register_diagnostics_and_dcr_retry(self) -> None:
        http_events: list[tuple[str, str, int, str]] = []
        self.server.on_http = lambda m, p, s, d: http_events.append((m, p, s, d))
        redirect = "https://oauth-redirect.googleusercontent.com/r/dcr-retry"
        reg_body = json.dumps(
            {"redirect_uris": [redirect], "token_endpoint_auth_method": "client_secret_post"}
        ).encode("utf-8")

        # Without an open pairing window -> 400 + clear local diagnostic
        st, _, data = self._request("POST", "/register", body=reg_body, headers={"Content-Type": "application/json"})
        self.assertEqual(st, 400)
        self.assertEqual(json.loads(data), {"error": "invalid_request"})
        self.assertTrue(any(p == "/register" and s == 400 and "no active pairing window" in d for _, p, s, d in http_events))

        # With an open pairing window, retrying DCR replaces stale unpaired client -> 201
        self.oauth.arm(label="retry-ai")
        st1, _, d1 = self._request("POST", "/register", body=reg_body, headers={"Content-Type": "application/json"})
        st2, _, d2 = self._request("POST", "/register", body=reg_body, headers={"Content-Type": "application/json"})
        self.assertEqual(st1, 201)
        self.assertEqual(st2, 201)
        self.assertNotEqual(json.loads(d1)["client_id"], json.loads(d2)["client_id"])

        # On a manual pairing window -> 400 "pairing window already used"
        http_events.clear()
        self.oauth.arm(label="manual-lock", manual=True)
        st3, _, _ = self._request("POST", "/register", body=reg_body, headers={"Content-Type": "application/json"})
        self.assertEqual(st3, 400)
        self.assertTrue(any(p == "/register" and s == 400 and "pairing window already used" in d for _, p, s, d in http_events))


if __name__ == "__main__":
    unittest.main()
