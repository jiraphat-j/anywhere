"""Tests for opt-in elevated sudo execution, in-memory password handling, and redaction."""

from __future__ import annotations

import http.client
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from anywhere.board import MarkdownBoard
from anywhere.cli import _configure_sudo_interactive, _handle_slash_command, parse_config
from anywhere.config import Config
from anywhere.control import ADMIN_HEADER
from anywhere.mcp import McpRuntime
from anywhere.queue import OperatorQueue
from anywhere.server import AnywhereServer
from anywhere.tools.shell import ProcessManager, validate_sudo_password
from anywhere.watcher import WorkspaceWatcher
from anywhere.workspace import Workspace


class TestOptInSudoExecution(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "work"
        self.state = Path(self.tmp.name) / "state"
        self.root.mkdir()
        self.state.mkdir()

        self.cfg = Config(roots=[self.root], mode="full", state_dir=self.state, headless=True)
        self.ws = Workspace([self.root])
        self.watcher = WorkspaceWatcher(self.ws, poll_interval=5.0)
        self.board = MarkdownBoard(self.root / self.cfg.board_file, watcher=self.watcher)
        self.queue = OperatorQueue(self.state / "queue.json")
        self.processes = ProcessManager(
            self.ws,
            self.watcher,
            default_shell=self.cfg.shell,
            headless=self.cfg.headless,
        )
        self.runtime = McpRuntime(
            config=self.cfg,
            workspace=self.ws,
            watcher=self.watcher,
            board=self.board,
            processes=self.processes,
            queue=self.queue,
        )

    def tearDown(self) -> None:
        self.watcher.stop()
        self.processes.kill_all()
        self.tmp.cleanup()

    def _call_mcp(self, name: str, arguments: dict) -> dict:
        _, resp = self.runtime.handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            auth_actor="gemini-sudo-test",
        )
        assert resp is not None
        return resp

    def test_config_and_cli_allow_sudo_defaults_and_flag(self) -> None:
        cfg_default = Config.from_env({})
        self.assertFalse(cfg_default.allow_sudo)

        cfg_env = Config.from_env({"ANYWHERE_ALLOW_SUDO": "1"})
        self.assertTrue(cfg_env.allow_sudo)

        _, parsed = parse_config([str(self.root), "--allow-sudo"])
        self.assertTrue(parsed.allow_sudo)

    def test_sudo_rejected_when_disabled_or_in_restricted_mode_or_on_windows(self) -> None:
        # Disabled by default -> PermissionError returned cleanly via MCP isError
        resp = self._call_mcp("exec_command", {"command": "id", "sudo": True})
        self.assertTrue(resp["result"]["isError"])
        self.assertIn("Elevated sudo execution is disabled", resp["result"]["content"][0]["text"])

        # Enabled, but mode=ro disables exec_command completely
        self.cfg.allow_sudo = True
        self.cfg.mode = "ro"
        resp_ro = self._call_mcp("exec_command", {"command": "id", "sudo": True})
        self.assertIn("error", resp_ro)
        self.assertIn("disabled in 'ro' mode", resp_ro["error"]["message"])

        # Windows rejects sudo=true cleanly
        self.cfg.mode = "full"
        with mock.patch("anywhere.tools.shell._is_windows", return_value=True):
            with self.assertRaises(ValueError) as ctx:
                self.processes.exec_command(command="whoami", shell="cmd", sudo=True, allow_sudo=True)
        self.assertIn("only supported on Linux and macOS", str(ctx.exception))

    def test_posix_sudo_uses_stdin_never_env_redacts_secret_and_logs_activity(self) -> None:
        activity_log: list[tuple[str, str, str, bool]] = []
        self.runtime._on_activity = lambda actor, tool, summary, err: activity_log.append(
            (actor, tool, summary, err)
        )

        self.cfg.allow_sudo = True
        secret_pw = "K@liVM-S3cret!"
        self.processes.set_sudo_password(secret_pw)
        self.assertEqual(self.processes.sudo_mode, "password")

        captured: dict = {}

        class _FakeProc:
            returncode = 0
            pid = 4242

            def communicate(self, input=None, timeout=None):
                captured["stdin"] = input
                # Simulate noisy output that accidentally echoes the password; it must be redacted.
                return (f"uid=0(root) echo={secret_pw} ok\n".encode("utf-8"), b"")

        def fake_popen(args, **kwargs):
            captured["args"] = list(args)
            captured["env"] = dict(kwargs.get("env") or {})
            return _FakeProc()

        with mock.patch("anywhere.tools.shell._is_windows", return_value=False), mock.patch(
            "anywhere.tools.shell.sys.platform", "linux"
        ), mock.patch("anywhere.tools.shell.os.geteuid", create=True, return_value=1000), mock.patch(
            "anywhere.tools.shell.shutil.which",
            side_effect=lambda name: {
                "bash": "/bin/bash",
                "sudo": "/usr/bin/sudo",
                "env": "/usr/bin/env",
            }.get(name),
        ), mock.patch("anywhere.tools.shell.subprocess.Popen", side_effect=fake_popen):
            resp = self._call_mcp(
                "exec_command",
                {"command": "apt-get update && apt-get install -y nmap", "shell": "bash", "sudo": True},
            )

        self.assertFalse(resp["result"]["isError"], resp)
        text = resp["result"]["content"][0]["text"]
        self.assertIn("sudo=true", text)
        self.assertIn("uid=0(root)", text)
        self.assertIn("[REDACTED]", text)
        self.assertNotIn(secret_pw, text)

        # Password delivered strictly on stdin, never in argv or child env
        self.assertEqual(captured["stdin"], (secret_pw + "\n").encode("utf-8"))
        self.assertNotIn(secret_pw, " ".join(captured["args"]))
        self.assertEqual(captured["args"][:5], ["/usr/bin/sudo", "-S", "-k", "-p", ""])
        self.assertIn("DEBIAN_FRONTEND=noninteractive", captured["args"])
        self.assertNotIn(secret_pw, " ".join(captured["env"].values()))

        # Terminal audit log visibly tags root execution
        self.assertEqual(len(activity_log), 1)
        self.assertTrue(activity_log[0][2].startswith("SUDO: "))

        # clear_sudo wipes in-memory secret and refuses subsequent sudo=true calls
        with mock.patch("anywhere.tools.shell._is_windows", return_value=False), mock.patch(
            "anywhere.tools.shell.shutil.which", return_value="/usr/bin/sudo"
        ), mock.patch("anywhere.tools.shell.subprocess.run"):
            self.processes.clear_sudo()
        self.assertEqual(self.processes.sudo_mode, "off")
        with mock.patch("anywhere.tools.shell._is_windows", return_value=False), mock.patch(
            "anywhere.tools.shell.shutil.which", return_value="/bin/bash"
        ):
            resp_after_clear = self._call_mcp("exec_command", {"command": "id", "shell": "bash", "sudo": True})
        self.assertTrue(resp_after_clear["result"]["isError"])
        self.assertIn("not armed", resp_after_clear["result"]["content"][0]["text"])

    def test_smart_retry_hint_when_allow_sudo_enabled_without_sudo_flag(self) -> None:
        self.cfg.allow_sudo = True
        self.processes.set_sudo_passwordless(is_root=False)

        class _FakeProc:
            returncode = 1
            pid = 4343

            def communicate(self, input=None, timeout=None):
                return (b"sudo: a password is required\n", b"")

        with mock.patch("anywhere.tools.shell._is_windows", return_value=False), mock.patch(
            "anywhere.tools.shell.sys.platform", "linux"
        ), mock.patch("anywhere.tools.shell.shutil.which", return_value="/bin/bash"), mock.patch(
            "anywhere.tools.shell.subprocess.Popen", return_value=_FakeProc()
        ):
            res = self.processes.exec_command(
                command="sudo apt-get install -y nmap",
                shell="bash",
                sudo=False,
                allow_sudo=True,
            )

        self.assertIn("retry exec_command with sudo=true", res["text"])

    def test_initialize_instructions_admin_status_and_slash_sudo(self) -> None:
        # Off by default
        _, init_off = self.runtime.handle_jsonrpc(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            auth_actor="gemini-1",
        )
        self.assertNotIn("Elevated sudo is ENABLED", init_off["result"]["instructions"])

        # Interactive /sudo on with mocked validation + getpass
        with mock.patch("anywhere.cli.os.name", "posix"), mock.patch(
            "anywhere.cli.sys.stdin.isatty", return_value=True
        ), mock.patch(
            "anywhere.cli.validate_sudo_password", side_effect=[(False, "password required"), (True, "verified")]
        ), mock.patch("anywhere.cli.getpass.getpass", return_value="vm-pass"):
            keep = _handle_slash_command(
                "/sudo on",
                cfg=self.cfg,
                oauth=None,
                watcher=self.watcher,
                board=self.board,
                queue=self.queue,
                processes=self.processes,
            )
        self.assertTrue(keep)
        self.assertTrue(self.cfg.allow_sudo)
        self.assertEqual(self.processes.sudo_mode, "password")

        _, init_on = self.runtime.handle_jsonrpc(
            {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            auth_actor="gemini-1",
        )
        self.assertIn("Elevated sudo is ENABLED", init_on["result"]["instructions"])

        # /_admin/status reports allow_sudo boolean and never leaks secret
        server = AnywhereServer(config=self.cfg, runtime=self.runtime, oauth=None)
        port = server.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("GET", "/_admin/status", headers={ADMIN_HEADER: server.admin_token})
                resp = conn.getresponse()
                raw = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                data = json.loads(raw)
                self.assertTrue(data["allow_sudo"])
                self.assertNotIn("vm-pass", raw)
            finally:
                conn.close()
        finally:
            server.stop()

        # /sudo off wipes secret
        with mock.patch("anywhere.tools.shell._is_windows", return_value=True):
            _handle_slash_command(
                "/sudo off",
                cfg=self.cfg,
                oauth=None,
                watcher=self.watcher,
                board=self.board,
                queue=self.queue,
                processes=self.processes,
            )
        self.assertFalse(self.cfg.allow_sudo)
        self.assertEqual(self.processes.sudo_mode, "off")

        # Validate headless rejection when passwordless sudo is unavailable
        with mock.patch("anywhere.cli.os.name", "posix"), mock.patch(
            "anywhere.cli.validate_sudo_password", return_value=(False, "password required")
        ):
            self.assertFalse(_configure_sudo_interactive(self.processes, headless=True))

        # Windows validate_sudo_password returns False cleanly
        with mock.patch("anywhere.tools.shell._is_windows", return_value=True):
            ok, msg = validate_sudo_password("pw")
        self.assertFalse(ok)
        self.assertIn("Linux and macOS", msg)


if __name__ == "__main__":
    unittest.main()
