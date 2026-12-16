"""End-to-end tests for real-time two-AI collaboration, file timestamps, and Markdown board."""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from anywhere.board import MarkdownBoard
from anywhere.config import Config
from anywhere.mcp import McpRuntime
from anywhere.server import AnywhereServer
from anywhere.tools.shell import ProcessManager
from anywhere.watcher import WorkspaceWatcher
from anywhere.workspace import Workspace


class TestMultiAiCollaboration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "work"
        self.state = Path(self.tmp.name) / "state"
        self.root.mkdir()
        self.state.mkdir()
        (self.root / "app.py").write_text("def add(a, b):\n    return a - b  # bug!\n", encoding="utf-8")
        (self.root / "notes.txt").write_text("Initial notes.\n", encoding="utf-8")

        self.cfg = Config(
            roots=[self.root],
            mode="full",
            host="127.0.0.1",
            port=0,
            bearer_token="test-collab-token-12345",
            state_dir=self.state,
            headless=True,
            poll_interval=5.0,
        )
        self.ws = Workspace([self.root])
        self.watcher = WorkspaceWatcher(self.ws, poll_interval=self.cfg.poll_interval)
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
        self.watcher.start()

    def tearDown(self) -> None:
        self.watcher.stop()
        self.processes.kill_all()
        self.server.stop()
        self.tmp.cleanup()

    def _call_tool(self, name: str, arguments: dict) -> str:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                }
            ).encode("utf-8")
            conn.request(
                "POST",
                "/mcp",
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer test-collab-token-12345",
                },
            )
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            payload = json.loads(resp.read().decode("utf-8"))
            self.assertFalse(payload["result"]["isError"], payload)
            return payload["result"]["content"][0]["text"]
        finally:
            conn.close()

    def test_two_ais_live_updates_and_markdown_board(self) -> None:
        # AI-1 fixes bug in app.py, runs python check, writes notes.txt, and posts to Markdown board.
        self._call_tool(
            "edit_file",
            {
                "agent": "gemini-1",
                "path": "app.py",
                "old_text": "return a - b  # bug!",
                "new_text": "return a + b",
            },
        )
        self._call_tool(
            "write_file",
            {
                "agent": "gemini-1",
                "path": "notes.txt",
                "content": "Fixed subtraction bug in app.py.\nVerified add(2, 3) == 5.\n",
            },
        )
        self._call_tool(
            "agent_board",
            {
                "agent": "gemini-1",
                "action": "post",
                "to": "gemini-2",
                "files": ["app.py", "notes.txt"],
                "message": "Fixed bug in app.py and logged summary in notes.txt.",
            },
        )

        # Verify .anywhere-board.md exists as human-readable Markdown and reloads cleanly.
        board_file = self.root / self.cfg.board_file
        self.assertTrue(board_file.exists())
        md_text = board_file.read_text(encoding="utf-8")
        self.assertIn("# Anywhere Agent Board", md_text)
        self.assertIn("from: `gemini-1` -> `gemini-2`", md_text)
        reloaded = MarkdownBoard(board_file)
        self.assertEqual(reloaded.latest_id, 1)

        # AI-2 calls list_dir and automatically receives live update footer about AI-1's edits & message.
        ai2_list = self._call_tool("list_dir", {"agent": "gemini-2"})
        self.assertIn("[Live updates since your last action", ai2_list)
        self.assertIn("app.py", ai2_list)
        self.assertIn("notes.txt", ai2_list)
        self.assertIn("MSG #1 from `gemini-1`", ai2_list)

        # AI-2 reads notes.txt and gets exact latest modified timestamp + actor + sha256.
        ai2_read = self._call_tool("read_file", {"agent": "gemini-2", "path": "notes.txt"})
        self.assertIn("modified:", ai2_read)
        self.assertIn("by: gemini-1", ai2_read)
        self.assertIn("Fixed subtraction bug in app.py.", ai2_read)

        # External / shell script modifies notes.txt; watcher captures it immediately.
        py = sys.executable
        py_prefix = "& " if self.processes.default_shell_name in {"pwsh", "powershell"} else ""
        self._call_tool(
            "exec_command",
            {
                "agent": "gemini-1",
                "command": f'{py_prefix}"{py}" -c "open(\'notes.txt\', \'a\').write(\'External test pass.\\n\')"',
            },
        )
        changes = self._call_tool("workspace_changes", {"agent": "gemini-2", "path_glob": "*.txt"})
        self.assertIn("MODIFIED `notes.txt`", changes)
        self.assertIn("by: gemini-1:exec", changes)

    def test_long_poll_wakes_on_change_and_board_post(self) -> None:
        base_rev = self.watcher.rev

        def _mutate_later() -> None:
            time.sleep(0.15)
            (self.root / "later.txt").write_text("arrived!\n", encoding="utf-8")
            self.watcher.scan_once(actor="external-editor")
            self.board.post(sender="gemini-1", message="later.txt is ready", to="gemini-2")

        t = threading.Thread(target=_mutate_later, daemon=True)
        t.start()

        changes_text = self._call_tool(
            "workspace_changes",
            {"agent": "gemini-2", "since_rev": base_rev, "wait_seconds": 3.0},
        )
        self.assertIn("CREATED `later.txt`", changes_text)

        board_text = self._call_tool(
            "agent_board",
            {"agent": "gemini-2", "action": "read", "since_id": 0, "wait_seconds": 3.0},
        )
        self.assertIn("later.txt is ready", board_text)
        t.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
