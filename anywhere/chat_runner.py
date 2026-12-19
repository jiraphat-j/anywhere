"""OpenCode-style interactive terminal runner (`anywhere run`) with dual-model Planner/Worker orchestration."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import __version__
from .board import MarkdownBoard
from .config import VALID_MODES, Config
from .llm import chat_with_tools
from .mcp import McpRuntime
from .orchestrator import PlanOrchestrator
from .providers import ProviderStore, run_setup_wizard
from .queue import OperatorQueue
from .themes import ThemeError, ThemeManager
from .tools.shell import ProcessManager
from .tui import RUN_SLASH_COMMANDS, TuiConsole
from .watcher import WorkspaceWatcher
from .workspace import Workspace


def _exec_mcp_tool(runtime: McpRuntime, actor: str, name: str, args: dict[str, Any]) -> tuple[bool, str]:
    _, resp = runtime.handle_jsonrpc(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        },
        auth_actor=actor,
    )
    if not resp:
        return True, "empty response"
    if resp.get("error"):
        return True, str(resp["error"].get("message", resp["error"]))
    res = resp.get("result") or {}
    is_err = bool(res.get("isError", False))
    contents = res.get("content") or []
    text = "\n".join(str(c.get("text", "")) for c in contents if c.get("type") == "text")
    return is_err, text


def _short_tool_target(args: dict[str, Any]) -> str:
    if "path" in args:
        return str(args["path"])
    if "goal" in args:
        return str(args["goal"])[:48]
    if "command" in args:
        return str(args["command"]).strip().replace("\n", " ")[:48]
    if "step_id" in args and "action" in args:
        return f"#{args['step_id']} {args['action']}"
    if "decision" in args:
        return str(args["decision"])
    return ""


def _run_agent_loop(
    *,
    runtime: McpRuntime,
    store: ProviderStore,
    profile: dict[str, Any],
    actor: str,
    system_prompt: str,
    messages: list[dict[str, Any]],
    max_turns: int,
    timeout: float,
    console: TuiConsole,
    last_detail: dict[str, list[str]],
    stop_on_tools: frozenset[str] = frozenset(),
) -> tuple[str, list[str]]:
    api_key = store.resolve_api_key(profile)
    tools = runtime.tool_definitions(actor=actor)
    called_tools: list[str] = []
    final_text = ""

    for _ in range(max(1, int(max_turns))):
        resp = chat_with_tools(
            protocol=str(profile.get("protocol", "openai")),
            base_url=str(profile["base_url"]),
            model=str(profile["model"]),
            api_key=api_key,
            system_prompt=system_prompt,
            messages=messages,
            tools=tools,
            timeout=timeout,
        )
        messages.append(resp["raw_message"])
        if resp.get("text"):
            final_text = str(resp["text"]).strip()

        tcs = resp.get("tool_calls") or []
        if not tcs:
            break

        should_stop = False
        for tc in tcs:
            name = str(tc["name"])
            args = tc["arguments"] if isinstance(tc["arguments"], dict) else {}
            is_err, out_text = _exec_mcp_tool(runtime, actor, name, args)
            called_tools.append(name)

            out_lines = [ln for ln in out_text.splitlines() if ln.strip()]
            last_detail["lines"] = out_lines[-200:]
            last_detail["tool"] = [name]
            err_lines = out_lines if is_err else None
            console.write_lines(
                console.renderer.render_tool_row(
                    name,
                    _short_tool_target(args),
                    ok=not is_err,
                    error_lines=err_lines,
                    expanded=False,
                )
            )
            messages.append({"role": "tool", "tool_call_id": str(tc["id"]), "content": out_text[:16000]})
            if name in stop_on_tools and not is_err:
                should_stop = True

        if should_stop:
            break

    return final_text, called_tools


def run_orchestrated_turn(
    *,
    user_prompt: str,
    runtime: McpRuntime,
    orchestrator: PlanOrchestrator,
    workspace: Workspace,
    store: ProviderStore,
    planner_profile: dict[str, Any],
    worker_profile: dict[str, Any] | None,
    console: TuiConsole,
    planner_history: list[dict[str, Any]],
    last_detail: dict[str, list[str]],
    max_turns_per_phase: int = 12,
    max_review_cycles: int = 4,
    timeout: float = 120.0,
    require_approval: bool = False,
    approve_fn: Any = None,
) -> str:
    """Execute one user turn in dual-model Planner->Worker->Review mode (or single-model mode)."""
    # Single-model mode
    if worker_profile is None:
        orchestrator.set_role("agent-1", "general", by="system")
        console.write_line(console.renderer.render_phase_header("agent", f"{planner_profile['name']} ({planner_profile['model']})"))
        planner_history.append({"role": "user", "content": user_prompt})
        sys_p = runtime._build_instructions("agent-1")
        text, _ = _run_agent_loop(
            runtime=runtime,
            store=store,
            profile=planner_profile,
            actor="agent-1",
            system_prompt=sys_p,
            messages=planner_history,
            max_turns=max_turns_per_phase,
            timeout=timeout,
            console=console,
            last_detail=last_detail,
        )
        if text:
            console.write_line(text)
        return text

    # Dual-model Orchestrator mode
    planner_actor = "planner-api"
    worker_actor = "worker-api"
    orchestrator.set_role(planner_actor, "planner", by="system")
    orchestrator.set_role(worker_actor, "worker", by="system")

    console.write_line(console.renderer.render_phase_header("planner", f"{planner_profile['name']} · read-only"))
    planner_history.append({"role": "user", "content": user_prompt})
    plan_text, called = _run_agent_loop(
        runtime=runtime,
        store=store,
        profile=planner_profile,
        actor=planner_actor,
        system_prompt=runtime._build_instructions(planner_actor),
        messages=planner_history,
        max_turns=max_turns_per_phase,
        timeout=timeout,
        console=console,
        last_detail=last_detail,
        stop_on_tools=frozenset({"plan_submit"}),
    )

    if "plan_submit" not in called:
        if plan_text:
            console.write_line(plan_text)
        return plan_text

    final_summary = plan_text
    for _ in range(max(1, int(max_review_cycles))):
        plan = orchestrator.get_plan()
        console.write_lines(console.renderer.render_plan_card(plan["id"], plan["goal"], plan["steps"]))

        if plan["phase"] == "awaiting_approval" and require_approval:
            if callable(approve_fn) and approve_fn():
                orchestrator.approve_plan(by="human")
            else:
                msg = "Plan awaiting approval. Type `/approve` to begin execution."
                console.write_line(console.themes.fg("status_warn", msg))
                return msg

        # Execute all ready worker steps until needs_review or idle
        while orchestrator.phase == "executing":
            claimed = orchestrator.claim_step(worker_actor, wait_seconds=0.0)
            if claimed is None:
                break
            st = claimed["step"]
            locks = ", ".join(st.get("files") or []) or "workspace"
            console.write_line("")
            console.write_line(
                console.renderer.render_phase_header(
                    "worker",
                    f"{worker_profile['name']} · step {st['id']}/{len(orchestrator.get_plan()['steps'])} · lock {locks} · retry {st['attempts']}/{st['max_retries']}",
                )
            )
            w_msgs: list[dict[str, Any]] = [
                {
                    "role": "user",
                    "content": (
                        f"Execute step #{st['id']}: {st['title']}\n"
                        f"Instructions: {st['instructions']}\n"
                        f"Target files: {locks}\n"
                        f"Verify: {st.get('verify_cmd') or '(run relevant verification)'}\n"
                        f"Finish by calling `worker_step(action='complete'|'fail'|'handback', step_id='{st['id']}', ...)`."
                    ),
                }
            ]
            w_text, w_called = _run_agent_loop(
                runtime=runtime,
                store=store,
                profile=worker_profile,
                actor=worker_actor,
                system_prompt=runtime._build_instructions(worker_actor),
                messages=w_msgs,
                max_turns=max_turns_per_phase,
                timeout=timeout,
                console=console,
                last_detail=last_detail,
                stop_on_tools=frozenset({"worker_step"}),
            )
            if "worker_step" not in w_called:
                orchestrator.report_step(
                    worker=worker_actor,
                    action="complete",
                    step_id=str(st["id"]),
                    summary=w_text[:400] or f"Completed step #{st['id']}.",
                )

        if orchestrator.phase != "needs_review":
            break

        # Compact Planner review cycle
        packet = orchestrator.build_review_packet(workspace)
        console.write_line("")
        console.write_line(console.renderer.render_phase_header("review", "plan_review · awaiting decision"))
        rev_msgs = list(planner_history) + [
            {
                "role": "user",
                "content": (
                    "Workers paused for your review. Here is the compact review packet:\n\n"
                    f"{packet}\n\n"
                    "Call `plan_decide(decision='approve'|'continue'|'revise'|'cancel', ...)`."
                ),
            }
        ]
        rev_text, rev_called = _run_agent_loop(
            runtime=runtime,
            store=store,
            profile=planner_profile,
            actor=planner_actor,
            system_prompt=runtime._build_instructions(planner_actor),
            messages=rev_msgs,
            max_turns=max_turns_per_phase,
            timeout=timeout,
            console=console,
            last_detail=last_detail,
            stop_on_tools=frozenset({"plan_decide"}),
        )
        if rev_text:
            final_summary = rev_text
        if orchestrator.phase in {"completed", "idle"} or "plan_decide" not in rev_called:
            if final_summary:
                console.write_line(final_summary)
            return final_summary

    return final_summary


def run_interactive_chat(
    *,
    cfg: Config,
    theme_manager: ThemeManager,
    store: ProviderStore,
    planner_profile_name: str | None = None,
    worker_profile_name: str | None = None,
    single_profile_name: str | None = None,
    force_ascii: bool = False,
) -> int:
    """Launch OpenCode-style `anywhere run` interactive chat session."""
    if single_profile_name:
        planner_prof = store.get_profile(single_profile_name)
        worker_prof = None
    else:
        planner_prof = store.get_profile(planner_profile_name or "planner")
        worker_prof = store.get_profile(worker_profile_name or "worker")
        if planner_prof is None and worker_prof is not None:
            planner_prof, worker_prof = worker_prof, None

    if planner_prof is None:
        print("No API model configured yet. Run `anywhere setup` first.", flush=True)
        return 2

    ws = Workspace(cfg.roots)
    watcher = WorkspaceWatcher(ws, poll_interval=cfg.poll_interval)
    board = MarkdownBoard(ws.primary_root / cfg.board_file, watcher=watcher)
    queue = OperatorQueue(cfg.state_dir / "queue.json")
    orch = PlanOrchestrator(cfg.state_dir / "plan.json", ws, require_approval=cfg.require_approval)
    processes = ProcessManager(ws, watcher, default_shell=cfg.shell, headless=False)
    rt = McpRuntime(
        config=cfg,
        workspace=ws,
        watcher=watcher,
        board=board,
        processes=processes,
        queue=queue,
        orchestrator=orch,
    )

    last_detail: dict[str, list[str]] = {"lines": [], "tool": [""]}
    expanded_state = {"open": False}

    def _toggle_detail() -> str | None:
        if not last_detail["lines"]:
            return None
        expanded_state["open"] = not expanded_state["open"]
        if not expanded_state["open"]:
            return console.themes.fg("text_muted", "  (detail collapsed)")
        tname = last_detail["tool"][0] if last_detail["tool"] else "output"
        shown = last_detail["lines"][:12]
        return "\n".join([console.themes.fg("text_muted", f"  [{tname} detail]"), *(f"    {ln}" for ln in shown)])

    console = TuiConsole(
        theme_manager=theme_manager,
        commands=RUN_SLASH_COMMANDS,
        force_ascii=force_ascii,
        on_toggle_detail=_toggle_detail,
    )

    w_label = f"{worker_prof['name']} {console.renderer.g.mul} {worker_prof.get('workers', 1)}" if worker_prof else "single-model"
    p_label = f"{planner_prof['name']} {console.renderer.g.dot} {'editable' if cfg.planner_edit else 'read-only'}"

    def _render_banner() -> None:
        console.write_lines(
            console.renderer.render_startup_card(
                version=__version__,
                workspace=str(ws.primary_root),
                mode=cfg.mode,
                mcp_url="(local session)",
                mcp_online=True,
                tunnel="local",
                planner_label=p_label,
                worker_label=w_label,
            )
        )

    _render_banner()
    for warn in theme_manager.pop_warnings():
        console.write_line(console.themes.fg("status_warn", warn))

    planner_history: list[dict[str, Any]] = []
    watcher.start()
    try:
        while True:
            raw = console.read_line()
            if raw is None:
                break
            line = raw.strip()
            if not line:
                continue

            if line.startswith("/"):
                parts = line.split(None, 1)
                cmd = parts[0].lower()
                rest = parts[1].strip() if len(parts) > 1 else ""
                if cmd in {"/quit", "/exit", "/q"}:
                    break
                if cmd == "/clear":
                    planner_history.clear()
                    console.write_line(console.themes.fg("text_muted", "Chat history cleared."))
                    continue
                if cmd == "/models":
                    for p in store.list_profiles():
                        tags = []
                        if p["is_default_planner"]:
                            tags.append("planner")
                        if p["is_default_worker"]:
                            tags.append("worker")
                        tag_s = f" [{', '.join(tags)}]" if tags else ""
                        console.write_line(f"  - {p['name']}{tag_s}: {p['provider']} / {p['model']} ({p['key_display']})")
                    continue
                if cmd == "/setup":
                    run_setup_wizard(store, theme_manager, force_ascii=force_ascii)
                    continue
                if cmd == "/theme":
                    if not rest and console.rich_tty:
                        chosen, warn = console.pick_theme()
                        if chosen:
                            console.write_line(console.themes.fg("status_ok", f"{console.renderer.g.ok} Theme applied: {chosen.label} ({chosen.id})"))
                            if warn:
                                console.write_line(console.themes.fg("status_warn", warn))
                            _render_banner()
                    elif rest == "list":
                        for info in theme_manager.list_themes():
                            marks = ", ".join(k for k in ("active", "saved") if info[k])
                            console.write_line(f"  - {info['id']}" + (f" ({marks})" if marks else ""))
                    elif rest == "reset":
                        ch, w = theme_manager.reset()
                        console.write_line(console.themes.fg("status_ok", f"{console.renderer.g.ok} Theme reset to {ch.label} ({ch.id})."))
                        if w:
                            console.write_line(console.themes.fg("status_warn", w))
                        _render_banner()
                    elif rest == "reload":
                        try:
                            ch = theme_manager.reload()
                            console.write_line(console.themes.fg("status_ok", f"{console.renderer.g.ok} Reloaded theme {ch.label} ({ch.id})."))
                            _render_banner()
                        except ThemeError as exc:
                            console.write_line(console.themes.fg("status_err", str(exc)))
                    elif rest.startswith("new "):
                        nid = rest.split(None, 1)[1].strip()
                        try:
                            fp = theme_manager.create_custom(nid)
                            console.write_line(console.themes.fg("status_ok", f"{console.renderer.g.ok} Created custom theme: {fp}"))
                        except ThemeError as exc:
                            console.write_line(console.themes.fg("status_err", str(exc)))
                    elif rest:
                        try:
                            ch, w = theme_manager.apply(rest, persist=True)
                            console.write_line(console.themes.fg("status_ok", f"{console.renderer.g.ok} Theme applied: {ch.label} ({ch.id})."))
                            if w:
                                console.write_line(console.themes.fg("status_warn", w))
                            _render_banner()
                        except ThemeError as exc:
                            console.write_line(console.themes.fg("status_err", str(exc)))
                    continue
                if cmd == "/plan":
                    console.write_line(orch.build_review_packet(ws, max_diff_chars=3000))
                    continue
                if cmd == "/diff":
                    console.write_line(orch.build_review_packet(ws, max_diff_chars=6000))
                    continue
                if cmd == "/approve":
                    try:
                        pl = orch.approve_plan(by="human")
                        console.write_line(console.themes.fg("status_ok", f"Approved Plan #{pl['id']} -> executing."))
                    except ValueError as exc:
                        console.write_line(console.themes.fg("status_warn", str(exc)))
                    continue
                if cmd == "/planner-edit":
                    if rest.lower() in {"on", "off"}:
                        cfg.planner_edit = rest.lower() == "on"
                    console.write_line(f"planner_edit: {'on' if cfg.planner_edit else 'off'}")
                    continue
                if cmd == "/mode":
                    if rest in VALID_MODES:
                        cfg.mode = rest  # type: ignore[assignment]
                    console.write_line(f"mode: {cfg.mode}")
                    continue
                if cmd == "/roles":
                    for ag in orch.list_roles()["agents"]:
                        console.write_line(f"  - {ag['agent']}: {ag['role']}")
                    continue
                if cmd == "/status":
                    console.write_line(
                        f"theme={theme_manager.active.id} | mode={cfg.mode} | plan_phase={orch.phase} | planner_edit={'on' if cfg.planner_edit else 'off'}"
                    )
                    continue
                if cmd == "/help":
                    console.write_line("Type `/` to browse commands, or enter any task for the Planner/Worker loop.")
                    continue
                console.write_line(console.themes.fg("status_err", f"Unknown command: {cmd}"))
                continue

            console.write_line("")
            try:
                run_orchestrated_turn(
                    user_prompt=line,
                    runtime=rt,
                    orchestrator=orch,
                    workspace=ws,
                    store=store,
                    planner_profile=planner_prof,
                    worker_profile=worker_prof,
                    console=console,
                    planner_history=planner_history,
                    last_detail=last_detail,
                    require_approval=cfg.require_approval,
                )
            except Exception as exc:
                console.write_line(console.themes.fg("status_err", f"Error: {exc}"))
            console.write_line("")
    finally:
        watcher.stop()
        processes.kill_all()
    return 0
