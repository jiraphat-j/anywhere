"""Tests for Anywhere v0.2.0: multi-provider OAuth, Planner/Worker orchestrator, tools, and hybrid worker runner."""

from __future__ import annotations

import base64
import hashlib
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from anywhere.board import MarkdownBoard
from anywhere.config import Config, default_oauth_path
from anywhere.control import write_runtime_info
from anywhere.mcp import McpRuntime
from anywhere.oauth import OAuthStore, is_valid_ai_callback, migrate_legacy_oauth_store
from anywhere.orchestrator import PlanOrchestrator
from anywhere.queue import OperatorQueue
from anywhere.server import AnywhereServer
from anywhere.tools.orchestrator_tools import export_artifact, repo_map, run_python, write_binary
from anywhere.tools.shell import ProcessManager
from anywhere.watcher import WorkspaceWatcher
from anywhere.worker_runner import run_worker_loop
from anywhere.workspace import Workspace


def _setup_runtime(
    ws_dir: Path,
    state_dir: Path,
    *,
    mode: str = "full",
    planner_edit: bool = False,
    require_approval: bool = False,
) -> tuple[Config, Workspace, WorkspaceWatcher, ProcessManager, PlanOrchestrator, McpRuntime]:
    cfg = Config(
        roots=[ws_dir],
        mode=mode,  # type: ignore[arg-type]
        state_dir=state_dir,
        headless=True,
        planner_edit=planner_edit,
        require_approval=require_approval,
    )
    ws = Workspace(cfg.roots)
    watcher = WorkspaceWatcher(ws, poll_interval=5.0)
    board = MarkdownBoard(ws.primary_root / cfg.board_file, watcher=watcher)
    queue = OperatorQueue(state_dir / "queue.json")
    orch = PlanOrchestrator(state_dir / "plan.json", ws, require_approval=require_approval)
    processes = ProcessManager(ws, watcher, headless=True)
    rt = McpRuntime(
        config=cfg,
        workspace=ws,
        watcher=watcher,
        board=board,
        processes=processes,
        queue=queue,
        orchestrator=orch,
    )
    return cfg, ws, watcher, processes, orch, rt


def _rpc(rt: McpRuntime, actor: str, tool: str, args: dict | None = None) -> dict:
    _, resp = rt.handle_jsonrpc(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args or {}}},
        auth_actor=actor,
    )
    assert resp is not None
    return resp


