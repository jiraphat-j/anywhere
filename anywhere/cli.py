"""Interactive CLI and headless runner for Anywhere."""

from __future__ import annotations

import argparse
import ctypes
import getpass
import json
import os
import shlex
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Sequence

from . import __version__
from .board import BoardMessage, MarkdownBoard
from .config import (
    VALID_MODES,
    VALID_SHELLS,
    VALID_TUNNELS,
    Config,
    PermissionMode,
    ShellKind,
    default_oauth_path,
    default_state_dir,
)
from .chat_runner import run_interactive_chat
from .control import ControlError, admin_request, remove_runtime_info, write_runtime_info
from .mcp import McpRuntime
from .oauth import OAuthStore, migrate_legacy_oauth_store
from .orchestrator import VALID_ROLES, PlanOrchestrator
from .providers import ProviderStore, run_setup_wizard
from .queue import OperatorQueue, QueueItem
from .server import AnywhereServer
from .themes import ThemeCliError, ThemeError, ThemeManager
from .tools.shell import ProcessManager, validate_sudo_password
from .tui import SERVER_SLASH_COMMANDS, TuiConsole
from .tunnel import TunnelError, TunnelHandle, start_tunnel
from .watcher import ChangeEvent, WorkspaceWatcher, format_relative_age
from .worker_runner import run_worker_loop
from .workspace import Workspace, WorkspaceError

_USE_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _USE_COLOR else text


def _configure_console() -> None:
    """Ensure UTF-8 output and Windows VT100 ANSI support when running interactively."""
    global _USE_COLOR
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    if os.name == "nt" and _USE_COLOR:
        try:
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
            mode = ctypes.c_uint32()
            if handle and kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                if not kernel32.SetConsoleMode(handle, mode.value | 0x0004):
                    _USE_COLOR = False
            else:
                _USE_COLOR = False
        except Exception:
            _USE_COLOR = False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="anywhere",
        description="Zero-dependency MCP + Gemini OAuth bridge for running AI agents on any VM or container.",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="Workspace directory root(s) to expose (default: current directory).",
    )
    parser.add_argument(
        "--mode",
        choices=VALID_MODES,
        default=None,
        help="Permission mode: ro | edit | full (default: full).",
    )
    parser.add_argument(
        "--shell",
        choices=VALID_SHELLS,
        default=None,
        help="Default exec_command shell: auto | powershell | pwsh | cmd | bash | zsh | wsl | sh (default: auto).",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Bind host (default: 127.0.0.1; use 0.0.0.0 inside containers).",
    )
    parser.add_argument("--port", type=int, default=None, help="Listen port (default: 8787).")
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=None,
        help="Background file watcher poll interval in seconds (default: 1.0).",
    )
    parser.add_argument(
        "--tunnel",
        choices=VALID_TUNNELS,
        default=None,
        help="HTTPS tunnel adapter: none | tailscale | cloudflared (default: none).",
    )
    parser.add_argument(
        "--auto-funnel",
        dest="auto_funnel",
        action="store_true",
        default=None,
        help="When using --tunnel tailscale, configure `tailscale funnel --bg --https=443 ...` automatically (default).",
    )
    parser.add_argument(
        "--no-auto-funnel",
        dest="auto_funnel",
        action="store_false",
        help="When using --tunnel tailscale, skip running `tailscale funnel` automatically (if managed manually/with sudo).",
    )
    parser.add_argument(
        "--keep-funnel",
        action="store_true",
        help="Keep Tailscale Funnel open after Anywhere exits (default: auto-close Funnel on exit).",
    )
    parser.add_argument("--url", default=None, help="Public HTTPS origin (e.g. https://vm.example.com) when behind reverse proxy/Tailscale.")
    parser.add_argument("--bearer", default=None, help="Optional static Bearer token for non-OAuth MCP clients.")
    parser.add_argument("--board-file", default=None, help="Shared Markdown board filename in workspace root (default: .anywhere-board.md).")
    parser.add_argument("--state-dir", default=None, help="State directory outside workspace (default: ~/.anywhere/<hash>).")
    parser.add_argument("--isolate-oauth", action="store_true", help="Keep paired OAuth tokens strictly per-workspace instead of sharing per HTTPS URL.")
    parser.add_argument("--allow-redirect-host", action="append", default=[], help="Extra allowed HTTPS OAuth callback host (repeatable).")
    parser.add_argument("--planner-edit", action="store_true", help="Allow role='planner' agents to edit files and run commands directly.")
    parser.add_argument("--require-approval", action="store_true", help="Require human `/approve` before Workers execute newly submitted plans.")
    parser.add_argument("--headless", action="store_true", help="Run non-interactively (ideal for Docker/systemd).")
    parser.add_argument(
        "--computer-use",
        action="store_true",
        help="Enable opt-in desktop vision & GUI control (screen_capture, list_windows, desktop_action). Requires a GUI session.",
    )
    parser.add_argument(
        "--allow-sudo",
        action="store_true",
        help="Enable opt-in elevated sudo execution for exec_command on Linux/macOS (prompts locally for VM password; kept in memory only).",
    )
    parser.add_argument(
        "--allow-insecure-local",
        action="store_true",
        help="Allow http://127.0.0.1 issuer for local testing without HTTPS.",
    )
    parser.add_argument("--theme", default=None, help="Theme ID: prism | frost | ember | <custom> (default: saved or prism).")
    parser.add_argument("--ascii", action="store_true", help="Force ASCII box-drawing and glyphs (for minimal VMs/locales).")
    parser.add_argument("--version", action="store_true", help="Print version and exit.")
    return parser


def parse_config(argv: Sequence[str] | None = None) -> tuple[argparse.Namespace, Config]:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.version:
        return args, Config.from_env()

    base = Config.from_env()
    roots = [Path(p).expanduser().resolve() for p in args.paths] if args.paths else base.roots
    mode: PermissionMode = args.mode or base.mode
    shell: ShellKind = args.shell or base.shell
    tunnel = args.tunnel or base.tunnel
    issuer = args.url.strip().rstrip("/") if args.url else base.issuer
    headless = bool(args.headless or base.headless)
    host = args.host or base.host
    port = args.port if args.port is not None else base.port
    bearer = args.bearer if args.bearer is not None else base.bearer_token
    board_file = args.board_file or base.board_file
    allow_insecure = bool(args.allow_insecure_local or base.allow_insecure_local)
    auto_funnel = base.auto_funnel if args.auto_funnel is None else bool(args.auto_funnel)
    keep_funnel = bool(args.keep_funnel or base.keep_funnel)
    computer_use = bool(args.computer_use or base.computer_use)
    allow_sudo = bool(args.allow_sudo or base.allow_sudo)
    poll_interval = args.poll_interval if args.poll_interval is not None else base.poll_interval
    state_dir = (
        Path(args.state_dir).expanduser().resolve()
        if args.state_dir
        else (default_state_dir(roots[0]) if args.paths else base.state_dir)
    )
    isolate_oauth = bool(args.isolate_oauth or args.state_dir or base.isolate_oauth)
    extra_hosts = tuple(
        list(base.extra_redirect_hosts)
        + [h.strip().lower() for h in args.allow_redirect_host if h and h.strip()]
    )
    planner_edit = bool(args.planner_edit or base.planner_edit)
    require_approval = bool(args.require_approval or base.require_approval)

    cfg = Config(
        roots=roots,
        mode=mode,
        host=host,
        port=port,
        issuer=issuer,
        tunnel=tunnel,
        auto_funnel=auto_funnel,
        keep_funnel=keep_funnel,
        bearer_token=bearer,
        state_dir=state_dir,
        board_file=board_file,
        headless=headless,
        poll_interval=poll_interval,
        shell=shell,
        computer_use=computer_use,
        allow_sudo=allow_sudo,
        allow_insecure_local=allow_insecure,
        isolate_oauth=isolate_oauth,
        extra_redirect_hosts=extra_hosts,
        planner_edit=planner_edit,
        require_approval=require_approval,
    )
    return args, cfg


