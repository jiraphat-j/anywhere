"""Tests for real-time operator steer injection, task queue, and CLI controls."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

from anywhere.board import MarkdownBoard
from anywhere.cli import _handle_slash_command, main
from anywhere.config import Config
from anywhere.control import remove_runtime_info, write_runtime_info
from anywhere.mcp import McpRuntime
from anywhere.queue import OperatorQueue
from anywhere.server import AnywhereServer
from anywhere.tools.shell import ProcessManager
from anywhere.watcher import WorkspaceWatcher
from anywhere.workspace import Workspace


class TestOperatorSteerAndQueue(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "work"
        self.state = Path(self.tmp.name) / "state"
        self.root.mkdir()
        self.state.mkdir()
        (self.root / "app.py").write_text("print('ok')\n", encoding="utf-8")

        self.cfg = Config(
            roots=[self.root],
            mode="full",
            host="127.0.0.1",
            port=0,
            state_dir=self.state,
            headless=True,
        )
        self.ws = Workspace([self.root])
        self.watcher = WorkspaceWatcher(self.ws, poll_interval=5.0)
        self.board = MarkdownBoard(self.root / self.cfg.board_file, watcher=self.watcher)
        self.queue = OperatorQueue(self.state / "queue.json")
        self.processes = ProcessManager(self.ws, self.watcher, default_shell=self.cfg.shell, headless=True)
        self.runtime = McpRuntime(
            config=self.cfg,
            workspace=self.ws,
            watcher=self.watcher,
            board=self.board,
            processes=self.processes,
            queue=self.queue,
        )
        self.server = AnywhereServer(config=self.cfg, runtime=self.runtime, oauth=None)
        self.port = self.server.start()
        write_runtime_info(
            self.state,
            host=self.cfg.host,
            port=self.port,
            admin_token=self.server.admin_token,
            issuer=None,
            workspace=self.root,
        )

    def tearDown(self) -> None:
        remove_runtime_info(self.state, expected_pid=os.getpid())
        self.watcher.stop()
        self.processes.kill_all()
        self.server.stop()
        self.tmp.cleanup()

    def _call_mcp(self, tool_name: str, arguments: dict, *, actor: str = "gemini-1") -> str:
        args = dict(arguments)
        args.setdefault("agent", actor)
        _, resp = self.runtime.handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": args},
            },
            auth_actor=actor,
        )
        assert resp is not None
        self.assertNotIn("error", resp, resp)
        self.assertFalse(resp["result"]["isError"], resp)
        return resp["result"]["content"][0]["text"]

    def _run_ctl(self, *ctl_args: str) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main(["ctl", "--state-dir", str(self.state), *ctl_args])
        return rc, out.getvalue(), err.getvalue()

    def test_real_time_steer_injection_untruncated_and_once_per_agent(self) -> None:
        long_steer = "STOP editing auth.py and switch to adding unit tests first! " + ("X" * 260)
        self.queue.add(kind="steer", message=long_steer, to="all", sender="human")
        self.queue.add(kind="steer", message="Only gemini-2 should see this", to="gemini-2", sender="human")

        # AI-1 gets the broadcast steer at the very top of its tool response, untruncated.
        r1 = self._call_mcp("read_file", {"path": "app.py"}, actor="gemini-1")
        self.assertTrue(r1.startswith("=== [LIVE OPERATOR STEER — APPLY IMMEDIATELY] ==="))
        self.assertIn(long_steer, r1)
        self.assertNotIn("Only gemini-2 should see this", r1)

        # AI-1's subsequent tool call does not re-inject already-delivered steer.
        r1_next = self._call_mcp("list_dir", {}, actor="gemini-1")
        self.assertNotIn("LIVE OPERATOR STEER", r1_next)

        # AI-2 receives both the broadcast steer and its targeted steer once.
        r2 = self._call_mcp("list_dir", {}, actor="gemini-2")
        self.assertIn(long_steer, r2)
        self.assertIn("Only gemini-2 should see this", r2)

    def test_queue_claim_ack_persistence_and_long_poll(self) -> None:
        q1 = self.queue.add(kind="queue", message="First queued task", to="all")
        q2 = self.queue.add(kind="queue", message="Second queued task", to="all")

        # Normal tool response shows pending queue footer.
        ls_out = self._call_mcp("list_dir", {}, actor="gemini-1")
        self.assertIn("[OPERATOR QUEUE: 2 pending follow-up(s)]", ls_out)
        self.assertIn("First queued task", ls_out)

        # AI-1 claims #1; AI-2 claims #2 (no double-claiming).
        c1 = self._call_mcp("operator_queue", {"action": "next"}, actor="gemini-1")
        self.assertIn(f"CLAIMED #{q1.id}", c1)
        self.assertIn("First queued task", c1)

        c2 = self._call_mcp("operator_queue", {"action": "next"}, actor="gemini-2")
        self.assertIn(f"CLAIMED #{q2.id}", c2)
        self.assertIn("Second queued task", c2)

        # AI-1 acks #1 with a note, and persistence reloads cleanly.
        ack_out = self._call_mcp("operator_queue", {"action": "ack", "id": q1.id, "note": "done"}, actor="gemini-1")
        self.assertIn(f"Acknowledged #{q1.id}", ack_out)

        reloaded = OperatorQueue(self.state / "queue.json")
        done_items = [i for i in reloaded.list_items(include_done=True) if i.id == q1.id]
        self.assertEqual(len(done_items), 1)
        self.assertEqual(done_items[0].status, "done")
        self.assertEqual(done_items[0].note, "done")
        self.assertEqual(done_items[0].claimed_by, "gemini-1")

        # Long-polling wakes immediately when human adds a new queued item.
        def _push_later() -> None:
            time.sleep(0.15)
            self.queue.add(kind="queue", message="Arrived while waiting", to="gemini-1")

        t = threading.Thread(target=_push_later, daemon=True)
        t.start()
        polled = self._call_mcp("operator_queue", {"action": "next", "wait_seconds": 3.0}, actor="gemini-1")
        self.assertIn("Arrived while waiting", polled)
        t.join(timeout=2)

    def test_ctl_steer_queue_cancel_and_clear(self) -> None:
        rc, out, _ = self._run_ctl("steer", "--to", "gemini-1", "Check", "error", "handling")
        self.assertEqual(rc, 0)
        self.assertIn("Steer #1 armed for gemini-1", out)

        rc, out, _ = self._run_ctl("queue", "Add", "unit", "tests")
        self.assertEqual(rc, 0)
        self.assertIn("Queued #2", out)

        rc, out, _ = self._run_ctl("queue", "Run", "linter")
        self.assertEqual(rc, 0)
        self.assertIn("Queued #3", out)

        rc, out, _ = self._run_ctl("status", "--json")
        self.assertEqual(rc, 0)
        status = json.loads(out)
        self.assertEqual(status["queue_counts"]["pending_steers"], 1)
        self.assertEqual(status["queue_counts"]["pending_queue"], 2)

        # Cancel #2, verify #3 is next claimed.
        rc, out, _ = self._run_ctl("queue", "--cancel", "2")
        self.assertEqual(rc, 0)
        self.assertIn("Cancelled #2", out)

        rc, out, _ = self._run_ctl("queue", "--list", "--json")
        self.assertEqual(rc, 0)
        items = json.loads(out)["items"]
        self.assertEqual([i["id"] for i in items], [1, 3])

        # Clear remaining pending items.
        rc, out, _ = self._run_ctl("queue", "--clear")
        self.assertEqual(rc, 0)
        self.assertIn("Cancelled 2 pending", out)

    def test_interactive_slash_commands_with_apostrophes_and_targets(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertTrue(
                _handle_slash_command(
                    "/steer @gemini-1 Don't touch config.py yet!",
                    cfg=self.cfg,
                    oauth=None,
                    watcher=self.watcher,
                    board=self.board,
                    queue=self.queue,
                )
            )
            self.assertTrue(
                _handle_slash_command(
                    "/queue Follow up with Alice's PR review",
                    cfg=self.cfg,
                    oauth=None,
                    watcher=self.watcher,
                    board=self.board,
                    queue=self.queue,
                )
            )
            self.assertTrue(
                _handle_slash_command(
                    "/queue list",
                    cfg=self.cfg,
                    oauth=None,
                    watcher=self.watcher,
                    board=self.board,
                    queue=self.queue,
                )
            )
            self.assertTrue(
                _handle_slash_command(
                    "/queue cancel 1",
                    cfg=self.cfg,
                    oauth=None,
                    watcher=self.watcher,
                    board=self.board,
                    queue=self.queue,
                )
            )
            self.assertTrue(
                _handle_slash_command(
                    "/queue clear",
                    cfg=self.cfg,
                    oauth=None,
                    watcher=self.watcher,
                    board=self.board,
                    queue=self.queue,
                )
            )
        output = buf.getvalue()
        self.assertIn("Steer #1 armed for gemini-1", output)
        self.assertIn("Queued #2 for all", output)
        self.assertIn("Don't touch config.py yet!", output)
        self.assertIn("Cancelled #1", output)
        self.assertIn("Cancelled 1 pending", output)


if __name__ == "__main__":
    unittest.main()
