"""Tests for Windows support, multi-shell execution, and OpenCode-style agent tools."""

from __future__ import annotations

import os
import platform
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from anywhere.board import MarkdownBoard
from anywhere.cli import parse_config
from anywhere.config import Config
from anywhere.fsutil import atomic_replace
from anywhere.mcp import McpRuntime
from anywhere.server import AnywhereServer
from anywhere.tools.shell import ProcessManager, _find_git_bash
from anywhere.tools.todo import TodoStore
from anywhere.tools.web import _extract_html_text, _validate_public_url
from anywhere.tunnel import _find_binary
from anywhere.watcher import WorkspaceWatcher
from anywhere.workspace import Workspace


class TestWindowsAndOpenCodeTools(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "work"
        self.state = Path(self.tmp.name) / "state"
        self.root.mkdir()
        self.state.mkdir()

        self.cfg = Config(roots=[self.root], mode="full", state_dir=self.state, headless=True)
        self.ws = Workspace([self.root])
        self.watcher = WorkspaceWatcher(self.ws, poll_interval=1.0)
        self.board = MarkdownBoard(self.root / self.cfg.board_file, watcher=self.watcher)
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
        )

    def tearDown(self) -> None:
        self.watcher.stop()
        self.processes.kill_all()
        self.tmp.cleanup()

    def _call(self, name: str, arguments: dict) -> str:
        _, resp = self.runtime.handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            auth_actor="gemini-win",
        )
        assert resp is not None
        self.assertNotIn("error", resp, resp)
        self.assertFalse(resp["result"]["isError"], resp)
        return resp["result"]["content"][0]["text"]

    def test_atomic_replace_retries_on_windows_permission_error(self) -> None:
        src = self.root / "src.tmp"
        dst = self.root / "dst.txt"
        src.write_text("new-data", encoding="utf-8")
        dst.write_text("old-data", encoding="utf-8")

        real_replace = os.replace
        calls = {"count": 0}

        def flaky_replace(a: Path, b: Path) -> None:
            calls["count"] += 1
            if calls["count"] < 3:
                raise PermissionError(32, "Sharing violation")
            real_replace(a, b)

        with mock.patch("anywhere.fsutil.os.name", "nt"), mock.patch("anywhere.fsutil.os.replace", side_effect=flaky_replace):
            atomic_replace(src, dst, retries=4, base_delay=0.001)

        self.assertEqual(calls["count"], 3)
        self.assertEqual(dst.read_text(encoding="utf-8"), "new-data")

        # Persistent PermissionError propagates after exhausting retries.
        src2 = self.root / "src2.tmp"
        src2.write_text("x", encoding="utf-8")
        with mock.patch("anywhere.fsutil.os.name", "nt"), mock.patch(
            "anywhere.fsutil.os.replace", side_effect=PermissionError(5, "Locked")
        ):
            with self.assertRaises(PermissionError):
                atomic_replace(src2, dst, retries=2, base_delay=0.001)

    def test_shell_config_validation_and_parsing(self) -> None:
        cfg = Config.from_env({"ANYWHERE_SHELL": "powershell"})
        self.assertEqual(cfg.shell, "powershell")

        _, parsed = parse_config([str(self.root), "--shell", "bash"])
        self.assertEqual(parsed.shell, "bash")

        with self.assertRaises(ValueError):
            Config.from_env({"ANYWHERE_SHELL": "invalid_shell"})

    def test_initialize_instructions_and_admin_status_include_host_info(self) -> None:
        _, init_resp = self.runtime.handle_jsonrpc(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            auth_actor="gemini-win",
        )
        instructions = init_resp["result"]["instructions"]
        self.assertIn(f"Host OS: {platform.system()}", instructions)
        self.assertIn(f"Default shell: {self.processes.default_shell_name}", instructions)
        self.assertIn("apply_patch", instructions)
        self.assertIn("glob_files", instructions)

        server = AnywhereServer(config=self.cfg, runtime=self.runtime, oauth=None)
        port = server.start()
        try:
            import http.client
            import json
            from anywhere.control import ADMIN_HEADER

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("GET", "/_admin/status", headers={ADMIN_HEADER: server.admin_token})
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(data["platform"], platform.system())
                self.assertEqual(data["shell"], self.processes.default_shell_name)
                self.assertIsInstance(data["available_shells"], list)
            finally:
                conn.close()
        finally:
            server.stop()

    def test_opencode_agent_lifecycle_glob_patch_todo_and_multishell(self) -> None:
        # 1. Write initial files (with staggered mtimes to verify newest-first globbing).
        self._call("write_file", {"path": "src/older.py", "content": "x = 1\n"})
        time.sleep(0.03)
        self._call(
            "write_file",
            {
                "path": "src/calc.py",
                "content": "def calc(a, b):\n    return a - b\n",
            },
        )

        # 2. glob_files matches **/*.py newest-first.
        glob_out = self._call("glob_files", {"pattern": "**/*.py"})
        self.assertIn("showing 2/2 file(s)", glob_out)
        self.assertLess(glob_out.index("src/calc.py"), glob_out.index("src/older.py"))

        # 3. apply_patch: add + update + move + delete in one patch.
        patch_text = "\n".join(
            [
                "*** Begin Patch",
                "*** Add File: tests_tmp/check.txt",
                "+alpha",
                "+beta",
                "*** Update File: src/calc.py",
                "@@",
                " def calc(a, b):",
                "-    return a - b",
                "+    return a + b",
                "*** Delete File: src/older.py",
                "*** End Patch",
            ]
        )
        patch_out = self._call("apply_patch", {"patch_text": patch_text})
        self.assertIn("Applied patch to 3 file(s)", patch_out)
        self.assertIn("A tests_tmp/check.txt", patch_out)
        self.assertIn("M src/calc.py", patch_out)
        self.assertIn("D src/older.py", patch_out)
        self.assertFalse((self.root / "src" / "older.py").exists())
        self.assertIn("return a + b", (self.root / "src" / "calc.py").read_text(encoding="utf-8"))

        # Move via apply_patch
        move_patch = "\n".join(
            [
                "*** Begin Patch",
                "*** Update File: tests_tmp/check.txt",
                "*** Move to: tests_tmp/check_moved.txt",
                "@@",
                " alpha",
                "-beta",
                "+gamma",
                "*** End Patch",
            ]
        )
        move_out = self._call("apply_patch", {"patch_text": move_patch})
        self.assertIn("R tests_tmp/check.txt -> tests_tmp/check_moved.txt", move_out)
        self.assertFalse((self.root / "tests_tmp" / "check.txt").exists())
        self.assertEqual((self.root / "tests_tmp" / "check_moved.txt").read_text(encoding="utf-8"), "alpha\ngamma\n")

        # 4. todo_list write & reload persistence.
        todo_write = self._call(
            "todo_list",
            {
                "action": "write",
                "todos": [
                    {"id": "1", "content": "Fix calc", "status": "completed", "priority": "high"},
                    {"id": "2", "content": "Verify shells", "status": "in_progress", "priority": "medium"},
                ],
            },
        )
        self.assertIn("completed=1", todo_write)
        self.assertIn("[x] (1) [high] Fix calc", todo_write)

        reloaded_todos = TodoStore(self.state / "todos.json").read()
        self.assertEqual(len(reloaded_todos), 2)
        self.assertEqual(reloaded_todos[1]["status"], "in_progress")

        # 5. Multi-shell execution: PowerShell + Linux bash + cmd.
        if shutil.which("powershell") or shutil.which("pwsh"):
            ps_shell = "pwsh" if shutil.which("pwsh") else "powershell"
            ps_out = self._call(
                "exec_command",
                {"shell": ps_shell, "command": "Write-Output \"PS_OK:$($PSVersionTable.PSVersion.Major)\""},
            )
            self.assertIn(f"shell={ps_shell}", ps_out)
            self.assertIn("PS_OK:", ps_out)

        if (os.name == "nt" and _find_git_bash()) or (os.name != "nt" and shutil.which("bash")):
            bash_out = self._call(
                "exec_command",
                {"shell": "bash", "command": "uname -s >/dev/null && grep -n 'return a + b' src/calc.py"},
            )
            self.assertIn("shell=bash", bash_out)
            self.assertIn("2:    return a + b", bash_out)

        if os.name == "nt":
            cmd_out = self._call("exec_command", {"shell": "cmd", "command": "echo CMD_OK"})
            self.assertIn("shell=cmd", cmd_out)
            self.assertIn("CMD_OK", cmd_out)

            # PYTHONUTF8 / PYTHONIOENCODING injected on Windows.
            utf8_out = self._call(
                "exec_command",
                {
                    "shell": "cmd",
                    "command": f'"{os.sys.executable}" -c "import os; print(os.environ.get(\'PYTHONUTF8\'), os.environ.get(\'PYTHONIOENCODING\'))"',
                },
            )
            self.assertIn("1 utf-8", utf8_out)

        # 6. manage_file delete cleans up.
        del_out = self._call("manage_file", {"action": "delete", "path": "tests_tmp/check_moved.txt"})
        self.assertIn("Deleted tests_tmp/check_moved.txt", del_out)

    def test_web_fetch_ssrf_blocking_and_html_extraction(self) -> None:
        blocked_urls = (
            "http://127.0.0.1:8787/health",
            "http://localhost/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/secret",
            "file:///etc/passwd",
            "https://user:pass@example.com/",
        )
        for bad in blocked_urls:
            with self.assertRaises(ValueError, msg=f"Expected SSRF rejection for {bad}"):
                _validate_public_url(bad)

        html_sample = (
            "<html><head><title>Docs</title><style>body{color:red}</style></head>"
            "<body><h1>Hello</h1><script>alert(1)</script><p>Line &amp; text</p></body></html>"
        )
        extracted = _extract_html_text(html_sample)
        self.assertIn("Hello", extracted)
        self.assertIn("Line & text", extracted)
        self.assertNotIn("alert(1)", extracted)
        self.assertNotIn("color:red", extracted)

    def test_tunnel_binary_windows_fallback_discovery(self) -> None:
        fake_bin = self.root / "cloudflared.exe"
        fake_bin.write_text("", encoding="utf-8")
        with mock.patch("anywhere.tunnel.shutil.which", return_value=None), mock.patch(
            "anywhere.tunnel.os.name", "nt"
        ):
            self.assertEqual(_find_binary("cloudflared", (str(fake_bin),)), str(fake_bin))


if __name__ == "__main__":
    unittest.main()