def _print_banner(
    cfg: Config,
    workspace: Workspace,
    local_port: int,
    tunnel_handle: TunnelHandle | None,
    oauth: OAuthStore | None,
    initial_pin: dict[str, str] | None,
    processes: ProcessManager | None = None,
    orchestrator: PlanOrchestrator | None = None,
    console: TuiConsole | None = None,
) -> None:
    mcp_url = tunnel_handle.mcp_url if tunnel_handle is not None else f"http://{cfg.host}:{local_port}/mcp"
    tunnel_label = cfg.tunnel if tunnel_handle is not None else "off"
    extra_note = ""
    if initial_pin is not None:
        extra_note = f"Pairing {initial_pin['pin']} (label={initial_pin['label']}, valid 5m; /pair for more)"
    elif tunnel_handle is None and not cfg.bearer_token:
        extra_note = "No HTTPS URL configured (pass --tunnel tailscale or --url https://...)"

    planner_label = "unassigned"
    worker_label = "none"
    if orchestrator is not None:
        agents = orchestrator.list_roles().get("agents", [])
        planners = [a["agent"] for a in agents if a["role"] == "planner"]
        workers = [a["agent"] for a in agents if a["role"] == "worker"]
        if planners:
            planner_label = f"{planners[0]} · {'editable' if cfg.planner_edit else 'read-only'}"
        if workers:
            worker_label = f"{workers[0]} × {len(workers)}" if len(workers) > 1 else workers[0]

    if console is not None:
        lines = console.renderer.render_startup_card(
            version=__version__,
            workspace=str(workspace.primary_root),
            mode=cfg.mode,
            mcp_url=mcp_url,
            mcp_online=True,
            tunnel=tunnel_label,
            planner_label=planner_label,
            worker_label=worker_label,
            extra_notice=extra_note,
        )
        console.write_lines(lines)
        if tunnel_handle is not None and tunnel_handle.note:
            console.write_line(console.themes.fg("text_muted", f"  Ingress   {tunnel_handle.note}"))
        if oauth is not None:
            console.write_line(console.themes.fg("text_muted", f"  Paired    {len(oauth.list_clients())} OAuth client(s) · type / for commands"))
        elif cfg.bearer_token:
            console.write_line(console.themes.fg("text_muted", "  Auth      Static Bearer token enabled"))
        console.write_line("")
        return

    print(_c("1;36", f"Anywhere v{__version__}") + _c("90", " — AI-Agent MCP Bridge"))
    print(f"  Workspace : {workspace.primary_root}")
    print(f"  Mode      : {_c('1;33', cfg.mode)}")
    print(f"  MCP URL   : {mcp_url}")
    if extra_note:
        print(f"  {extra_note}")
    print("", flush=True)


def _split_target_message(raw_text: str) -> tuple[str, str]:
    text = raw_text.strip()
    if text.startswith("@"):
        first, _, rest = text[1:].partition(" ")
        if first and rest.strip():
            return first.strip(), rest.strip()
    return "all", text


def _print_queue_items(items: list[QueueItem]) -> None:
    if not items:
        print("Operator queue is empty.")
        return
    for item in items:
        claim = f" claimed={item.claimed_by}" if item.claimed_by else ""
        note = f" | note: {item.note}" if item.note else ""
        print(
            f"  #{item.id} [{item.kind.upper()}] ({item.status}) {item.sender} -> {item.to} "
            f"[{format_relative_age(item.created_epoch)}{claim}]{note}: {item.message}"
        )


def _configure_sudo_interactive(processes: ProcessManager, *, headless: bool) -> bool:
    """Verify passwordless sudo or prompt locally (3 attempts max) for the VM sudo password."""
    if os.name == "nt":
        print(_c("31", "Error: --allow-sudo / /sudo is only supported on Linux and macOS."), file=sys.stderr)
        return False

    ok, reason = validate_sudo_password(None)
    if ok:
        processes.set_sudo_passwordless(is_root=(reason == "running as root"))
        return True

    if headless or not sys.stdin.isatty():
        print(
            _c(
                "31",
                "Startup error: --allow-sudo in --headless mode requires passwordless sudo (NOPASSWD in /etc/sudoers.d/...) "
                "or interactive startup to enter the VM password.",
            ),
            file=sys.stderr,
        )
        return False

    for _attempt in range(3):
        try:
            pw = getpass.getpass("VM sudo password (kept in memory only, never sent to AI): ")
        except (KeyboardInterrupt, EOFError):
            print("")
            return False
        if not pw:
            print("Cancelled.")
            return False
        ok, err = validate_sudo_password(pw)
        if ok:
            processes.set_sudo_password(pw)
            return True
        print(_c("31", f"Sudo verification failed ({err}). Try again."))

    print(_c("31", "Too many failed sudo password attempts."), file=sys.stderr)
    return False


