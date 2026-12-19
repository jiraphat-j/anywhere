"""Runtime configuration and environment defaults for Anywhere."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

PermissionMode = Literal["ro", "edit", "full"]
TunnelKind = Literal["none", "cloudflared", "tailscale"]
ShellKind = Literal["auto", "powershell", "pwsh", "cmd", "bash", "zsh", "wsl", "sh"]

VALID_MODES: tuple[PermissionMode, ...] = ("ro", "edit", "full")
VALID_TUNNELS: tuple[TunnelKind, ...] = ("none", "cloudflared", "tailscale")
VALID_SHELLS: tuple[ShellKind, ...] = ("auto", "powershell", "pwsh", "cmd", "bash", "zsh", "wsl", "sh")


def default_state_dir(primary_root: Path, env: dict[str, str] | None = None) -> Path:
    """Return the per-workspace state directory outside the workspace repo."""
    source_env = os.environ if env is None else env
    override = source_env.get("ANYWHERE_STATE_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    resolved_root = str(primary_root.resolve())
    digest = hashlib.sha256(resolved_root.encode("utf-8")).hexdigest()[:16]
    return Path.home() / ".anywhere" / digest


def default_oauth_path(
    issuer: str,
    *,
    state_dir: Path,
    isolate: bool = False,
    home_dir: Path | None = None,
) -> Path:
    """Return the OAuth store path, shared per HTTPS issuer across repos unless isolated."""
    if isolate:
        return Path(state_dir).expanduser().resolve() / "oauth.json"
    norm_issuer = (issuer or "").strip().rstrip("/")
    digest = hashlib.sha256(norm_issuer.encode("utf-8")).hexdigest()[:16]
    base_home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home()
    return base_home / ".anywhere" / "oauth" / f"{digest}.json"


def _parse_host_tuple(raw: str | None) -> tuple[str, ...]:
    if not raw or not raw.strip():
        return ()
    return tuple(h.strip().lower() for h in raw.split(",") if h.strip())


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _parse_roots(raw: str | None) -> list[Path]:
    if not raw or not raw.strip():
        return [Path.cwd().resolve()]
    parts = [p.strip() for p in raw.split(os.pathsep) if p.strip()]
    return [Path(p).expanduser().resolve() for p in parts] or [Path.cwd().resolve()]


@dataclass
class Config:
    """Immutable-ish startup configuration with live-mutable permission mode."""

    roots: list[Path]
    mode: PermissionMode = "full"
    host: str = "127.0.0.1"
    port: int = 8787
    issuer: str | None = None
    tunnel: TunnelKind = "none"
    auto_funnel: bool = True
    keep_funnel: bool = False
    bearer_token: str | None = None
    state_dir: Path = field(default_factory=lambda: default_state_dir(Path.cwd()))
    board_file: str = ".anywhere-board.md"
    headless: bool = False
    poll_interval: float = 1.0
    shell: ShellKind = "auto"
    computer_use: bool = False
    allow_sudo: bool = False
    allow_insecure_local: bool = False
    isolate_oauth: bool = False
    extra_redirect_hosts: tuple[str, ...] = ()
    planner_edit: bool = False
    require_approval: bool = False

    def __post_init__(self) -> None:
        if not self.roots:
            self.roots = [Path.cwd().resolve()]
        else:
            self.roots = [Path(r).expanduser().resolve() for r in self.roots]
        if self.mode not in VALID_MODES:
            raise ValueError(f"Unsupported mode: {self.mode!r}. Expected one of {VALID_MODES}.")
        if self.tunnel not in VALID_TUNNELS:
            raise ValueError(f"Unsupported tunnel: {self.tunnel!r}. Expected one of {VALID_TUNNELS}.")
        if self.shell not in VALID_SHELLS:
            raise ValueError(f"Unsupported shell: {self.shell!r}. Expected one of {VALID_SHELLS}.")
        if not (0 <= self.port <= 65535):
            raise ValueError(f"Port must be between 0 and 65535, got {self.port}.")
        if self.poll_interval <= 0:
            raise ValueError("poll_interval must be positive.")
        self.state_dir = Path(self.state_dir).expanduser().resolve()
        board = self.board_file.strip()
        if not board or "/" in board or "\\" in board or board in {".", ".."}:
            raise ValueError(f"board_file must be a plain filename in workspace root, got {self.board_file!r}.")
        self.board_file = board
        if self.issuer is not None:
            self.issuer = self.issuer.strip().rstrip("/") or None

    @property
    def primary_root(self) -> Path:
        return self.roots[0]

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Config:
        """Build a Config from environment variables."""
        source = os.environ if env is None else env
        roots = _parse_roots(source.get("ANYWHERE_ROOT"))
        mode_raw = (source.get("ANYWHERE_MODE") or "full").strip().lower()
        mode: PermissionMode = mode_raw if mode_raw in VALID_MODES else "full"  # type: ignore[assignment]
        tunnel_raw = (source.get("ANYWHERE_TUNNEL") or "none").strip().lower()
        tunnel: TunnelKind = tunnel_raw if tunnel_raw in VALID_TUNNELS else "none"  # type: ignore[assignment]
        headless = _parse_bool(source.get("ANYWHERE_HEADLESS"), False)
        issuer = (source.get("ANYWHERE_URL") or "").strip().rstrip("/") or None
        host = (source.get("ANYWHERE_HOST") or "127.0.0.1").strip()
        port_raw = (source.get("ANYWHERE_PORT") or "8787").strip()
        port = int(port_raw)
        bearer = (source.get("ANYWHERE_TOKEN") or "").strip() or None
        board_file = (source.get("ANYWHERE_BOARD_FILE") or ".anywhere-board.md").strip()
        allow_insecure = _parse_bool(source.get("ANYWHERE_ALLOW_INSECURE_LOCAL"), False)
        auto_funnel = _parse_bool(source.get("ANYWHERE_AUTO_FUNNEL"), True)
        keep_funnel = _parse_bool(source.get("ANYWHERE_KEEP_FUNNEL"), False)
        poll_raw = (source.get("ANYWHERE_POLL_INTERVAL") or "1.0").strip()
        poll_interval = float(poll_raw)
        shell_raw = (source.get("ANYWHERE_SHELL") or "auto").strip().lower()
        computer_use = _parse_bool(source.get("ANYWHERE_COMPUTER_USE"), False)
        allow_sudo = _parse_bool(source.get("ANYWHERE_ALLOW_SUDO"), False)
        explicit_state = bool(source.get("ANYWHERE_STATE_DIR", "").strip())
        isolate_oauth = _parse_bool(source.get("ANYWHERE_ISOLATE_OAUTH"), False) or explicit_state
        extra_redirect_hosts = _parse_host_tuple(source.get("ANYWHERE_REDIRECT_HOSTS"))
        planner_edit = _parse_bool(source.get("ANYWHERE_PLANNER_EDIT"), False)
        require_approval = _parse_bool(source.get("ANYWHERE_REQUIRE_APPROVAL"), False)
        state_dir = default_state_dir(roots[0], env=source)
        return cls(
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
            shell=shell_raw,  # type: ignore[arg-type]
            computer_use=computer_use,
            allow_sudo=allow_sudo,
            allow_insecure_local=allow_insecure,
            isolate_oauth=isolate_oauth,
            extra_redirect_hosts=extra_redirect_hosts,
            planner_edit=planner_edit,
            require_approval=require_approval,
        )
