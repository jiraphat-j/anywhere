"""Tests for Anywhere v0.3.0: Prism/Frost/Ember themes, adaptive TUI & / dropdown, provider setup, multi-protocol LLM, and chat runner."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from anywhere.board import MarkdownBoard
from anywhere.chat_runner import run_orchestrated_turn
from anywhere.cli import main
from anywhere.config import Config
from anywhere.control import write_runtime_info
from anywhere.llm import chat_with_tools
from anywhere.mcp import McpRuntime
from anywhere.orchestrator import PlanOrchestrator
from anywhere.providers import MASKED_KEY, ProviderStore
from anywhere.queue import OperatorQueue
from anywhere.server import AnywhereServer
from anywhere.themes import (
    BUNDLED_THEMES,
    ThemeCliError,
    ThemeError,
    ThemeManager,
    detect_color_mode,
    load_custom_theme_file,
    nearest_xterm256,
    wcag_contrast,
)
from anywhere.tools.shell import ProcessManager
from anywhere.tui import (
    SERVER_SLASH_COMMANDS,
    Renderer,
    TuiConsole,
    detect_ascii_mode,
    display_width,
    match_slash_commands,
)
from anywhere.watcher import WorkspaceWatcher
from anywhere.worker_runner import run_worker_loop
from anywhere.workspace import Workspace

_ANSI_STRIP = re.compile(r"\x1b\[[0-9;]*m")


class TestV030DesignAndSetup(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_themes_presets_custom_validation_wcag_and_precedence(self) -> None:
        # All 3 bundled presets meet WCAG 4.5:1
        for tid, th in BUNDLED_THEMES.items():
            self.assertGreaterEqual(wcag_contrast(th.colors["text_primary"].hex, th.colors["bg_surface"].hex), 4.5, tid)
            self.assertGreaterEqual(wcag_contrast(th.colors["text_muted"].hex, th.colors["bg_surface"].hex), 4.5, tid)
            self.assertGreaterEqual(wcag_contrast(th.colors["text_primary"].hex, th.colors["dropdown_selected"].hex), 4.5, tid)

        self.assertEqual(nearest_xterm256("#000000"), 16)
        self.assertEqual(nearest_xterm256("#FFFFFF"), 231)

        # Color mode detection
        self.assertEqual(detect_color_mode({"NO_COLOR": "1", "COLORTERM": "truecolor"}, is_tty=True), "none")
        self.assertEqual(detect_color_mode({"COLORTERM": "truecolor"}, is_tty=False), "none")
        self.assertEqual(detect_color_mode({"TERM": "dumb", "COLORTERM": "truecolor"}, is_tty=True), "none")
        self.assertEqual(detect_color_mode({"COLORTERM": "truecolor", "TERM": "xterm-256color"}, is_tty=True), "truecolor")
        self.assertEqual(detect_color_mode({"TERM": "xterm-256color"}, is_tty=True), "ansi256")
        self.assertEqual(detect_color_mode({"TERM": "linux"}, is_tty=True), "ansi16")
        self.assertEqual(detect_color_mode({}, is_tty=True, platform_name="nt", vt_enabled=True), "truecolor")
        self.assertEqual(detect_color_mode({"WT_SESSION": "1"}, is_tty=True, platform_name="nt"), "truecolor")
        self.assertEqual(detect_color_mode({}, is_tty=True, platform_name="nt", vt_enabled=False), "none")
        self.assertEqual(detect_color_mode({"NO_COLOR": "1"}, is_tty=True, platform_name="nt", vt_enabled=True), "none")
        self.assertEqual(detect_color_mode({}, is_tty=True, platform_name="posix"), "none")

        home = self.base / "home"
        mgr = ThemeManager(home_dir=home, color_mode="truecolor")
        mgr.themes_dir.mkdir(parents=True)

        # Valid sparse custom theme (inherits omitted tokens from prism)
        dusk_file = mgr.themes_dir / "dusk.json"
        dusk_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "extends": "prism",
                    "colors": {
                        "accent_brand": "#CEABFF",
                        "role_worker": {"hex": "#72DBFF", "ansi256": 81, "ansi16": 96},
                        "dropdown_selected": "#34275A",
                    },
                }
            ),
            encoding="utf-8",
        )
        dusk = load_custom_theme_file(dusk_file)
        self.assertEqual(dusk.colors["accent_brand"].hex, "#CEABFF")
        self.assertEqual(dusk.colors["status_ok"].hex, BUNDLED_THEMES["prism"].colors["status_ok"].hex)

        # Reject low-contrast theme
        bad_wcag = mgr.themes_dir / "lowc.json"
        bad_wcag.write_text(json.dumps({"version": 1, "extends": "prism", "colors": {"text_primary": "#11111A"}}), encoding="utf-8")
        with self.assertRaises(ThemeError):
            load_custom_theme_file(bad_wcag)

        # Reject duplicate JSON keys
        dup = mgr.themes_dir / "dupkey.json"
        dup.write_text('{"version": 1, "version": 1, "extends": "prism", "colors": {}}', encoding="utf-8")
        with self.assertRaises(ThemeError):
            load_custom_theme_file(dup)

        # Reject unknown field, bool-as-int, parent chain, reserved ID, invalid ansi16
        unk = mgr.themes_dir / "unk.json"
        unk.write_text(json.dumps({"version": 1, "extends": "prism", "colors": {}, "extra": 1}), encoding="utf-8")
        with self.assertRaises(ThemeError):
            load_custom_theme_file(unk)

        bool_v = mgr.themes_dir / "boolv.json"
        bool_v.write_text(json.dumps({"version": True, "extends": "prism", "colors": {}}), encoding="utf-8")
        with self.assertRaises(ThemeError):
            load_custom_theme_file(bool_v)

        chain = mgr.themes_dir / "chain.json"
        chain.write_text(json.dumps({"version": 1, "extends": "dusk", "colors": {}}), encoding="utf-8")
        with self.assertRaises(ThemeError):
            load_custom_theme_file(chain)

        reserved = mgr.themes_dir / "prism.json"
        reserved.write_text(json.dumps({"version": 1, "extends": "prism", "colors": {}}), encoding="utf-8")
        with self.assertRaises(ThemeError):
            load_custom_theme_file(reserved)

        bad16 = mgr.themes_dir / "bad16.json"
        bad16.write_text(json.dumps({"version": 1, "extends": "prism", "colors": {"accent_brand": {"hex": "#B39AFF", "ansi16": 44}}}), encoding="utf-8")
        with self.assertRaises(ThemeError):
            load_custom_theme_file(bad16)

        # Precedence: CLI > ANYWHERE_THEME > saved > prism
        _, warn = mgr.apply("frost", persist=True, env={"ANYWHERE_THEME": "ember"})
        self.assertIsNotNone(warn)
        self.assertEqual(mgr.saved_id, "frost")
        self.assertEqual(mgr.resolve_launch_theme(cli_theme=None, env={}).id, "frost")
        self.assertEqual(mgr.resolve_launch_theme(cli_theme=None, env={"ANYWHERE_THEME": "ember"}).id, "ember")
        self.assertEqual(mgr.resolve_launch_theme(cli_theme="dusk", env={"ANYWHERE_THEME": "ember"}).id, "dusk")
        with self.assertRaises(ThemeCliError):
            mgr.resolve_launch_theme(cli_theme="nonexistent_theme", env={})

        # Create custom theme & refuse overwrite
        new_path = mgr.create_custom("midnight")
        self.assertTrue(new_path.is_file())
        with self.assertRaises(ThemeError):
            mgr.create_custom("midnight")

        # Failed write rollback
        mgr.apply("prism", persist=True)
        with mock.patch("anywhere.themes.atomic_replace", side_effect=OSError("disk full")):
            with self.assertRaises(ThemeError):
                mgr.apply("ember", persist=True)
        self.assertEqual(mgr.active.id, "prism")
        self.assertEqual(mgr.saved_id, "prism")

        # Unknown CLI --theme returns exit code 2
        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            rc = main(["--theme", "doesnotexist", str(self.base)])
        self.assertEqual(rc, 2)

        # ansi16 selected row contrast codes per spec.md (fg 30 on 46/43, fg 97 on 44)
        mgr16 = ThemeManager(home_dir=home, color_mode="ansi16")
        mgr16.preview("frost")
        self.assertIn("\x1b[1;30;46m", mgr16.selected_row("row"))
        mgr16.preview("ember")
        self.assertIn("\x1b[1;30;43m", mgr16.selected_row("row"))
        mgr16.preview("prism")
        self.assertIn("\x1b[1;97;44m", mgr16.selected_row("row"))

    def test_adaptive_width_thai_cjk_ascii_and_no_color(self) -> None:
        home = self.base / "home_tui"
        mgr_color = ThemeManager(home_dir=home, color_mode="truecolor")
        mgr_none = ThemeManager(home_dir=home, color_mode="none")

        thai_ws = r"C:\Users\dev\projects\สวัสดีครับ\กำหนดค่า\anywhere"
        cjk_goal = "修正設定ファイルの検証ロジック"
        matches, _, _ = match_slash_commands("/r", SERVER_SLASH_COMMANDS)

        for width in (40, 60, 79, 80, 96, 120, 121):
            rend = Renderer(mgr_color, ascii_mode=False, width_override=width)
            card = rend.render_startup_card(
                version="0.3.0",
                workspace=thai_ws,
                mode="full",
                mcp_url="https://user:secret@example.ts.net/mcp?token=abc#frag",
                tunnel="tailscale",
                planner_label="reasoning · read-only",
                worker_label="fast × 2",
            )
            plan = rend.render_plan_card(
                "042",
                cjk_goal,
                [
                    {"id": "1", "status": "done", "title": "Validate provider settings"},
                    {"id": "2", "status": "in_progress", "title": "Add tests", "claimed_by": "w1", "attempts": 1, "max_retries": 2},
                ],
            )
            dd = rend.render_dropdown(matches, 0)
            for row in card + plan + dd:
                plain = _ANSI_STRIP.sub("", row)
                self.assertLessEqual(display_width(plain), width, f"Overflow at W={width}: {plain!r}")
                # Ensure URL secrets/query/fragment stripped
                self.assertNotIn("secret", plain)
                self.assertNotIn("token=abc", plain)

        # NO_COLOR produces zero escape sequences
        rend_nc = Renderer(mgr_none, ascii_mode=False, width_override=80)
        nc_out = "\n".join(
            rend_nc.render_startup_card(version="0.3.0", workspace="/dev/app", mode="full", mcp_url="http://127.0.0.1:8787/mcp")
            + rend_nc.render_dropdown(matches, 0)
        )
        self.assertNotIn("\x1b[", nc_out)

        # ASCII mode produces pure ASCII and auto-triggers on ascii-only encoding
        class _AsciiStream:
            encoding = "ascii"

        self.assertTrue(detect_ascii_mode(stream=_AsciiStream()))
        rend_asc = Renderer(mgr_none, ascii_mode=True, width_override=76)
        asc_out = "\n".join(
            rend_asc.render_startup_card(version="0.3.0", workspace=thai_ws, mode="full")
            + rend_asc.render_dropdown(matches, 0)
        )
        asc_out.encode("ascii")  # raises if any non-ASCII leaked

    def test_slash_command_dropdown_and_usage_hint(self) -> None:
        m_r, hint_r, is_arg_r = match_slash_commands("/r", SERVER_SLASH_COMMANDS)
        self.assertFalse(is_arg_r)
        self.assertIsNone(hint_r)
        self.assertEqual([c.name for c in m_r], ["/role", "/roles", "/revoke"])

        # Exact match first
        m_ex, _, _ = match_slash_commands("/role", SERVER_SLASH_COMMANDS)
        self.assertEqual(m_ex[0].name, "/role")

        # Trailing space shows usage hint
        m_arg, hint_arg, is_arg = match_slash_commands("/role ", SERVER_SLASH_COMMANDS)
        self.assertTrue(is_arg)
        self.assertEqual(m_arg, [])
        self.assertIsNotNone(hint_arg)
        self.assertEqual(hint_arg.name, "/role")

        # /theme argument completion lists bundled first then custom alphabetically
        m_th, _, _ = match_slash_commands("/theme ", SERVER_SLASH_COMMANDS, theme_ids=["prism", "frost", "ember", "alpha", "zeta"])
        self.assertEqual([c.name for c in m_th[:5]], ["/theme prism", "/theme frost", "/theme ember", "/theme alpha", "/theme zeta"])

        # Zero match
        m_none, _, _ = match_slash_commands("/zzzz", SERVER_SLASH_COMMANDS)
        self.assertEqual(m_none, [])

    def test_provider_store_no_plaintext_secret_and_setup_cli(self) -> None:
        pfile = self.base / "providers.json"
        store = ProviderStore(pfile)
        store.save_profile(
            "reasoning",
            provider="openai",
            model="model-plan",
            api_key_env="TEST_AW_KEY_123",
            session_api_key="sk-SUPER-SECRET-NEVER-DISK",
            set_default_for="planner",
        )
        raw_disk = pfile.read_text(encoding="utf-8")
        self.assertNotIn("sk-SUPER-SECRET-NEVER-DISK", raw_disk)

        prof = store.get_profile("planner")
        assert prof is not None
        # Session key works in memory, env var overrides it
        self.assertEqual(store.resolve_api_key(prof, env={}), "sk-SUPER-SECRET-NEVER-DISK")
        self.assertEqual(store.key_status(prof, env={}), "session-only")
        self.assertEqual(store.resolve_api_key(prof, env={"TEST_AW_KEY_123": "from-env"}), "from-env")
        self.assertEqual(store.key_status(prof, env={"TEST_AW_KEY_123": "from-env"}), "configured")

        listed = store.list_profiles(env={})
        self.assertTrue(listed[0]["key_display"].startswith(MASKED_KEY))

        # Non-interactive setup CLI
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main(
                [
                    "setup",
                    "--providers-file",
                    str(pfile),
                    "--profile",
                    "local-fast",
                    "--provider",
                    "ollama",
                    "--model",
                    "qwen-local",
                    "--role",
                    "worker",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(store.get_profile("worker")["model"], "qwen-local")

        # Missing required flag exits non-zero without prompting
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc_bad = main(["setup", "--providers-file", str(pfile), "--profile", "incomplete"])
        self.assertEqual(rc_bad, 2)

    def test_llm_openai_and_anthropic_dual_model_chat_and_worker_profile(self) -> None:
        state_log: dict[str, int] = {"oai": 0, "ant": 0}
        seen_ant_key: list[str] = []

        class _DualMockHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                ln = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(ln).decode("utf-8"))

                if self.path.endswith("/messages"):
                    seen_ant_key.append(self.headers.get("x-api-key") or "")
                    state_log["ant"] += 1
                    resp = {
                        "content": [
                            {"type": "text", "text": "Checking repo"},
                            {"type": "tool_use", "id": "tu_1", "name": "repo_map", "input": {"path": "."}},
                        ],
                        "usage": {"input_tokens": 10, "output_tokens": 5},
                    }
                else:
                    state_log["oai"] += 1
                    msgs = body.get("messages") or []
                    sys_txt = str(msgs[0].get("content", "")) if msgs else ""
                    if "ROLE=PLANNER" in sys_txt:
                        if "review packet" in str(msgs[-1].get("content", "")).lower():
                            tc_list = [{"id": "p_dec", "type": "function", "function": {"name": "plan_decide", "arguments": json.dumps({"decision": "approve", "note": "Looks good"})}}]
                            content = "Approved."
                        elif any(m.get("role") == "tool" for m in msgs):
                            tc_list = [
                                {
                                    "id": "p_sub",
                                    "type": "function",
                                    "function": {
                                        "name": "plan_submit",
                                        "arguments": json.dumps(
                                            {
                                                "goal": "Create greet.txt",
                                                "steps": [{"id": "1", "title": "Write greet.txt", "instructions": "Create greet.txt", "files": ["greet.txt"]}],
                                            }
                                        ),
                                    },
                                }
                            ]
                            content = None
                        else:
                            tc_list = [{"id": "p_map", "type": "function", "function": {"name": "repo_map", "arguments": "{}"}}]
                            content = None
                    else:
                        if any(m.get("role") == "tool" for m in msgs):
                            tc_list = [
                                {
                                    "id": "w_done",
                                    "type": "function",
                                    "function": {
                                        "name": "worker_step",
                                        "arguments": json.dumps({"action": "complete", "step_id": "1", "summary": "Wrote greet.txt"}),
                                    },
                                }
                            ]
                            content = "Done."
                        else:
                            tc_list = [
                                {
                                    "id": "w_wr",
                                    "type": "function",
                                    "function": {
                                        "name": "write_file",
                                        "arguments": json.dumps({"path": "greet.txt", "content": "hello v0.3.0\n"}),
                                    },
                                }
                            ]
                            content = None
                    resp = {"choices": [{"message": {"role": "assistant", "content": content, "tool_calls": tc_list}}]}

                raw = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = HTTPServer(("127.0.0.1", 0), _DualMockHandler)
        port = int(srv.server_address[1])
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

        ws_dir = self.base / "ws_chat"
        st_dir = self.base / "st_chat"
        ws_dir.mkdir()
        st_dir.mkdir()
        (ws_dir / "main.py").write_text("def hello():\n    return 'hi'\n", encoding="utf-8")

        try:
            # 1) Native Anthropic protocol test
            ant_res = chat_with_tools(
                protocol="anthropic",
                base_url=f"http://127.0.0.1:{port}/v1",
                model="claude-test",
                api_key="ant-key-123",
                system_prompt="sys",
                messages=[{"role": "user", "content": "map repo"}],
                tools=[{"name": "repo_map", "description": "map", "inputSchema": {"type": "object", "properties": {}}}],
            )
            self.assertEqual(seen_ant_key, ["ant-key-123"])
            self.assertEqual(ant_res["tool_calls"][0]["name"], "repo_map")

            # 2) Dual-model orchestrated turn end-to-end
            pfile = self.base / "chat_providers.json"
            store = ProviderStore(pfile)
            p_prof = store.save_profile("plan-m", provider="custom", protocol="openai", base_url=f"http://127.0.0.1:{port}/v1", model="planner-mock", api_key_env="", set_default_for="planner")
            w_prof = store.save_profile("work-m", provider="custom", protocol="openai", base_url=f"http://127.0.0.1:{port}/v1", model="worker-mock", api_key_env="", set_default_for="worker")

            cfg = Config(roots=[ws_dir], state_dir=st_dir, headless=True)
            ws = Workspace(cfg.roots)
            watcher = WorkspaceWatcher(ws, poll_interval=5.0)
            board = MarkdownBoard(ws.primary_root / cfg.board_file, watcher=watcher)
            queue = OperatorQueue(st_dir / "queue.json")
            orch = PlanOrchestrator(st_dir / "plan.json", ws)
            procs = ProcessManager(ws, watcher, headless=True)
            rt = McpRuntime(config=cfg, workspace=ws, watcher=watcher, board=board, processes=procs, queue=queue, orchestrator=orch)
            mgr = ThemeManager(home_dir=self.base / "home_chat", color_mode="none")
            console = TuiConsole(theme_manager=mgr, commands=(), force_ascii=True)
            console.rich_tty = False

            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    summary = run_orchestrated_turn(
                        user_prompt="Create greet.txt",
                        runtime=rt,
                        orchestrator=orch,
                        workspace=ws,
                        store=store,
                        planner_profile=p_prof,
                        worker_profile=w_prof,
                        console=console,
                        planner_history=[],
                        last_detail={"lines": [], "tool": [""]},
                    )
                self.assertEqual((ws_dir / "greet.txt").read_text(encoding="utf-8"), "hello v0.3.0\n")
                self.assertEqual(orch.phase, "completed")
                self.assertIn("Approved", summary)

                # 3) `anywhere worker` using saved default_worker profile (no --model flag)
                cfg.port = 0
                aw_srv = AnywhereServer(config=cfg, runtime=rt)
                aw_port = aw_srv.start()
                write_runtime_info(st_dir, host="127.0.0.1", port=aw_port, admin_token=aw_srv.admin_token, issuer=None, workspace=ws_dir)
                try:
                    orch.submit_plan(
                        goal="Saved profile worker test",
                        actor="planner-api",
                        steps=[{"id": "1", "title": "Write greet.txt again", "instructions": "Update greet.txt"}],
                    )
                    rc_w = run_worker_loop(
                        state_dir=st_dir,
                        worker_name="profile-w",
                        providers_file=pfile,
                        once=True,
                        on_log=lambda _: None,
                    )
                    self.assertEqual(rc_w, 0)
                    self.assertEqual(orch.get_plan()["steps"][0]["status"], "done")
                finally:
                    aw_srv.stop()
            finally:
                watcher.stop()
                procs.kill_all()
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2.0)

    def test_theme_surface_repaint_and_picker_preview(self) -> None:
        from anywhere.cli import _handle_slash_command

        home = self.base / "home_surface"
        mgr_tc = ThemeManager(home_dir=home, color_mode="truecolor")
        mgr_256 = ThemeManager(home_dir=home, color_mode="ansi256")
        mgr_16 = ThemeManager(home_dir=home, color_mode="ansi16")
        mgr_none = ThemeManager(home_dir=home, color_mode="none")

        styled_tc = mgr_tc.surface_line(mgr_tc.fg("accent_brand", "hi"))
        self.assertTrue(styled_tc.startswith("\x1b[48;2;11;12;22m"))
        self.assertIn("\x1b[0m\x1b[48;2;11;12;22m", styled_tc)
        self.assertTrue(styled_tc.endswith("\x1b[0m"))

        styled_256 = mgr_256.surface_line(mgr_256.fg("accent_brand", "hi"))
        self.assertTrue(styled_256.startswith("\x1b[48;5;232m"))

        self.assertEqual(mgr_16.surface_line("plain"), "plain")
        self.assertEqual(mgr_none.surface_line("plain"), "plain")

        # Startup card & theme picker visibly differ across Prism, Frost, Ember and stay within width
        rend = Renderer(mgr_tc, ascii_mode=False, width_override=80)
        cards: dict[str, str] = {}
        for tid in ("prism", "frost", "ember"):
            mgr_tc.preview(tid)
            cards[tid] = "\n".join(
                rend.render_startup_card(
                    version="0.3.0",
                    workspace="/dev/app",
                    mode="full",
                    mcp_url="https://example.ts.net/mcp",
                    tunnel="tailscale",
                )
            )
        self.assertNotEqual(cards["prism"], cards["frost"])
        self.assertNotEqual(cards["prism"], cards["ember"])
        self.assertNotEqual(cards["frost"], cards["ember"])
        self.assertIn("\x1b[48;2;23;17;13m", cards["ember"])
        self.assertIn("\x1b[48;2;6;25;30m", cards["frost"])

        themes = mgr_tc.available_themes()
        for width in (40, 60, 80, 100):
            r_w = Renderer(mgr_tc, ascii_mode=False, width_override=width)
            for row in r_w.render_theme_picker(themes, 2, active_id="ember", saved_id="prism"):
                plain = _ANSI_STRIP.sub("", row)
                self.assertLessEqual(display_width(plain), width, f"Picker overflow at W={width}: {plain!r}")

        # `/theme ember` invokes on_theme_applied callback and switches active theme
        ws_dir = self.base / "ws_theme"
        ws_dir.mkdir()
        st_dir = self.base / "st_theme"
        st_dir.mkdir()
        ws = Workspace([ws_dir])
        watcher = WorkspaceWatcher(ws)
        board = MarkdownBoard(ws_dir / ".anywhere-board.md", watcher=watcher)
        queue = OperatorQueue(st_dir / "queue.json")
        cfg = Config(roots=[ws_dir], mode="full", state_dir=st_dir)
        mgr_tc.apply("prism", persist=True)
        applied_calls: list[str] = []
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            keep = _handle_slash_command(
                "/theme ember",
                cfg=cfg,
                oauth=None,
                watcher=watcher,
                board=board,
                queue=queue,
                theme_manager=mgr_tc,
                on_theme_applied=lambda: applied_calls.append(mgr_tc.active.id),
            )
        self.assertTrue(keep)
        self.assertEqual(mgr_tc.active.id, "ember")
        self.assertEqual(applied_calls, ["ember"])

    def test_live_workspace_and_cd_switching(self) -> None:
        from anywhere.cli import _handle_slash_command
        from anywhere.workspace import WorkspaceSecurityError

        dir1 = self.base / "ws1"
        dir2 = self.base / "ws2"
        dir1.mkdir()
        dir2.mkdir()
        (dir1 / "old.txt").write_text("old\n", encoding="utf-8")
        (dir2 / "new.txt").write_text("new\n", encoding="utf-8")
        st_dir = self.base / "st_ws"
        st_dir.mkdir()

        ws = Workspace([dir1])
        watcher = WorkspaceWatcher(ws)
        board = MarkdownBoard(dir1 / ".anywhere-board.md", watcher=watcher)
        queue = OperatorQueue(st_dir / "queue.json")
        procs = ProcessManager(ws, watcher)
        cfg = Config(roots=[dir1], mode="full", state_dir=st_dir)
        rt = McpRuntime(config=cfg, workspace=ws, watcher=watcher, board=board, processes=procs, queue=queue)
        # Switch callback matching main()
        def _switch(new_roots: list[Path]) -> list[Path]:
            updated = ws.set_roots(new_roots)
            cfg.roots = [r.path for r in updated]
            procs.kill_all()
            watcher.reset()
            board.switch_path(ws.primary_root / cfg.board_file)
            rt.on_workspace_switched()
            return cfg.roots

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            _handle_slash_command(
                f"/workspace {dir2.as_posix()}",
                cfg=cfg,
                oauth=None,
                watcher=watcher,
                board=board,
                queue=queue,
                on_workspace_switch=_switch,
            )
        self.assertEqual(ws.primary_root, dir2.resolve())
        self.assertEqual(board.path, dir2.resolve() / cfg.board_file)
        self.assertEqual((ws.resolve("new.txt", must_exist=True)).read_text(encoding="utf-8"), "new\n")
        with self.assertRaises(WorkspaceSecurityError):
            ws.resolve(str(dir1 / "old.txt"))

        # Relative `/cd ../ws1` switches back
        with contextlib.redirect_stdout(buf):
            _handle_slash_command(
                "/cd ../ws1",
                cfg=cfg,
                oauth=None,
                watcher=watcher,
                board=board,
                queue=queue,
                on_workspace_switch=_switch,
            )
        self.assertEqual(ws.primary_root, dir1.resolve())
        self.assertEqual(board.path, dir1.resolve() / cfg.board_file)

        # Invalid folder keeps current workspace unchanged
        with contextlib.redirect_stdout(buf):
            _handle_slash_command(
                f"/workspace {(self.base / 'missing_dir').as_posix()}",
                cfg=cfg,
                oauth=None,
                watcher=watcher,
                board=board,
                queue=queue,
                on_workspace_switch=_switch,
            )
        self.assertEqual(ws.primary_root, dir1.resolve())


if __name__ == "__main__":
    unittest.main()