def _handle_slash_command(
    raw_line: str,
    *,
    cfg: Config,
    oauth: OAuthStore | None,
    watcher: WorkspaceWatcher,
    board: MarkdownBoard,
    queue: OperatorQueue,
    orchestrator: PlanOrchestrator | None = None,
    processes: ProcessManager | None = None,
    server: AnywhereServer | None = None,
    theme_manager: ThemeManager | None = None,
    console: TuiConsole | None = None,
    on_theme_applied: Callable[[], None] | None = None,
    on_workspace_switch: Callable[[list[Path]], list[Path]] | None = None,
) -> bool:
    """Handle one interactive slash command. Returns False when `/quit` is requested."""
    line = raw_line.strip()
    if not line:
        return True

    head = line.split(None, 1)
    cmd = head[0].lower()
    raw_rest = head[1].strip() if len(head) > 1 else ""

    if cmd == "/say":
        if not raw_rest:
            print("Usage: /say [@agent] <message>")
            return True
        target, text = _split_target_message(raw_rest)
        msg = board.post(sender="human", message=text, to=target)
        print(_c("32", f"Posted #{msg.id} to {board.path.name} (-> {target})"))
        return True

    if cmd == "/steer":
        if not raw_rest:
            print("Usage: /steer [@agent] <instruction>")
            return True
        target, text = _split_target_message(raw_rest)
        item = queue.add(kind="steer", message=text, to=target, sender="human")
        print(_c("1;33", f"Steer #{item.id} armed for {item.to} — injects on next AI tool call."))
        return True

    if cmd == "/queue":
        if not raw_rest or raw_rest.lower() == "list":
            _print_queue_items(queue.list_items(include_done=False))
            return True
        if raw_rest.lower() in {"all", "list all"}:
            _print_queue_items(queue.list_items(include_done=True))
            return True
        if raw_rest.lower() == "clear":
            cleared = queue.clear_pending()
            print(_c("33", f"Cancelled {cleared} pending queue/steer item(s)."))
            return True
        sub_parts = raw_rest.split(None, 1)
        if sub_parts[0].lower() == "cancel":
            if len(sub_parts) < 2 or not sub_parts[1].strip().isdigit():
                print("Usage: /queue cancel <id>")
                return True
            try:
                item = queue.cancel(int(sub_parts[1].strip()))
                print(_c("33", f"Cancelled #{item.id} ({item.kind})."))
            except KeyError as exc:
                print(_c("31", str(exc)))
            return True
        target, text = _split_target_message(raw_rest)
        item = queue.add(kind="queue", message=text, to=target, sender="human")
        print(_c("32", f"Queued #{item.id} for {item.to} (AI claims via operator_queue)."))
        return True

    try:
        parts = shlex.split(line)
    except ValueError as exc:
        print(_c("31", f"Parse error: {exc}"))
        return True

    cmd = parts[0].lower()
    args = parts[1:]

    if cmd in {"/quit", "/exit", "/q"}:
        return False

    if cmd == "/help":
        print(
            "Slash commands:\n"
            "  /planner <agent>       Designate an agent as read-only Planner (token-saving mode)\n"
            "  /worker <agent>        Designate an agent as executing Worker\n"
            "  /role <agent> <role>   Assign role (planner|worker|reviewer|general)\n"
            "  /roles                 List agent roles\n"
            "  /plan                  Show current Orchestrator plan & review summary\n"
            "  /approve               Approve a plan waiting in awaiting_approval\n"
            "  /planner-edit [on|off] Allow/restrict Planner direct file edits & shell commands\n"
            "  /steer [@agent] <msg>  Inject urgent live steering into AI's next tool result\n"
            "  /queue [@agent] <msg>  Queue a follow-up task for AI to pull when ready\n"
            "  /queue [list|all|cancel <id>|clear]  Inspect or cancel queued inputs\n"
            "  /pair [label]          Open a 5m pairing window for another Gemini chat\n"
            "  /pair manual [label]   Generate Client ID, Secret, and Pairing Code\n"
            "  /lock                  Close any open pairing window immediately\n"
            "  /mode ro|edit|full     Switch permission mode live\n"
            "  /desktop [on|off]      Toggle opt-in desktop vision & GUI control live\n"
            "  /sudo [on|off]         Toggle opt-in elevated sudo execution live\n"
            "  /workspace [path...]   Show or switch active workspace folder(s) live (alias: /cd)\n"
            "  /clients               List paired OAuth clients and active agents\n"
            "  /revoke <id|all>       Revoke a paired client or all clients\n"
            "  /changes [n]           Show last N workspace file changes\n"
            "  /board [n]             Show last N messages from the Markdown board\n"
            "  /say [@agent] <msg>    Post a human operator message to the board\n"
            "  /status                Print current runtime summary\n"
            "  /quit                  Stop Anywhere cleanly"
        )
        return True

    if cmd in {"/workspace", "/cd"}:
        def _ws_emit(tok: str, msg: str) -> None:
            if console is not None:
                console.write_line(console.themes.fg(tok, msg))
            else:
                print(msg)

        if not args:
            roots = watcher._workspace.roots
            if len(roots) == 1:
                _ws_emit("text_primary", f"Workspace: {roots[0].path}")
            else:
                _ws_emit("text_primary", "Workspaces:")
                for r in roots:
                    _ws_emit("text_muted", f"  - {r.name}: {r.path}")
            return True

        primary = watcher._workspace.primary_root
        candidates: list[Path] = []
        for raw_arg in args:
            p = Path(raw_arg).expanduser()
            candidates.append(p if p.is_absolute() else (primary / p))
        try:
            if on_workspace_switch is not None:
                updated_paths = on_workspace_switch(candidates)
            else:
                updated_roots = watcher._workspace.set_roots(candidates)
                updated_paths = [r.path for r in updated_roots]
                cfg.roots = updated_paths
            ok_icon = f"{console.renderer.g.ok} " if console is not None else ""
            if len(updated_paths) == 1:
                _ws_emit("status_ok", f"{ok_icon}Workspace switched to: {updated_paths[0]}")
            else:
                _ws_emit("status_ok", f"{ok_icon}Workspaces switched ({len(updated_paths)}): " + ", ".join(str(p) for p in updated_paths))
        except (WorkspaceError, OSError) as exc:
            _ws_emit("status_err", f"Cannot switch workspace: {exc}")
        return True

    if cmd == "/theme":
        mgr = theme_manager or ThemeManager()

        def _emit_ok(msg: str) -> None:
            if console is not None:
                console.write_line(console.themes.fg("status_ok", f"{console.renderer.g.ok} {msg}"))
            else:
                print(msg)

        def _emit_warn(msg: str) -> None:
            if console is not None:
                console.write_line(console.themes.fg("status_warn", msg))
            else:
                print(msg)

        def _emit_err(msg: str) -> None:
            if console is not None:
                console.write_line(console.themes.fg("status_err", msg))
            else:
                print(msg)

        if not args:
            if console is not None and console.rich_tty:
                chosen, warn = console.pick_theme()
                if chosen is not None:
                    _emit_ok(f"Theme applied: {chosen.label} ({chosen.id})")
                    if warn:
                        _emit_warn(warn)
                    if on_theme_applied is not None:
                        on_theme_applied()
                else:
                    console.write_line(console.themes.fg("text_muted", "Theme selection cancelled."))
            else:
                for info in mgr.list_themes():
                    marks = ", ".join(k for k in ("active", "saved") if info[k])
                    print(f"  - {info['id']}" + (f" ({marks})" if marks else ""))
            return True
        sub = args[0].lower()
        if sub == "list":
            for info in mgr.list_themes():
                marks = ", ".join(k for k in ("active", "saved") if info[k])
                print(f"  - {info['id']}" + (f" ({marks})" if marks else ""))
            return True
        if sub == "reset":
            chosen, warn = mgr.reset()
            _emit_ok(f"Theme reset to {chosen.label} ({chosen.id}).")
            if warn:
                _emit_warn(warn)
            if on_theme_applied is not None:
                on_theme_applied()
            return True
        if sub == "reload":
            try:
                chosen = mgr.reload()
                _emit_ok(f"Reloaded theme {chosen.label} ({chosen.id}).")
                if on_theme_applied is not None:
                    on_theme_applied()
            except ThemeError as exc:
                _emit_err(str(exc))
            return True
        if sub == "new":
            if len(args) < 2:
                print("Usage: /theme new <id>")
                return True
            try:
                fp = mgr.create_custom(args[1])
                _emit_ok(f"Created custom theme: {fp} (activate with /theme {args[1].lower()})")
            except ThemeError as exc:
                _emit_err(str(exc))
            return True
        try:
            chosen, warn = mgr.apply(sub, persist=True)
            _emit_ok(f"Theme applied: {chosen.label} ({chosen.id}).")
            if warn:
                _emit_warn(warn)
            if on_theme_applied is not None:
                on_theme_applied()
        except ThemeError as exc:
            _emit_err(str(exc))
        return True

    if cmd == "/planner":
        if orchestrator is None:
            print("Orchestrator unavailable.")
            return True
        if not args:
            print("Usage: /planner <agent>")
            return True
        info = orchestrator.set_role(args[0], "planner", by="human")
        print(_c("32", f"Role set: `{info['agent']}` -> planner (read-only + plan/review; /planner-edit on to override)"))
        return True

    if cmd == "/worker":
        if orchestrator is None:
            print("Orchestrator unavailable.")
            return True
        if not args:
            print("Usage: /worker <agent>")
            return True
        info = orchestrator.set_role(args[0], "worker", by="human")
        print(_c("32", f"Role set: `{info['agent']}` -> worker"))
        return True

    if cmd == "/role":
        if orchestrator is None:
            print("Orchestrator unavailable.")
            return True
        if len(args) < 2:
            print(f"Usage: /role <agent> <{'|'.join(VALID_ROLES)}> [note]")
            return True
        try:
            info = orchestrator.set_role(args[0], args[1], by="human", note=" ".join(args[2:]))
            print(_c("32", f"Assigned role `{info['role']}` to `{info['agent']}`."))
        except ValueError as exc:
            print(_c("31", str(exc)))
        return True

    if cmd == "/roles":
        if orchestrator is None:
            print("Orchestrator unavailable.")
            return True
        known = [a["agent"] for a in board.list_agents()]
        snap = orchestrator.list_roles(known_agents=known)
        if not snap["agents"]:
            print("No agent roles assigned yet (default: general).")
            return True
        for ag in snap["agents"]:
            print(f"  - {ag['agent']}: {ag['role']} (by {ag['assigned_by']})")
        return True

    if cmd == "/plan":
        if orchestrator is None:
            print("Orchestrator unavailable.")
            return True
        print(orchestrator.build_review_packet(watcher._workspace, max_diff_chars=2500))
        return True

    if cmd == "/approve":
        if orchestrator is None:
            print("Orchestrator unavailable.")
            return True
        try:
            plan = orchestrator.approve_plan(by="human")
            print(_c("32", f"Approved Plan #{plan['id']} -> executing."))
        except ValueError as exc:
            print(_c("33", str(exc)))
        return True

    if cmd == "/planner-edit":
        if not args:
            print(f"planner_edit is currently {'on' if cfg.planner_edit else 'off'}. Usage: /planner-edit on|off")
            return True
        choice = args[0].lower()
        if choice not in {"on", "off"}:
            print("Usage: /planner-edit on|off")
            return True
        cfg.planner_edit = choice == "on"
        print(_c("32" if cfg.planner_edit else "33", f"planner_edit: {'ENABLED' if cfg.planner_edit else 'DISABLED (Planner read-only)'}"))
        return True

    if cmd == "/mode":
        if not args or args[0] not in VALID_MODES:
            print(f"Current mode: {cfg.mode}. Usage: /mode ro|edit|full")
            return True
        cfg.mode = args[0]  # type: ignore[assignment]
        print(_c("32", f"Permission mode switched to: {cfg.mode}"))
        return True

    if cmd == "/desktop":
        if not args:
            state = "on" if cfg.computer_use else "off"
            print(f"Desktop computer use is currently {state}. Usage: /desktop on|off")
            return True
        choice = args[0].lower()
        if choice not in {"on", "off"}:
            print("Usage: /desktop on|off")
            return True
        cfg.computer_use = choice == "on"
        badge = _c("32", "ENABLED") if cfg.computer_use else _c("33", "DISABLED")
        print(f"Desktop computer use: {badge}")
        return True

    if cmd == "/sudo":
        if not args:
            mode_note = f" ({processes.sudo_mode})" if (cfg.allow_sudo and processes is not None) else ""
            state = f"enabled{mode_note}" if cfg.allow_sudo else "disabled"
            print(f"Elevated sudo is currently {state}. Usage: /sudo on|off")
            return True
        choice = args[0].lower()
        if choice not in {"on", "off"}:
            print("Usage: /sudo on|off")
            return True
        if choice == "off":
            cfg.allow_sudo = False
            if processes is not None:
                processes.clear_sudo()
            print(_c("33", "Elevated sudo: DISABLED (credentials wiped from memory)"))
            return True
        if processes is None:
            print(_c("31", "ProcessManager unavailable."))
            return True
        if _configure_sudo_interactive(processes, headless=False):
            cfg.allow_sudo = True
            print(_c("32", f"Elevated sudo: ENABLED ({processes.sudo_mode}; VM password never sent to AI)"))
        else:
            cfg.allow_sudo = False
            processes.clear_sudo()
            print(_c("33", "Elevated sudo remains DISABLED."))
        return True

    if cmd == "/lock":
        if oauth is None:
            print("OAuth is inactive.")
            return True
        closed = oauth.disarm()
        print(_c("32", "Pairing window locked (closed).") if closed else "Pairing window was already closed.")
        return True

    if cmd == "/pair":
        if oauth is None:
            print(_c("33", "OAuth is inactive (no HTTPS issuer). Start with --tunnel tailscale, --tunnel cloudflared, or --url https://..."))
            return True
        if args and args[0].lower() in {"close", "cancel", "lock"}:
            closed = oauth.disarm()
            print(_c("32", "Pairing window locked (closed).") if closed else "Pairing window was already closed.")
            return True
        manual = False
        label: str | None = None
        if args and args[0].lower() == "manual":
            manual = True
            label = args[1] if len(args) > 1 else None
        elif args:
            label = args[0]
        res = oauth.arm(label=label, manual=manual)
        print(_c("1;35", f"Pairing code ({res['label']}, valid 5m): {res['pin']}"))
        if manual:
            print(f"  Client ID    : {res['client_id']}")
            print(f"  Client Secret: {res['client_secret']}")
        return True

    if cmd == "/clients":
        if oauth is not None:
            clients = oauth.list_clients()
            print(f"Paired OAuth clients ({len(clients)}):")
            for c in clients:
                print(
                    f"  - {c['label']} (id={c['client_id'][:10]}... access={'active' if c['access_active'] else 'expired'})"
                )
        agents = board.list_agents()
        print(f"Known MCP agents ({len(agents)}):")
        for a in agents:
            print(f"  - {a['agent']} ({a['age']}, last={a['last_action']})")
        return True

    if cmd == "/revoke":
        if oauth is None:
            print("OAuth is inactive.")
            return True
        target = args[0] if args else "all"
        removed = oauth.revoke(target)
        print(f"Revoked {removed} client(s) matching {target!r}.")
        return True

    if cmd == "/changes":
        limit = int(args[0]) if args and args[0].isdigit() else 15
        rev, events = watcher.get_changes(limit=limit)
        print(f"Workspace rev={rev} ({len(events)} recent change(s)):")
        for ev in events:
            print(
                f"  rev {ev.rev}: {ev.event.upper()} {ev.rel_path} "
                f"({ev.timestamp_iso}, {format_relative_age(ev.timestamp_epoch)}, by {ev.actor}) {ev.summary}"
            )
        return True

    if cmd == "/board":
        limit = int(args[0]) if args and args[0].isdigit() else 10
        msgs = board.read(limit=limit)
        if not msgs:
            print("Board is empty.")
            return True
        for m in msgs:
            print(f"  #{m.id} [{m.timestamp_iso}] {m.sender} -> {m.to}: {m.message}")
        return True

    if cmd == "/status":
        q_counts = queue.counts()
        sudo_state = processes.sudo_mode if (cfg.allow_sudo and processes is not None) else ("on" if cfg.allow_sudo else "off")
        pairing_state = ("open" if oauth.is_pairing_active() else "closed") if oauth is not None else "off"
        probes_part = f" | blocked_probes={server.blocked_probes}" if server is not None else ""
        print(
            f"Mode={cfg.mode} | desktop={'on' if cfg.computer_use else 'off'} | sudo={sudo_state} | "
            f"pairing={pairing_state} | rev={watcher.rev} | board_msgs={board.latest_id} | "
            f"steers={q_counts['pending_steers']} | queue={q_counts['pending_queue']} | "
            f"oauth_clients={len(oauth.list_clients()) if oauth else 0}{probes_part}"
        )
        return True

    print(f"Unknown command: {cmd}. Type /help for commands.")
    return True


