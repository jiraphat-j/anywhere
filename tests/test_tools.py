"""Tests for file metadata, search, shell execution, and permission modes."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

from anywhere.board import MarkdownBoard
from anywhere.config import Config
from anywhere.mcp import McpRuntime
from anywhere.tools.files import edit_file, list_dir, manage_file, read_file, write_file
from anywhere.tools.search import search_files
from anywhere.tools.shell import ProcessManager, truncate_head_tail
from anywhere.watcher import WorkspaceWatcher
from anywhere.workspace import Workspace


class TestTools(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "work"
        self.state = Path(self.tmp.name) / "state"
        self.root.mkdir()
        self.state.mkdir()
        self.ws = Workspace([self.root])
        self.watcher = WorkspaceWatcher(self.ws, poll_interval=1.0)
        self.processes = ProcessManager(self.ws, self.watcher)

    def tearDown(self) -> None:
        self.watcher.stop()
        self.processes.kill_all()
        self.tmp.cleanup()

    def test_file_lifecycle_metadata_and_conflict_guard(self) -> None:
        w = write_file(
            self.ws,
            self.watcher,
            path="notes.txt",
            content="line 1\nline 2\nline 3\n",
            actor="gemini-1",
        )
        short_sha = w["meta"]["sha256_short"]
        self.assertGreaterEqual(w["rev"], 1)

        r = read_file(self.ws, self.watcher, path="notes.txt", start_line=2, end_line=3)
        self.assertIn("modified:", r["text"])
        self.assertIn("by: gemini-1", r["text"])
        self.assertIn(f"sha256: {short_sha}", r["text"])
        self.assertIn("2: line 2", r["text"])
        self.assertNotIn("1: line 1", r["text"])

        # Edit with valid sha256
        ed = edit_file(
            self.ws,
            self.watcher,
            path="notes.txt",
            old_text="line 2",
            new_text="line TWO",
            actor="gemini-2",
            expected_sha256=short_sha,
        )
        self.assertIn("+1/-1 lines", ed["summary"])

        # Stale sha256 must fail safely
        with self.assertRaises(ValueError):
            write_file(
                self.ws,
                self.watcher,
                path="notes.txt",
                content="clobber",
                actor="gemini-1",
                expected_sha256=short_sha,
            )

        ls = list_dir(self.ws, self.watcher)
        self.assertIn("notes.txt", ls["text"])
        self.assertIn("by: gemini-2", ls["text"])

        mv = manage_file(self.ws, self.watcher, action="move", path="notes.txt", actor="gemini-2", destination="archive/notes.txt")
        self.assertIn("Moved notes.txt -> archive/notes.txt", mv["text"])
        self.assertTrue((self.root / "archive" / "notes.txt").exists())

        dl = manage_file(self.ws, self.watcher, action="delete", path="archive/notes.txt", actor="gemini-2")
        self.assertIn("Deleted archive/notes.txt", dl["text"])
        self.assertFalse((self.root / "archive" / "notes.txt").exists())

    def test_search_fallback_and_timestamps(self) -> None:
        write_file(self.ws, self.watcher, path="app.py", content="def hello():\n    return 'BUG_HERE'\n", actor="gemini-1")
        prev = os.environ.get("ANYWHERE_NO_RG")
        os.environ["ANYWHERE_NO_RG"] = "1"
        try:
            res = search_files(self.ws, self.watcher, query="BUG_HERE", glob="*.py")
        finally:
            if prev is None:
                os.environ.pop("ANYWHERE_NO_RG", None)
            else:
                os.environ["ANYWHERE_NO_RG"] = prev
        self.assertEqual(res["matches"], 1)
        self.assertIn("engine: python", res["text"])
        self.assertIn("app.py", res["text"])
        self.assertIn("modified:", res["text"])

    def test_exec_command_foreground_timeout_and_background(self) -> None:
        py = sys.executable
        cmd_shell = "cmd" if os.name == "nt" else None
        res = self.processes.exec_command(
            command=f'"{py}" -c "open(\'out.txt\', \'w\').write(\'hello\'); print(\'done\')"',
            actor="gemini-1",
            shell=cmd_shell,
        )
        self.assertEqual(res["exit_code"], 0)
        self.assertIn("done", res["text"])
        self.assertTrue((self.root / "out.txt").exists())

        # Timeout kills cleanly
        to_res = self.processes.exec_command(
            command=f'"{py}" -c "import time; time.sleep(10)"',
            timeout_seconds=1.0,
            actor="gemini-1",
            shell=cmd_shell,
        )
        self.assertTrue(to_res["timed_out"])

        # Background interactive process
        bg = self.processes.exec_command(
            command=f'"{py}" -u -c "import sys; print(\'READY\'); line=sys.stdin.readline().strip(); print(\'GOT:\' + line)"',
            background=True,
            actor="gemini-1",
            shell=cmd_shell,
        )
        sid = bg["session_id"]
        wr = self.processes.process_io(session_id=sid, action="write", input_text="ping\n", wait_seconds=3.0)
        self.assertIn("GOT:ping", wr["text"])

        # Truncation helper check
        big = "A" * 30000
        trimmed = truncate_head_tail(big, max_chars=1000)
        self.assertIn("truncated 29000 chars", trimmed)

    def test_permission_mode_gating(self) -> None:
        cfg = Config(roots=[self.root], mode="ro", state_dir=self.state, headless=True)
        board = MarkdownBoard(self.root / cfg.board_file, watcher=self.watcher)
        rt = McpRuntime(config=cfg, workspace=self.ws, watcher=self.watcher, board=board, processes=self.processes)

        _, list_resp = rt.handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, auth_actor="g1")
        ro_names = {t["name"] for t in list_resp["result"]["tools"]}
        self.assertEqual(
            ro_names,
            {
                "read_file",
                "list_dir",
                "search_files",
                "glob_files",
                "repo_map",
                "export_artifact",
                "plan_review",
                "workspace_changes",
                "agent_board",
                "operator_queue",
                "todo_list",
                "web_fetch",
            },
        )

        _, err_resp = rt.handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "write_file", "arguments": {"path": "x.txt", "content": "hi"}},
            },
            auth_actor="g1",
        )
        self.assertIn("error", err_resp)

        cfg.mode = "edit"
        _, edit_list = rt.handle_jsonrpc({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, auth_actor="g1")
        edit_names = {t["name"] for t in edit_list["result"]["tools"]}
        self.assertIn("write_file", edit_names)
        self.assertIn("apply_patch", edit_names)
        self.assertNotIn("exec_command", edit_names)

        cfg.mode = "full"
        _, full_list = rt.handle_jsonrpc({"jsonrpc": "2.0", "id": 4, "method": "tools/list"}, auth_actor="g1")
        full_names = {t["name"] for t in full_list["result"]["tools"]}
        self.assertIn("exec_command", full_names)


if __name__ == "__main__":
    unittest.main()