class TestOrchestratorAndWorker(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_multi_provider_oauth_shared_path_migration_and_grace(self) -> None:
        self.assertTrue(is_valid_ai_callback("https://chatgpt.com/connector_platform_oauth_redirect"))
        self.assertTrue(is_valid_ai_callback("https://chatgpt.com/connector/oauth/abc123"))
        self.assertTrue(is_valid_ai_callback("https://oauth-redirect.googleusercontent.com/r/gemini"))
        self.assertTrue(is_valid_ai_callback("https://claude.ai/api/mcp/auth_callback"))
        self.assertTrue(is_valid_ai_callback("https://custom.ai.example/cb", extra_hosts=("custom.ai.example",)))
        self.assertFalse(is_valid_ai_callback("https://evil.example/cb"))

        issuer = "https://node.tail0000.ts.net"
        fake_home = self.base / "home"
        state_a = fake_home / ".anywhere" / "hash_a"
        state_b = fake_home / ".anywhere" / "hash_b"
        state_a.mkdir(parents=True)
        state_b.mkdir(parents=True)

        p_a = default_oauth_path(issuer, state_dir=state_a, isolate=False, home_dir=fake_home)
        p_b = default_oauth_path(issuer, state_dir=state_b, isolate=False, home_dir=fake_home)
        self.assertEqual(p_a, p_b)
        self.assertEqual(default_oauth_path(issuer, state_dir=state_b, isolate=True, home_dir=fake_home), state_b / "oauth.json")

        legacy = OAuthStore(state_a / "oauth.json", issuer)
        pin = legacy.arm(label="ai-1")
        reg = legacy.register(redirects=["https://chatgpt.com/connector_platform_oauth_redirect"], auth_method="none")
        verifier = "orchestrator-pkce-verifier-minimum-43-characters"
        chal = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        code = legacy.authorize(
            client_id=reg["client_id"],
            redirect_uri="https://chatgpt.com/connector_platform_oauth_redirect",
            code_challenge=chal,
            code_challenge_method="S256",
            state="st1",
            resource=f"{issuer}/mcp",
            pin=pin["pin"],
        )
        t1 = legacy.exchange(
            client_id=reg["client_id"],
            client_secret="",
            auth_method="none",
            code=code,
            code_verifier=verifier,
            redirect_uri="https://chatgpt.com/connector_platform_oauth_redirect",
            resource=f"{issuer}/mcp",
        )

        self.assertEqual(migrate_legacy_oauth_store(p_b, issuer, search_roots=[fake_home / ".anywhere"]), 1)
        shared = OAuthStore(p_b, issuer)
        self.assertTrue(shared.has_paired_clients())

        t2 = shared.refresh(client_id=reg["client_id"], client_secret="", auth_method="none", refresh_token=t1["refresh_token"])
        t3 = shared.refresh(client_id=reg["client_id"], client_secret="", auth_method="none", refresh_token=t1["refresh_token"])
        self.assertNotEqual(t2["access_token"], t3["access_token"])
        self.assertIsNotNone(shared.verify_access_token(t2["access_token"]))
        self.assertIsNotNone(shared.verify_access_token(t3["access_token"]))

    def test_planner_read_only_default_override_and_general_compat(self) -> None:
        ws_dir = self.base / "ws_roles"
        state_dir = self.base / "st_roles"
        ws_dir.mkdir()
        state_dir.mkdir()
        cfg, _, watcher, processes, orch, rt = _setup_runtime(ws_dir, state_dir)
        try:
            orch.set_role("planner-1", "planner", by="human")
            orch.set_role("rev-1", "reviewer", by="human")

            # Planner cannot edit or exec by default
            r_write = _rpc(rt, "planner-1", "write_file", {"path": "a.py", "content": "x=1\n"})
            self.assertIn("error", r_write)
            self.assertIn("planner", r_write["error"]["message"].lower())

            r_exec = _rpc(rt, "planner-1", "exec_command", {"command": "echo hi"})
            self.assertIn("error", r_exec)

            # Reviewer is read-only
            r_rev = _rpc(rt, "rev-1", "write_file", {"path": "b.py", "content": "x=2\n"})
            self.assertIn("error", r_rev)

            # General role keeps full access (backwards compatible)
            r_gen = _rpc(rt, "unassigned-ai", "write_file", {"path": "g.txt", "content": "ok\n"})
            self.assertFalse(r_gen["result"]["isError"])

            # /planner-edit on override lets planner edit
            cfg.planner_edit = True
            r_ovr = _rpc(rt, "planner-1", "write_file", {"path": "p.txt", "content": "override\n"})
            self.assertFalse(r_ovr["result"]["isError"])
        finally:
            watcher.stop()
            processes.kill_all()

    def test_plan_execute_self_heal_review_and_decide_loop(self) -> None:
        ws_dir = self.base / "ws_loop"
        state_dir = self.base / "st_loop"
        ws_dir.mkdir()
        state_dir.mkdir()
        _, _, watcher, processes, orch, rt = _setup_runtime(ws_dir, state_dir)
        try:
            orch.set_role("planner-1", "planner", by="human")
            orch.set_role("worker-1", "worker", by="human")

            sub = _rpc(
                rt,
                "planner-1",
                "plan_submit",
                {
                    "goal": "Implement auth helper and tests",
                    "steps": [
                        {"id": "1", "title": "Write helper", "instructions": "Create helper.py", "files": ["helper.py"], "max_retries": 2},
                        {"id": "2", "title": "Verify helper", "instructions": "Run tests", "depends_on": ["1"], "review_after": True},
                    ],
                    "replan_if": ["API contract mismatch"],
                },
            )
            self.assertFalse(sub["result"]["isError"])
            self.assertTrue((ws_dir / ".anywhere-plan.md").is_file())

            c1 = _rpc(rt, "worker-1", "worker_claim", {})
            self.assertIn("step=#1", c1["result"]["content"][0]["text"])

            # Attempt 1 fails -> self-heal retry allowed (not escalated)
            f1 = json.loads(_rpc(rt, "worker-1", "worker_step", {"action": "fail", "step_id": "1", "error": "SyntaxError"})["result"]["content"][0]["text"])
            self.assertFalse(f1["escalated"])
            self.assertEqual(f1["attempts"], 1)

            # Attempt 2 fails -> escalates to Planner (needs_review)
            f2 = json.loads(_rpc(rt, "worker-1", "worker_step", {"action": "fail", "step_id": "1", "error": "ImportError"})["result"]["content"][0]["text"])
            self.assertTrue(f2["escalated"])
            self.assertEqual(orch.phase, "needs_review")

            rev = _rpc(rt, "planner-1", "plan_review", {})
            rev_txt = rev["result"]["content"][0]["text"]
            self.assertIn("phase=needs_review", rev_txt)
            self.assertIn("ImportError", rev_txt)

            # Planner continues & resets blocked step
            dec = _rpc(rt, "planner-1", "plan_decide", {"decision": "continue", "note": "Fix import path", "reset_blocked": True})
            self.assertIn("phase=executing", dec["result"]["content"][0]["text"])

            # Worker re-claims step 1 and completes it, then step 2 triggers review_after checkpoint
            _rpc(rt, "worker-1", "worker_claim", {})
            done1 = json.loads(_rpc(rt, "worker-1", "worker_step", {"action": "complete", "step_id": "1", "summary": "Fixed helper"})["result"]["content"][0]["text"])
            self.assertFalse(done1["escalated"])

            c2 = _rpc(rt, "worker-1", "worker_claim", {})
            self.assertIn("step=#2", c2["result"]["content"][0]["text"])
            done2 = json.loads(_rpc(rt, "worker-1", "worker_step", {"action": "complete", "step_id": "2", "summary": "Tests pass"})["result"]["content"][0]["text"])
            self.assertTrue(done2["escalated"])
            self.assertEqual(orch.phase, "needs_review")

            # Planner approves final plan
            app = _rpc(rt, "planner-1", "plan_decide", {"decision": "approve", "note": "Ship it"})
            self.assertIn("phase=completed", app["result"]["content"][0]["text"])
        finally:
            watcher.stop()
            processes.kill_all()

    def test_parallel_claiming_and_file_scope_locks(self) -> None:
        ws_dir = self.base / "ws_lock"
        state_dir = self.base / "st_lock"
        ws_dir.mkdir()
        state_dir.mkdir()
        _, _, watcher, processes, orch, rt = _setup_runtime(ws_dir, state_dir, require_approval=True)
        try:
            orch.submit_plan(
                goal="Parallel edits",
                actor="planner-1",
                steps=[
                    {"id": "1", "title": "Edit A", "instructions": "Edit src/a.py", "files": ["src/a.py"]},
                    {"id": "2", "title": "Overlap A", "instructions": "Also edit src/", "files": ["src"]},
                    {"id": "3", "title": "Edit B", "instructions": "Edit docs/b.md", "files": ["docs/b.md"]},
                ],
            )
            # require_approval=True blocks claiming until approved
            self.assertEqual(orch.phase, "awaiting_approval")
            self.assertIsNone(orch.claim_step("worker-1"))
            orch.approve_plan(by="human")

            # Worker 1 locks src/a.py
            c1 = orch.claim_step("worker-1")
            assert c1 is not None
            self.assertEqual(c1["step"]["id"], "1")

            # Worker 2 skips overlapping step 2 ('src') and claims non-overlapping step 3 ('docs/b.md')
            c2 = orch.claim_step("worker-2")
            assert c2 is not None
            self.assertEqual(c2["step"]["id"], "3")

            # Worker 2 cannot write to Worker 1's locked file
            lock_err = _rpc(rt, "worker-2", "write_file", {"path": "src/a.py", "content": "conflict\n"})
            self.assertTrue(lock_err["result"]["isError"])
            self.assertIn("locked by worker 'worker-1'", lock_err["result"]["content"][0]["text"])

            # Worker 1 can write to its own locked file
            ok_w = _rpc(rt, "worker-1", "write_file", {"path": "src/a.py", "content": "clean\n"})
            self.assertFalse(ok_w["result"]["isError"])
        finally:
            watcher.stop()
            processes.kill_all()

    def test_repo_map_run_python_write_binary_and_export_artifact(self) -> None:
        ws_dir = self.base / "ws_tools"
        state_dir = self.base / "st_tools"
        ws_dir.mkdir()
        state_dir.mkdir()
        (ws_dir / "app.py").write_text("class Engine:\n    pass\n\ndef run_job():\n    return 1\n", encoding="utf-8")

        _, ws, watcher, processes, _, rt = _setup_runtime(ws_dir, state_dir)
        try:
            rmap = repo_map(ws)
            self.assertIn("app.py", rmap["text"])
            self.assertIn("Engine", rmap["text"])
            self.assertIn("run_job", rmap["text"])

            py_res = run_python(
                ws,
                watcher,
                code="import json; print(json.dumps({'sum': 2 + 2}))",
                actor="worker-1",
                save_as="scripts/calc.py",
            )
            self.assertEqual(py_res["exit_code"], 0)
            self.assertEqual(py_res["parsed_json"], {"sum": 4})
            self.assertTrue((ws_dir / "scripts" / "calc.py").is_file())

            raw = b"\x01\x02\x03\x04DATA" * 10
            sha = hashlib.sha256(raw).hexdigest()
            wb = write_binary(ws, watcher, path="out/data.bin", content_base64=base64.b64encode(raw).decode("ascii"), actor="worker-1", expected_sha256=sha)
            self.assertEqual(wb["size"], len(raw))

            tiny_png = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + (b"\x00" * 17)
            (ws_dir / "img.png").write_bytes(tiny_png)
            img_resp = _rpc(rt, "worker-1", "export_artifact", {"path": "img.png", "as_image": True})
            self.assertFalse(img_resp["result"]["isError"])
            self.assertEqual(img_resp["result"]["content"][1]["type"], "image")

            chunk = export_artifact(ws, path="out/data.bin", offset=0, max_bytes=1024, as_image=False)
            self.assertTrue(chunk["eof"])
            self.assertEqual(base64.b64decode(chunk["content_base64"]), raw)
        finally:
            watcher.stop()
            processes.kill_all()

    def test_hybrid_worker_runner_cmd_and_openai_http_loop(self) -> None:
        ws_dir = self.base / "ws_hybrid"
        state_dir = self.base / "st_hybrid"
        ws_dir.mkdir()
        state_dir.mkdir()
        cfg, _, watcher, processes, orch, rt = _setup_runtime(ws_dir, state_dir)
        cfg.port = 0
        srv = AnywhereServer(config=cfg, runtime=rt)
        port = srv.start()
        write_runtime_info(state_dir, host="127.0.0.1", port=port, admin_token=srv.admin_token, issuer=None, workspace=ws_dir)

        # Local mock OpenAI-compatible /v1/chat/completions server
        call_counter = {"n": 0}

        class _MockLLMHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                call_counter["n"] += 1
                if call_counter["n"] == 1:
                    msg = {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "write_file",
                                    "arguments": json.dumps({"path": "hello.txt", "content": "from-mock-llm\n"}),
                                },
                            }
                        ],
                    }
                else:
                    msg = {
                        "role": "assistant",
                        "content": "Completed step",
                        "tool_calls": [
                            {
                                "id": "call_2",
                                "type": "function",
                                "function": {
                                    "name": "worker_step",
                                    "arguments": json.dumps({"action": "complete", "step_id": "2", "summary": "Wrote hello.txt"}),
                                },
                            }
                        ],
                    }
                body = json.dumps({"choices": [{"message": msg}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        llm_srv = HTTPServer(("127.0.0.1", 0), _MockLLMHandler)
        llm_port = int(llm_srv.server_address[1])
        llm_thread = threading.Thread(target=llm_srv.serve_forever, daemon=True)
        llm_thread.start()

        try:
            orch.submit_plan(
                goal="Test hybrid workers",
                actor="planner-1",
                steps=[
                    {"id": "1", "title": "CLI step", "instructions": "Run external hook"},
                    {"id": "2", "title": "LLM step", "instructions": "Write hello.txt", "depends_on": ["1"]},
                ],
            )

            # 1) External CLI hook executes step 1
            rc_cmd = run_worker_loop(
                state_dir=state_dir,
                worker_name="cli-w",
                cmd_template=f'"{sys.executable}" -c "print(\'cli-ok\')"',
                once=True,
                on_log=lambda _: None,
            )
            self.assertEqual(rc_cmd, 0)
            self.assertEqual(orch.get_plan()["steps"][0]["status"], "done")

            # 2) OpenAI-compatible HTTP tool loop executes step 2
            rc_llm = run_worker_loop(
                state_dir=state_dir,
                worker_name="llm-w",
                model="test-worker-model",
                base_url=f"http://127.0.0.1:{llm_port}/v1",
                api_key_env="",
                once=True,
                on_log=lambda _: None,
            )
            self.assertEqual(rc_llm, 0)
            self.assertEqual((ws_dir / "hello.txt").read_text(encoding="utf-8"), "from-mock-llm\n")
            self.assertEqual(orch.get_plan()["steps"][1]["status"], "done")
            self.assertEqual(orch.phase, "needs_review")
        finally:
            llm_srv.shutdown()
            llm_srv.server_close()
            llm_thread.join(timeout=2.0)
            srv.stop()
            watcher.stop()
            processes.kill_all()


if __name__ == "__main__":
    unittest.main()