def _build_ctl_parser() -> argparse.ArgumentParser:
    ctl_parser = argparse.ArgumentParser(
        prog="anywhere ctl",
        description="Control a running Anywhere server (ideal for --headless, systemd, or Docker).",
    )
    ctl_parser.add_argument("--state-dir", default=None, help="State directory containing runtime.json.")
    ctl_parser.add_argument("--root", default=None, help="Workspace root used to locate default state dir.")
    ctl_parser.add_argument("--json", action="store_true", help="Output raw JSON.")

    common_sub = argparse.ArgumentParser(add_help=False)
    common_sub.add_argument("--state-dir", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    common_sub.add_argument("--root", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    common_sub.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    sub = ctl_parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", parents=[common_sub], help="Show running server status.")

    p_pair = sub.add_parser("pair", parents=[common_sub], help="Open a 5m pairing window for a Gemini client.")
    p_pair.add_argument("label", nargs="?", default=None, help="Optional client label (e.g. gemini-2).")
    p_pair.add_argument("--manual", action="store_true", help="Generate manual Client ID, Secret, and Pairing Code.")

    p_mode = sub.add_parser("mode", parents=[common_sub], help="Switch permission mode live.")
    p_mode.add_argument("mode", choices=VALID_MODES, help="New permission mode: ro | edit | full.")

    p_desktop = sub.add_parser("desktop", parents=[common_sub], help="Enable, disable, or inspect opt-in computer use.")
    p_desktop.add_argument("state", nargs="?", choices=["on", "off"], default=None, help="Set 'on' or 'off' (omit to inspect).")

    sub.add_parser("clients", parents=[common_sub], help="List paired OAuth clients and known MCP agents.")

    p_revoke = sub.add_parser("revoke", parents=[common_sub], help="Revoke one or all paired OAuth clients.")
    p_revoke.add_argument("target", nargs="?", default="all", help="Client ID, prefix, label, or 'all' (default: all).")

    p_changes = sub.add_parser("changes", parents=[common_sub], help="Show recent workspace file changes.")
    p_changes.add_argument("limit", nargs="?", type=int, default=15, help="Max events to show (default: 15).")

    p_board = sub.add_parser("board", parents=[common_sub], help="Show recent Markdown board messages.")
    p_board.add_argument("limit", nargs="?", type=int, default=10, help="Max messages to show (default: 10).")

    p_say = sub.add_parser("say", parents=[common_sub], help="Post a human message onto the Markdown board.")
    p_say.add_argument("--to", default="all", help="Recipient agent name or 'all' (default: all).")
    p_say.add_argument("message", nargs="+", help="Message text to post.")

    p_steer = sub.add_parser(
        "steer",
        parents=[common_sub],
        help="Send an urgent live steering instruction injected on the AI's next tool call.",
    )
    p_steer.add_argument("--to", default="all", help="Target agent name or 'all' (default: all).")
    p_steer.add_argument("message", nargs="+", help="Steering instruction text.")

    p_queue = sub.add_parser(
        "queue",
        parents=[common_sub],
        help="Add, list, or cancel queued follow-up tasks for the AI.",
    )
    p_queue.add_argument("--to", default="all", help="Target agent name or 'all' (default: all).")
    p_queue.add_argument("--list", action="store_true", help="List active steer/queue items.")
    p_queue.add_argument("--all", action="store_true", dest="include_done", help="Include done/cancelled items when listing.")
    p_queue.add_argument("--cancel", type=int, default=None, help="Cancel item by ID.")
    p_queue.add_argument("--clear", action="store_true", help="Cancel all pending items.")
    p_queue.add_argument("message", nargs="*", help="Task text to queue (omit to list).")

    sub.add_parser("plan", parents=[common_sub], help="Show active Orchestrator plan and compact review packet.")
    sub.add_parser("approve", parents=[common_sub], help="Approve a plan awaiting human approval.")
    sub.add_parser("roles", parents=[common_sub], help="List assigned agent roles.")

    p_role = sub.add_parser("role", parents=[common_sub], help="Assign a role to an agent.")
    p_role.add_argument("agent", help="Agent name (e.g. planner-1, worker-1).")
    p_role.add_argument("role", choices=VALID_ROLES, help="Role: planner | worker | reviewer | general.")
    p_role.add_argument("note", nargs="*", default=[], help="Optional scope note.")

    return ctl_parser


def _resolve_ctl_state_dir(args: argparse.Namespace) -> Path:
    explicit_state = getattr(args, "state_dir", None)
    if explicit_state:
        return Path(explicit_state).expanduser().resolve()
    explicit_root = getattr(args, "root", None)
    if explicit_root:
        return default_state_dir(Path(explicit_root).expanduser().resolve())
    return Config.from_env().state_dir


def _main_ctl(argv: Sequence[str]) -> int:
    parser = _build_ctl_parser()
    args = parser.parse_args(argv)
    state_dir = _resolve_ctl_state_dir(args)
    as_json = bool(getattr(args, "json", False))

    try:
        cmd = args.command
        if cmd == "status":
            data = admin_request(state_dir, "GET", "/_admin/status")
            if as_json:
                print(json.dumps(data, indent=2))
            else:
                print(
                    f"Anywhere v{data['version']} | mode={data['mode']} | rev={data['rev']} | "
                    f"board_msgs={data['board_msgs']} | oauth_clients={data['oauth_clients']} | "
                    f"known_agents={data['known_agents']}"
                )
                q_counts = data.get("queue_counts") or {}
                if any(q_counts.values()):
                    print(
                        f"  Queue     : pending_steers={q_counts.get('pending_steers', 0)}, "
                        f"pending_queue={q_counts.get('pending_queue', 0)}, "
                        f"in_progress={q_counts.get('in_progress', 0)}"
                    )
                print(f"  Workspace : {data['workspace']}")
                if data.get("shell"):
                    avail = ", ".join(data.get("available_shells", []))
                    print(f"  Shell     : {data['shell']}" + (f" (available: {avail})" if avail else ""))
                print(f"  Desktop   : {'enabled' if data.get('computer_use') else 'disabled'}")
                print(f"  Listen    : http://{data['host']}:{data['port']}")
                if data.get("mcp_url"):
                    print(f"  MCP URL   : {data['mcp_url']}")
            return 0

        if cmd == "pair":
            data = admin_request(
                state_dir,
                "POST",
                "/_admin/pair",
                {"label": args.label, "manual": bool(args.manual)},
            )
            if as_json:
                print(json.dumps(data, indent=2))
            else:
                print(f"Pairing code ({data['label']}, valid {data['expires_in']}s): {data['pin']}")
                if data.get("mcp_url"):
                    print(f"  MCP URL      : {data['mcp_url']}")
                if args.manual:
                    print(f"  Client ID    : {data['client_id']}")
                    print(f"  Client Secret: {data['client_secret']}")
            return 0

        if cmd == "mode":
            data = admin_request(state_dir, "POST", "/_admin/mode", {"mode": args.mode})
            if as_json:
                print(json.dumps(data, indent=2))
            else:
                print(f"Permission mode switched to: {data['mode']}")
            return 0

        if cmd == "desktop":
            if args.state is None:
                data = admin_request(state_dir, "GET", "/_admin/status")
                enabled = bool(data.get("computer_use"))
                if as_json:
                    print(json.dumps({"computer_use": enabled}, indent=2))
                else:
                    print(f"Desktop computer use: {'enabled' if enabled else 'disabled'}")
                return 0
            data = admin_request(
                state_dir,
                "POST",
                "/_admin/desktop",
                {"enabled": args.state == "on"},
            )
            if as_json:
                print(json.dumps(data, indent=2))
            else:
                print(f"Desktop computer use: {'enabled' if data['computer_use'] else 'disabled'}")
            return 0

        if cmd == "clients":
            data = admin_request(state_dir, "GET", "/_admin/clients")
            if as_json:
                print(json.dumps(data, indent=2))
            else:
                oauth_clients = data.get("oauth_clients", [])
                print(f"Paired OAuth clients ({len(oauth_clients)}):")
                for c in oauth_clients:
                    print(
                        f"  - {c['label']} (id={c['client_id'][:10]}... "
                        f"access={'active' if c['access_active'] else 'expired'})"
                    )
                agents = data.get("known_agents", [])
                print(f"Known MCP agents ({len(agents)}):")
                for a in agents:
                    print(f"  - {a['agent']} ({a['age']}, last={a['last_action']})")
            return 0

        if cmd == "revoke":
            data = admin_request(state_dir, "POST", "/_admin/revoke", {"target": args.target})
            if as_json:
                print(json.dumps(data, indent=2))
            else:
                print(f"Revoked {data['removed']} client(s) matching {data['target']!r}.")
            return 0

        if cmd == "changes":
            limit = max(1, min(200, int(args.limit)))
            data = admin_request(state_dir, "GET", f"/_admin/changes?limit={limit}")
            if as_json:
                print(json.dumps(data, indent=2))
            else:
                events = data.get("events", [])
                print(f"Workspace rev={data['rev']} ({len(events)} recent change(s)):")
                for ev in events:
                    print(
                        f"  rev {ev['rev']}: {str(ev['event']).upper()} {ev['path']} "
                        f"({ev['timestamp']}, {ev['age']}, by {ev['actor']}) {ev['summary']}"
                    )
            return 0

        if cmd == "board":
            limit = max(1, min(100, int(args.limit)))
            data = admin_request(state_dir, "GET", f"/_admin/board?limit={limit}")
            if as_json:
                print(json.dumps(data, indent=2))
            else:
                msgs = data.get("messages", [])
                if not msgs:
                    print("Board is empty.")
                else:
                    for m in msgs:
                        print(f"  #{m['id']} [{m['timestamp']}] {m['from']} -> {m['to']}: {m['message']}")
            return 0

        if cmd == "say":
            text = " ".join(args.message).strip()
            data = admin_request(
                state_dir,
                "POST",
                "/_admin/say",
                {"message": text, "to": args.to, "sender": "human"},
            )
            if as_json:
                print(json.dumps(data, indent=2))
            else:
                msg = data["message"]
                print(f"Posted #{msg['id']} to {data['board_file']}")
            return 0

        if cmd == "steer":
            text = " ".join(args.message).strip()
            data = admin_request(
                state_dir,
                "POST",
                "/_admin/steer",
                {"message": text, "to": args.to, "sender": "human"},
            )
            if as_json:
                print(json.dumps(data, indent=2))
            else:
                item = data["item"]
                print(f"Steer #{item['id']} armed for {item['to']} — injects on next AI tool call.")
            return 0

        if cmd == "queue":
            if args.cancel is not None:
                data = admin_request(state_dir, "POST", "/_admin/queue/cancel", {"id": args.cancel})
                if as_json:
                    print(json.dumps(data, indent=2))
                else:
                    item = data["item"]
                    print(f"Cancelled #{item['id']} ({item['kind']}).")
                return 0
            if args.clear:
                data = admin_request(state_dir, "POST", "/_admin/queue/cancel", {"clear_all": True})
                if as_json:
                    print(json.dumps(data, indent=2))
                else:
                    print(f"Cancelled {data['cleared']} pending item(s).")
                return 0
            if args.message and not args.list:
                text = " ".join(args.message).strip()
                data = admin_request(
                    state_dir,
                    "POST",
                    "/_admin/queue",
                    {"message": text, "to": args.to, "sender": "human"},
                )
                if as_json:
                    print(json.dumps(data, indent=2))
                else:
                    item = data["item"]
                    print(f"Queued #{item['id']} for {item['to']}.")
                return 0

            inc = "1" if args.include_done else "0"
            data = admin_request(state_dir, "GET", f"/_admin/queue?include_done={inc}")
            if as_json:
                print(json.dumps(data, indent=2))
            else:
                items = data.get("items", [])
                if not items:
                    print("Operator queue is empty.")
                else:
                    for it in items:
                        claim = f" claimed={it['claimed_by']}" if it.get("claimed_by") else ""
                        note = f" | note: {it['note']}" if it.get("note") else ""
                        print(
                            f"  #{it['id']} [{str(it['kind']).upper()}] ({it['status']}) "
                            f"{it['sender']} -> {it['to']} [{it['age']}{claim}]{note}: {it['message']}"
                        )
            return 0

        if cmd == "plan":
            data = admin_request(state_dir, "GET", "/_admin/plan")
            if as_json:
                print(json.dumps(data, indent=2))
            else:
                print(data.get("packet", "No active plan."))
            return 0

        if cmd == "approve":
            data = admin_request(state_dir, "POST", "/_admin/plan/approve", {"by": "human"})
            if as_json:
                print(json.dumps(data, indent=2))
            else:
                print(f"Approved Plan #{data['plan']['id']} -> {data['plan']['phase']}.")
            return 0

        if cmd == "roles":
            data = admin_request(state_dir, "GET", "/_admin/roles")
            if as_json:
                print(json.dumps(data, indent=2))
            else:
                agents = data.get("agents", [])
                if not agents:
                    print("No agent roles assigned.")
                else:
                    for ag in agents:
                        print(f"  - {ag['agent']}: {ag['role']} (by {ag['assigned_by']})")
            return 0

        if cmd == "role":
            data = admin_request(
                state_dir,
                "POST",
                "/_admin/roles",
                {"agent": args.agent, "role": args.role, "note": " ".join(args.note)},
            )
            if as_json:
                print(json.dumps(data, indent=2))
            else:
                print(f"Assigned role `{data['role']}` to `{data['agent']}`.")
            return 0

    except ControlError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    return 0


def _main_worker(argv: Sequence[str]) -> int:
    wp = argparse.ArgumentParser(
        prog="anywhere worker",
        description="Hybrid local Worker loop: execute Planner steps via an external CLI (--cmd) or OpenAI-compatible HTTP API (--model).",
    )
    wp.add_argument("--name", default="worker-1", help="Worker agent label (default: worker-1).")
    wp.add_argument("--profile", default=None, help="Saved provider profile name from `anywhere setup` (default: default_worker).")
    wp.add_argument("--providers-file", default=None, help="Optional custom providers.json path.")
    wp.add_argument("--state-dir", default=None, help="State directory containing runtime.json.")
    wp.add_argument("--root", default=None, help="Workspace root used to locate default state dir.")
    wp.add_argument("--cmd", default=None, help="External CLI command template (supports {prompt_file}, {step_json}, {workspace}, {step_id}, {title}).")
    wp.add_argument("--model", default=None, help="Model name for OpenAI-compatible/Anthropic endpoint.")
    wp.add_argument("--base-url", default=None, help="Base URL for LLM API endpoint.")
    wp.add_argument("--protocol", choices=["openai", "anthropic"], default=None, help="LLM API protocol override.")
    wp.add_argument("--api-key-env", default="OPENAI_API_KEY", help="Env var holding API key (default: OPENAI_API_KEY).")
    wp.add_argument("--once", action="store_true", help="Claim and execute at most one ready step, then exit.")
    wp.add_argument("--poll-wait", type=float, default=15.0, help="Long-poll wait seconds between claims (default: 15).")
    wp.add_argument("--max-turns", type=int, default=20, help="Max LLM tool turns per step (default: 20).")
    wp.add_argument("--timeout", type=float, default=120.0, help="Timeout per command/API call in seconds (default: 120).")
    args = wp.parse_args(argv)
    state_dir = _resolve_ctl_state_dir(args)
    try:
        return run_worker_loop(
            state_dir=state_dir,
            worker_name=args.name,
            cmd_template=args.cmd,
            profile=args.profile,
            providers_file=Path(args.providers_file) if args.providers_file else None,
            model=args.model,
            base_url=args.base_url,
            protocol=args.protocol,
            api_key_env=args.api_key_env,
            once=bool(args.once),
            poll_wait=float(args.poll_wait),
            max_turns=int(args.max_turns),
            timeout=float(args.timeout),
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


def _main_setup(argv: Sequence[str]) -> int:
    sp = argparse.ArgumentParser(
        prog="anywhere setup",
        description="Configure model-agnostic API profiles (Planner & Worker) safely in ~/.anywhere/providers.json (no plaintext keys).",
    )
    sp.add_argument("--list", action="store_true", help="List saved profiles with masked key status.")
    sp.add_argument("--profile", default=None, help="Non-interactive profile alias to save.")
    sp.add_argument("--provider", default=None, help="Preset: openai|gemini|anthropic|openrouter|ollama|lmstudio|deepseek|groq|custom.")
    sp.add_argument("--model", default=None, help="Model ID to save.")
    sp.add_argument("--base-url", default=None, help="Optional base URL override.")
    sp.add_argument("--protocol", choices=["openai", "anthropic"], default=None, help="API protocol override.")
    sp.add_argument("--api-key-env", default=None, help="Environment variable holding the API key.")
    sp.add_argument("--role", choices=["planner", "worker", "both"], default=None, help="Set as default planner/worker profile.")
    sp.add_argument("--workers", type=int, default=1, help="Default parallel worker count (1-16).")
    sp.add_argument("--providers-file", default=None, help="Optional custom providers.json path.")
    sp.add_argument("--theme", default=None, help="Launch theme ID.")
    sp.add_argument("--ascii", action="store_true", help="Force ASCII glyphs.")
    args = sp.parse_args(argv)

    store = ProviderStore(Path(args.providers_file) if args.providers_file else None)
    theme_mgr = ThemeManager()
    try:
        theme_mgr.resolve_launch_theme(cli_theme=args.theme)
    except ThemeCliError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.list:
        profiles = store.list_profiles()
        if not profiles:
            print("No provider profiles saved yet. Run `anywhere setup`.")
            return 0
        for p in profiles:
            tags = []
            if p["is_default_planner"]:
                tags.append("planner")
            if p["is_default_worker"]:
                tags.append("worker")
            tag_s = f" [{', '.join(tags)}]" if tags else ""
            print(f"  - {p['name']}{tag_s}: {p['provider']} ({p['protocol']}) / {p['model']} | {p['key_display']}")
        return 0

    if args.profile or args.provider or args.model:
        missing = [k for k, v in (("--profile", args.profile), ("--provider", args.provider), ("--model", args.model)) if not v]
        if missing:
            print(f"Error: missing required flag(s) for non-interactive setup: {', '.join(missing)}", file=sys.stderr)
            return 2
        try:
            saved = store.save_profile(
                args.profile,
                provider=args.provider,
                model=args.model,
                base_url=args.base_url,
                protocol=args.protocol,
                api_key_env=args.api_key_env,
                set_default_for=args.role,
                workers=args.workers,
            )
            print(f"Saved profile `{saved['name']}` ({saved['provider']} / {saved['model']}) to {store.path}")
            return 0
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    if not sys.stdin.isatty():
        print("Error: interactive setup requires a TTY. Pass --profile, --provider, and --model.", file=sys.stderr)
        return 2

    return run_setup_wizard(store, theme_mgr, force_ascii=bool(args.ascii))


def _main_run(argv: Sequence[str]) -> int:
    rp = argparse.ArgumentParser(
        prog="anywhere run",
        description="OpenCode-style interactive Planner/Worker terminal agent powered by your configured API profiles.",
    )
    rp.add_argument("path", nargs="?", default=".", help="Workspace directory (default: current directory).")
    rp.add_argument("--planner", default=None, help="Planner profile alias (default: saved default_planner).")
    rp.add_argument("--worker", default=None, help="Worker profile alias (default: saved default_worker).")
    rp.add_argument("--single", default=None, help="Run a single model profile directly (general role).")
    rp.add_argument("--mode", choices=VALID_MODES, default=None, help="Permission mode: ro | edit | full.")
    rp.add_argument("--planner-edit", action="store_true", help="Allow Planner to edit/run commands directly.")
    rp.add_argument("--require-approval", action="store_true", help="Wait for /approve before Workers execute plans.")
    rp.add_argument("--providers-file", default=None, help="Optional custom providers.json path.")
    rp.add_argument("--theme", default=None, help="Launch theme ID (prism|frost|ember|<custom>).")
    rp.add_argument("--ascii", action="store_true", help="Force ASCII glyphs.")
    args = rp.parse_args(argv)

    theme_mgr = ThemeManager()
    try:
        theme_mgr.resolve_launch_theme(cli_theme=args.theme)
    except ThemeCliError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    ws_root = Path(args.path).expanduser().resolve()
    base = Config.from_env()
    cfg = Config(
        roots=[ws_root],
        mode=args.mode or base.mode,
        state_dir=default_state_dir(ws_root),
        planner_edit=bool(args.planner_edit or base.planner_edit),
        require_approval=bool(args.require_approval or base.require_approval),
    )
    store = ProviderStore(Path(args.providers_file) if args.providers_file else None)
    return run_interactive_chat(
        cfg=cfg,
        theme_manager=theme_mgr,
        store=store,
        planner_profile_name=args.planner,
        worker_profile_name=args.worker,
        single_profile_name=args.single,
        force_ascii=bool(args.ascii),
    )


def main(argv: Sequence[str] | None = None) -> int:
    _configure_console()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "ctl":
        return _main_ctl(raw_argv[1:])
    if raw_argv and raw_argv[0] == "worker":
        return _main_worker(raw_argv[1:])
    if raw_argv and raw_argv[0] == "setup":
        return _main_setup(raw_argv[1:])
    if raw_argv and raw_argv[0] == "run":
        return _main_run(raw_argv[1:])

    args, cfg = parse_config(raw_argv)
    if args.version:
        print(f"anywhere {__version__}")
        return 0

    theme_mgr = ThemeManager()
    try:
        theme_mgr.resolve_launch_theme(cli_theme=getattr(args, "theme", None))
    except ThemeCliError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    console = TuiConsole(
        theme_manager=theme_mgr,
        commands=SERVER_SLASH_COMMANDS,
        force_ascii=bool(getattr(args, "ascii", False)),
    )

    def safe_print(line: str) -> None:
        console.write_line(line)

    def on_file_event(ev: ChangeEvent) -> None:
        if not cfg.headless:
            safe_print(
                theme_mgr.fg("text_muted", f"[fs rev={ev.rev}] ")
                + theme_mgr.fg("role_worker", f"{ev.event.upper()} {ev.rel_path}")
                + theme_mgr.fg("text_muted", f" (by {ev.actor}) {ev.summary}")
            )

    def on_board_message(msg: BoardMessage) -> None:
        if not cfg.headless:
            preview = msg.message.replace("\n", " ")
            if len(preview) > 100:
                preview = preview[:97] + "..."
            safe_print(
                theme_mgr.fg("text_muted", f"[board #{msg.id}] ")
                + theme_mgr.fg("role_planner", f"{msg.sender} -> {msg.to}: ")
                + theme_mgr.fg("text_primary", preview)
            )

    def on_mcp_activity(actor: str, tool: str, summary: str, is_error: bool) -> None:
        if not cfg.headless:
            badge = theme_mgr.fg("status_err", "ERR") if is_error else theme_mgr.fg("status_ok", "OK")
            detail = f" ({summary})" if summary else ""
            safe_print(
                theme_mgr.fg("text_muted", "[mcp] ")
                + theme_mgr.fg("accent_brand", actor, bold=True)
                + f" -> {tool}{detail} [{badge}]"
            )

    def on_http_event(method: str, path: str, status: int, detail: str) -> None:
        if not cfg.headless:
            tok = "status_ok" if status < 400 else ("status_warn" if status < 500 else "status_err")
            extra = f" ({detail})" if detail else ""
            safe_print(
                theme_mgr.fg("text_muted", "[http] ")
                + f"{method} {path} -> "
                + theme_mgr.fg(tok, str(status))
                + theme_mgr.fg("text_muted", extra)
            )

    def on_queue_event(event_type: str, item: QueueItem, detail: str) -> None:
        if cfg.headless or event_type == "added":
            return
        preview = item.message.replace("\n", " ")
        if len(preview) > 80:
            preview = preview[:77] + "..."
        if event_type == "delivered":
            safe_print(theme_mgr.fg("steer_urgent", f"[steer #{item.id}] DELIVERED to {detail}: ", bold=True) + preview)
        elif event_type == "claimed":
            safe_print(theme_mgr.fg("role_worker", f"[queue #{item.id}] CLAIMED by {detail}: ") + preview)
        elif event_type == "acked":
            note_part = f" ({item.note})" if item.note else ""
            safe_print(theme_mgr.fg("status_ok", f"[{item.kind} #{item.id}] DONE by {detail}{note_part}"))
        elif event_type == "cancelled":
            safe_print(theme_mgr.fg("text_muted", f"[{item.kind} #{item.id}] CANCELLED"))

    try:
        workspace = Workspace(cfg.roots)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    watcher = WorkspaceWatcher(
        workspace,
        poll_interval=cfg.poll_interval,
        on_event=on_file_event,
    )
    board_path = workspace.primary_root / cfg.board_file
    board = MarkdownBoard(board_path, watcher=watcher, on_message=on_board_message)
    queue = OperatorQueue(cfg.state_dir / "queue.json", on_event=on_queue_event)

    def on_orch_event(tag: str, message: str) -> None:
        if not cfg.headless:
            safe_print(theme_mgr.fg("accent_brand", f"[{tag}] ", bold=True) + message)

    orchestrator = PlanOrchestrator(
        cfg.state_dir / "plan.json",
        workspace,
        require_approval=cfg.require_approval,
        on_event=on_orch_event,
    )
    processes = ProcessManager(
        workspace,
        watcher,
        default_shell=cfg.shell,
        headless=cfg.headless,
    )
    is_headless = cfg.headless or not sys.stdin.isatty()
    if cfg.allow_sudo:
        if not _configure_sudo_interactive(processes, headless=is_headless):
            processes.clear_sudo()
            return 2
    runtime = McpRuntime(
        config=cfg,
        workspace=workspace,
        watcher=watcher,
        board=board,
        processes=processes,
        queue=queue,
        orchestrator=orchestrator,
        on_activity=on_mcp_activity,
    )
    server = AnywhereServer(config=cfg, runtime=runtime, oauth=None, on_http=on_http_event)

    local_port = server.start()
    tunnel_handle: TunnelHandle | None = None
    oauth: OAuthStore | None = None
    initial_pin: dict[str, str] | None = None

    try:
        tunnel_handle = start_tunnel(
            cfg.tunnel,
            local_port=local_port,
            explicit_url=cfg.issuer,
            allow_insecure_local=cfg.allow_insecure_local,
            auto_funnel=cfg.auto_funnel,
            keep_funnel=cfg.keep_funnel,
        )
        if tunnel_handle is not None:
            oauth_path = default_oauth_path(
                tunnel_handle.issuer,
                state_dir=cfg.state_dir,
                isolate=cfg.isolate_oauth,
            )
            if not cfg.isolate_oauth and not oauth_path.exists():
                migrate_legacy_oauth_store(
                    oauth_path,
                    tunnel_handle.issuer,
                    search_roots=[cfg.state_dir, Path.home() / ".anywhere"],
                )
            oauth = OAuthStore(
                oauth_path,
                tunnel_handle.issuer,
                extra_redirect_hosts=cfg.extra_redirect_hosts,
            )
            server.set_oauth(oauth)
            if not oauth.has_paired_clients():
                initial_pin = oauth.arm(label="ai-1")
        elif not cfg.bearer_token:
            raise TunnelError(
                "No HTTPS endpoint or --bearer token configured. "
                "Use `--tunnel tailscale`, `--tunnel cloudflared`, `--url https://...`, "
                "or `--bearer <token> --allow-insecure-local`."
            )
    except TunnelError as exc:
        server.stop()
        print(f"Startup error: {exc}", file=sys.stderr)
        return 2

    watcher.start()
    write_runtime_info(
        cfg.state_dir,
        host=cfg.host,
        port=local_port,
        admin_token=server.admin_token,
        issuer=tunnel_handle.issuer if tunnel_handle is not None else None,
        workspace=workspace.primary_root,
    )
    _print_banner(
        cfg,
        workspace,
        local_port,
        tunnel_handle,
        oauth,
        initial_pin,
        processes=processes,
        orchestrator=orchestrator,
        console=console if not cfg.headless else None,
    )
    for warn in theme_mgr.pop_warnings():
        safe_print(theme_mgr.fg("status_warn", warn))

    stop_event = threading.Event()

    def _request_stop(*_: object) -> None:
        stop_event.set()

    sig_names = ("SIGINT", "SIGTERM", "SIGBREAK") if is_headless else ("SIGTERM", "SIGBREAK")
    for sig_name in sig_names:
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _request_stop)
            except (ValueError, OSError):
                pass

    def _repaint_banner() -> None:
        _print_banner(
            cfg,
            workspace,
            local_port,
            tunnel_handle,
            oauth,
            None,
            processes=processes,
            orchestrator=orchestrator,
            console=console if not cfg.headless else None,
        )

    def _switch_workspace(new_roots: list[Path]) -> list[Path]:
        updated = workspace.set_roots(new_roots)
        cfg.roots = [r.path for r in updated]
        processes.kill_all()
        watcher.reset()
        board.switch_path(workspace.primary_root / cfg.board_file)
        runtime.on_workspace_switched()
        write_runtime_info(
            cfg.state_dir,
            host=cfg.host,
            port=local_port,
            admin_token=server.admin_token,
            issuer=tunnel_handle.issuer if tunnel_handle is not None else None,
            workspace=workspace.primary_root,
        )
        _repaint_banner()
        return cfg.roots

    try:
        if is_headless:
            while not stop_event.is_set():
                stop_event.wait(timeout=0.5)
        else:
            while not stop_event.is_set():
                raw = console.read_line()
                if raw is None:
                    break
                if raw.strip():
                    keep_going = _handle_slash_command(
                        raw,
                        cfg=cfg,
                        oauth=oauth,
                        watcher=watcher,
                        board=board,
                        queue=queue,
                        orchestrator=orchestrator,
                        processes=processes,
                        server=server,
                        theme_manager=theme_mgr,
                        console=console,
                        on_theme_applied=_repaint_banner,
                        on_workspace_switch=_switch_workspace,
                    )
                    if not keep_going:
                        break
    finally:
        remove_runtime_info(cfg.state_dir, expected_pid=os.getpid())
        watcher.stop()
        processes.kill_all()
        processes.clear_sudo()
        if tunnel_handle is not None:
            tunnel_handle.stop()
        server.stop()
        if not cfg.headless:
            print(_c("90", "Anywhere stopped."), flush=True)

    return 0
