"""Shell command execution and background process management inside workspace bounds."""

from __future__ import annotations

import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..watcher import WorkspaceWatcher
from ..workspace import Workspace

MAX_TIMEOUT_SECONDS = 300.0
DEFAULT_MAX_OUTPUT_CHARS = 24000
MAX_BG_BUFFER_CHARS = 128000

WINDOWS_GIT_BASH_PATHS: tuple[Path, ...] = (
    Path(r"C:\Program Files\Git\bin\bash.exe"),
    Path(r"C:\Program Files\Git\usr\bin\bash.exe"),
    Path(r"C:\Program Files (x86)\Git\bin\bash.exe"),
    Path(r"C:\msys64\usr\bin\bash.exe"),
)


def _is_windows() -> bool:
    return os.name == "nt"


def truncate_head_tail(text: str, max_chars: int = DEFAULT_MAX_OUTPUT_CHARS) -> str:
    """Keep the beginning and end of long command output with an explicit omission marker."""
    if len(text) <= max_chars:
        return text
    head_len = int(max_chars * 0.45)
    tail_len = max_chars - head_len
    omitted = len(text) - head_len - tail_len
    return f"{text[:head_len]}\n\n[... truncated {omitted} chars ...]\n\n{text[-tail_len:]}"


def _find_git_bash() -> str | None:
    """Locate Git Bash / MSYS2 bash.exe on Windows, skipping legacy System32 WSL bash.exe."""
    for candidate in WINDOWS_GIT_BASH_PATHS:
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("bash")
    if found:
        try:
            resolved = str(Path(found).resolve(strict=False)).lower()
        except OSError:
            resolved = found.lower()
        if "\\system32\\bash.exe" not in resolved:
            return found
    return None


def _has_wsl() -> bool:
    """Return True if WSL is installed with at least one configured Linux distro."""
    if os.name != "nt":
        return False
    wsl_bin = shutil.which("wsl")
    if not wsl_bin:
        return False
    try:
        res = subprocess.run(
            [wsl_bin, "-l", "-q"],
            capture_output=True,
            timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode != 0:
            return False
        text = res.stdout.decode("utf-16le", errors="ignore").replace("\x00", "").strip()
        return bool(text)
    except Exception:
        return False


def detect_available_shells() -> list[str]:
    """Detect available shells in priority order for the current host OS."""
    if os.name == "nt":
        available: list[str] = []
        if shutil.which("pwsh"):
            available.append("pwsh")
        if shutil.which("powershell"):
            available.append("powershell")
        if _find_git_bash():
            available.append("bash")
        if _has_wsl():
            available.append("wsl")
        available.append("cmd")
        return available

    available = []
    if sys.platform == "darwin":
        if shutil.which("zsh"):
            available.append("zsh")
        if shutil.which("bash"):
            available.append("bash")
    else:
        if shutil.which("bash"):
            available.append("bash")
        if shutil.which("zsh"):
            available.append("zsh")
    if shutil.which("sh") or Path("/bin/sh").exists():
        available.append("sh")
    if shutil.which("pwsh"):
        available.append("pwsh")
    return available or ["sh"]


def resolve_default_shell(requested: str = "auto") -> str:
    """Resolve `'auto'` into the concrete default shell name for the current OS."""
    req = (requested or "auto").strip().lower()
    if req != "auto":
        return req
    if os.name == "nt":
        if shutil.which("pwsh"):
            return "pwsh"
        if shutil.which("powershell"):
            return "powershell"
        return "cmd"
    if sys.platform == "darwin":
        if shutil.which("zsh"):
            return "zsh"
        if shutil.which("bash"):
            return "bash"
        return "sh"
    if shutil.which("bash"):
        return "bash"
    if shutil.which("zsh"):
        return "zsh"
    return "sh"


def resolve_shell_invocation(
    shell: str,
    command: str,
    *,
    cwd_path: Path,
    background: bool,
) -> tuple[str, str | list[str], dict[str, Any]]:
    """Build `(shell_used, popen_args, shell_kwargs)` for the requested shell."""
    resolved = resolve_default_shell(shell)

    if resolved == "cmd":
        if not _is_windows():
            raise ValueError("Shell 'cmd' is only available on Windows.")
        return "cmd", command, {"shell": True}

    if resolved in {"pwsh", "powershell"}:
        binary = shutil.which(resolved)
        if not binary:
            raise ValueError(f"Shell {resolved!r} was not found in PATH.")
        if background:
            args = [binary, "-NoLogo", "-NoProfile", "-Command", command]
        else:
            args = [binary, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command]
        return resolved, args, {"shell": False}

    if resolved == "bash":
        if _is_windows():
            binary = _find_git_bash()
            if not binary:
                raise ValueError(
                    "Linux 'bash' was not found on Windows. Install Git for Windows (Git Bash), "
                    "or use shell='wsl' / shell='powershell'."
                )
        else:
            binary = shutil.which("bash")
            if not binary:
                raise ValueError("Shell 'bash' was not found in PATH.")
        return "bash", [binary, "-c", command], {"shell": False}

    if resolved == "zsh":
        if _is_windows():
            git_bash = _find_git_bash()
            zsh_bin = shutil.which("zsh") or (
                str(Path(git_bash).with_name("zsh.exe")) if git_bash and Path(git_bash).with_name("zsh.exe").is_file() else None
            )
            if not zsh_bin:
                raise ValueError("Shell 'zsh' was not found on Windows. Use shell='bash', 'wsl', or 'pwsh'.")
        else:
            zsh_bin = shutil.which("zsh")
            if not zsh_bin:
                raise ValueError("Shell 'zsh' was not found in PATH.")
        return "zsh", [zsh_bin, "-c", command], {"shell": False}

    if resolved == "sh":
        if _is_windows():
            bash_bin = _find_git_bash()
            if not bash_bin:
                raise ValueError(
                    "POSIX 'sh' was not found on Windows. Install Git for Windows, "
                    "or use shell='wsl' / shell='powershell'."
                )
            sibling_sh = Path(bash_bin).with_name("sh.exe")
            binary = str(sibling_sh) if sibling_sh.is_file() else bash_bin
        else:
            binary = shutil.which("sh") or "/bin/sh"
        return "sh", [binary, "-c", command], {"shell": False}

    if resolved == "wsl":
        if not _is_windows():
            raise ValueError("Shell 'wsl' is only available on Windows.")
        wsl_bin = shutil.which("wsl")
        if not wsl_bin:
            raise ValueError("WSL ('wsl.exe') was not found in PATH.")
        return "wsl", [wsl_bin, "--cd", str(cwd_path), "--", "bash", "-lc", command], {"shell": False}

    raise ValueError(f"Unsupported shell: {shell!r}")


def _kill_process_tree(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        taskkill = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
        cmd = [str(taskkill) if taskkill.exists() else "taskkill", "/T", "/F", "/PID", str(proc.pid)]
        try:
            subprocess.run(cmd, capture_output=True, timeout=5)
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass


def validate_sudo_password(password: str | None) -> tuple[bool, str]:
    """Validate non-interactive or password-authenticated sudo access on Linux/macOS."""
    if _is_windows():
        return False, "sudo is only supported on Linux and macOS."
    if getattr(os, "geteuid", lambda: -1)() == 0:
        return True, "running as root"
    sudo_bin = shutil.which("sudo")
    if not sudo_bin:
        return False, "`sudo` binary not found in PATH."
    if password is None:
        try:
            res = subprocess.run(
                [sudo_bin, "-n", "true"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=5,
            )
            if res.returncode == 0:
                return True, "passwordless sudo active"
            return False, "password required"
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"sudo check failed: {exc}"
    try:
        res = subprocess.run(
            [sudo_bin, "-S", "-k", "-p", "", "-v"],
            input=(password + "\n").encode("utf-8"),
            capture_output=True,
            timeout=10,
        )
        if res.returncode == 0:
            return True, "verified"
        err = res.stderr.decode("utf-8", errors="replace").strip()
        return False, err or "incorrect sudo password"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"sudo check failed: {exc}"


@dataclass
class ManagedProcess:
    session_id: str
    command: str
    cwd_rel: str
    proc: subprocess.Popen[bytes]
    actor: str
    started_at: float = field(default_factory=time.time)
    lock: threading.Lock = field(default_factory=threading.Lock)
    cond: threading.Condition = field(init=False)
    buffer: str = ""
    read_offset: int = 0
    done: bool = False

    def __post_init__(self) -> None:
        self.cond = threading.Condition(self.lock)


class ProcessManager:
    """Runs foreground and background commands inside workspace directories."""

    def __init__(
        self,
        workspace: Workspace,
        watcher: WorkspaceWatcher,
        *,
        default_shell: str = "auto",
        headless: bool = False,
    ) -> None:
        self._workspace = workspace
        self._watcher = watcher
        self._default_shell = default_shell
        self._headless = headless
        self._available_shells = detect_available_shells()
        self._default_shell_name = resolve_default_shell(default_shell)
        self._lock = threading.Lock()
        self._sessions: dict[str, ManagedProcess] = {}
        self._sudo_lock = threading.Lock()
        self._sudo_password: str | None = None
        self._sudo_mode: str = "off"

    @property
    def sudo_mode(self) -> str:
        with self._sudo_lock:
            return self._sudo_mode

    def set_sudo_password(self, password: str) -> None:
        """Store a verified VM sudo password strictly in process memory."""
        with self._sudo_lock:
            self._sudo_password = password
            self._sudo_mode = "password"

    def set_sudo_passwordless(self, is_root: bool = False) -> None:
        """Mark passwordless sudo or root execution active without storing a secret."""
        with self._sudo_lock:
            self._sudo_password = None
            self._sudo_mode = "root" if is_root else "passwordless"

    def clear_sudo(self) -> None:
        """Wipe in-memory sudo credentials and invalidate cached sudo timestamps."""
        with self._sudo_lock:
            self._sudo_password = None
            self._sudo_mode = "off"
        if not _is_windows():
            sudo_bin = shutil.which("sudo")
            if sudo_bin:
                try:
                    subprocess.run(
                        [sudo_bin, "-k"],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        timeout=3,
                    )
                except Exception:
                    pass

    def _redact_secret(self, text: str) -> str:
        with self._sudo_lock:
            secret = self._sudo_password
        if secret and secret in text:
            return text.replace(secret, "[REDACTED]")
        return text

    @property
    def available_shells(self) -> list[str]:
        return list(self._available_shells)

    @property
    def default_shell_name(self) -> str:
        return self._default_shell_name

    def _spawn_kwargs(self) -> dict[str, Any]:
        if _is_windows():
            flags = subprocess.CREATE_NEW_PROCESS_GROUP
            if self._headless:
                flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
            return {"creationflags": flags}
        return {"start_new_session": True}

    def exec_command(
        self,
        *,
        command: str,
        cwd: str = ".",
        timeout_seconds: float = 60.0,
        background: bool = False,
        env: dict[str, str] | None = None,
        actor: str = "exec",
        shell: str | None = None,
        sudo: bool = False,
        allow_sudo: bool = False,
    ) -> dict[str, Any]:
        if not command or not command.strip():
            raise ValueError("command must be non-empty.")
        cwd_path = self._workspace.resolve(cwd, must_exist=True, allow_dir=True)
        if not cwd_path.is_dir():
            raise NotADirectoryError(f"cwd is not a directory: {self._workspace.rel_path(cwd_path)}")
        cwd_rel = self._workspace.rel_path(cwd_path)

        proc_env = os.environ.copy()
        if _is_windows():
            proc_env.setdefault("PYTHONUTF8", "1")
            proc_env.setdefault("PYTHONIOENCODING", "utf-8")
        if env:
            for k, v in env.items():
                if isinstance(k, str) and isinstance(v, str):
                    proc_env[k] = v

        shell_used, popen_args, shell_kwargs = resolve_shell_invocation(
            shell or self._default_shell,
            command,
            cwd_path=cwd_path,
            background=background,
        )

        stdin_payload: bytes | None = None
        if sudo:
            if not allow_sudo:
                raise PermissionError(
                    "Elevated sudo execution is disabled. The operator must start Anywhere with --allow-sudo or run /sudo on."
                )
            if _is_windows():
                raise ValueError("sudo=true is only supported on Linux and macOS.")
            if shell_used in {"cmd", "wsl"}:
                raise ValueError(f"sudo=true is not supported with shell={shell_used!r}.")
            if not isinstance(popen_args, list):
                raise ValueError("sudo=true requires argument-list shell execution.")

            with self._sudo_lock:
                sudo_mode = self._sudo_mode
                sudo_password = self._sudo_password

            is_root = getattr(os, "geteuid", lambda: -1)() == 0
            if not is_root:
                if sudo_mode == "off":
                    raise PermissionError(
                        "Elevated sudo credentials are not armed. Run /sudo on or start with --allow-sudo."
                    )
                sudo_bin = shutil.which("sudo")
                if not sudo_bin:
                    raise RuntimeError("`sudo` binary was not found in PATH.")

                env_pairs: list[str] = []
                if not env or "DEBIAN_FRONTEND" not in env:
                    env_pairs.append("DEBIAN_FRONTEND=noninteractive")
                if env:
                    for k, v in env.items():
                        if isinstance(k, str) and isinstance(v, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
                            env_pairs.append(f"{k}={v}")

                env_bin = shutil.which("env")
                env_prefix = [env_bin, *env_pairs] if (env_bin and env_pairs) else []

                if sudo_password is not None:
                    popen_args = [sudo_bin, "-S", "-k", "-p", "", "--", *env_prefix, *popen_args]
                    stdin_payload = (sudo_password + "\n").encode("utf-8")
                else:
                    popen_args = [sudo_bin, "-n", "--", *env_prefix, *popen_args]
            elif not env or "DEBIAN_FRONTEND" not in env:
                proc_env.setdefault("DEBIAN_FRONTEND", "noninteractive")

        timeout = max(1.0, min(MAX_TIMEOUT_SECONDS, float(timeout_seconds)))

        if not background:
            start = time.monotonic()
            proc = subprocess.Popen(
                popen_args,
                cwd=str(cwd_path),
                env=proc_env,
                stdin=subprocess.PIPE if stdin_payload is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                **shell_kwargs,
                **self._spawn_kwargs(),
            )
            timed_out = False
            try:
                if stdin_payload is not None:
                    raw_out, _ = proc.communicate(input=stdin_payload, timeout=timeout)
                else:
                    raw_out, _ = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_process_tree(proc)
                try:
                    raw_out, _ = proc.communicate(timeout=3)
                except subprocess.TimeoutExpired:
                    raw_out = b""

            elapsed = time.monotonic() - start
            output = self._redact_secret(truncate_head_tail(raw_out.decode("utf-8", errors="replace")))
            exit_code = proc.returncode
            if not sudo and allow_sudo and exit_code != 0:
                low = output.lower()
                if any(tok in low for tok in ("a password is required", "a terminal is required", "no tty present")):
                    output += (
                        "\n[hint: Elevated sudo is enabled — retry exec_command with sudo=true "
                        "(and omit 'sudo' from the command).]"
                    )
            self._watcher.scan_once(actor=f"{actor}:exec")
            status_line = (
                f"[exec: shell={shell_used}"
                + (" | sudo=true" if sudo else "")
                + f" | cwd={cwd_rel} | exit={exit_code} | duration={elapsed:.2f}s"
                + (" | TIMED OUT" if timed_out else "")
                + f" | rev={self._watcher.rev}]"
            )
            body = output if output else "<no output>"
            return {
                "text": f"{status_line}\n{body}",
                "exit_code": exit_code,
                "timed_out": timed_out,
                "shell": shell_used,
                "sudo": bool(sudo),
            }

        # Background interactive session
        proc = subprocess.Popen(
            popen_args,
            cwd=str(cwd_path),
            env=proc_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **shell_kwargs,
            **self._spawn_kwargs(),
        )
        if stdin_payload is not None and proc.stdin is not None:
            try:
                proc.stdin.write(stdin_payload)
                proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
        session_id = f"proc-{secrets.token_hex(4)}"
        managed = ManagedProcess(
            session_id=session_id,
            command=command,
            cwd_rel=cwd_rel,
            proc=proc,
            actor=actor,
        )
        with self._lock:
            self._sessions[session_id] = managed

        reader = threading.Thread(
            target=self._reader_loop,
            args=(managed,),
            name=f"anywhere-{session_id}",
            daemon=True,
        )
        reader.start()

        # Brief settle window to capture immediate output or quick exit.
        time.sleep(0.25)
        chunk, running, exit_code = self._drain_session(managed)
        return {
            "text": (
                f"[background process started: id={session_id} | shell={shell_used}"
                + (" | sudo=true" if sudo else "")
                + f" | pid={proc.pid} | cwd={cwd_rel} | "
                f"running={running}" + (f" | exit={exit_code}" if not running else "") + "]\n"
                + (truncate_head_tail(chunk) if chunk else "<no initial output>")
            ),
            "session_id": session_id,
            "pid": proc.pid,
            "running": running,
            "exit_code": exit_code,
            "shell": shell_used,
            "sudo": bool(sudo),
        }

    def _reader_loop(self, managed: ManagedProcess) -> None:
        stream = managed.proc.stdout
        try:
            if stream is not None:
                while True:
                    chunk = stream.read1(4096) if hasattr(stream, "read1") else stream.read(4096)
                    if not chunk:
                        break
                    decoded = self._redact_secret(chunk.decode("utf-8", errors="replace"))
                    with managed.cond:
                        managed.buffer += decoded
                        if len(managed.buffer) > MAX_BG_BUFFER_CHARS:
                            overflow = len(managed.buffer) - MAX_BG_BUFFER_CHARS
                            managed.buffer = managed.buffer[overflow:]
                            managed.read_offset = max(0, managed.read_offset - overflow)
                        managed.cond.notify_all()
        finally:
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
            if managed.proc.stdin is not None:
                try:
                    managed.proc.stdin.close()
                except OSError:
                    pass
            managed.proc.wait()
            with managed.cond:
                managed.done = True
                managed.cond.notify_all()
            try:
                self._watcher.scan_once(actor=f"{managed.actor}:exec")
            except Exception:
                pass

    def _drain_session(self, managed: ManagedProcess, wait_seconds: float = 0.0) -> tuple[str, bool, int | None]:
        deadline = time.monotonic() + min(15.0, max(0.0, float(wait_seconds)))
        with managed.cond:
            while len(managed.buffer) <= managed.read_offset and not managed.done:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                managed.cond.wait(timeout=remaining)
            chunk = managed.buffer[managed.read_offset :]
            managed.read_offset = len(managed.buffer)
            running = not managed.done and managed.proc.poll() is None
            exit_code = None if running else managed.proc.poll()
            return chunk, running, exit_code

    def process_io(
        self,
        *,
        session_id: str,
        action: str = "read",
        input_text: str | None = None,
        wait_seconds: float = 2.0,
    ) -> dict[str, Any]:
        with self._lock:
            managed = self._sessions.get(session_id)
        if managed is None:
            raise KeyError(f"Unknown background session_id: {session_id!r}")

        if action == "status":
            running = not managed.done and managed.proc.poll() is None
            exit_code = None if running else managed.proc.poll()
            with managed.lock:
                unread = len(managed.buffer) - managed.read_offset
            return {
                "text": (
                    f"[process {session_id} | pid={managed.proc.pid} | running={running}"
                    + (f" | exit={exit_code}" if not running else "")
                    + f" | unread_chars={unread}]"
                ),
                "running": running,
                "exit_code": exit_code,
            }

        if action == "write":
            if input_text is None:
                raise ValueError("input_text is required when action='write'.")
            if managed.proc.poll() is not None or managed.proc.stdin is None:
                raise RuntimeError(f"Process {session_id} is no longer accepting stdin.")
            managed.proc.stdin.write(input_text.encode("utf-8"))
            managed.proc.stdin.flush()
            chunk, running, exit_code = self._drain_session(managed, wait_seconds=wait_seconds)
            return {
                "text": (
                    f"[wrote {len(input_text)} chars to {session_id} | running={running}"
                    + (f" | exit={exit_code}" if not running else "")
                    + "]\n"
                    + (truncate_head_tail(chunk) if chunk else "<no new output>")
                ),
                "running": running,
                "exit_code": exit_code,
            }

        if action == "read":
            chunk, running, exit_code = self._drain_session(managed, wait_seconds=wait_seconds)
            self._watcher.scan_once(actor=f"{managed.actor}:exec")
            return {
                "text": (
                    f"[process {session_id} | running={running}"
                    + (f" | exit={exit_code}" if not running else "")
                    + "]\n"
                    + (truncate_head_tail(chunk) if chunk else "<no new output>")
                ),
                "running": running,
                "exit_code": exit_code,
            }

        if action == "kill":
            _kill_process_tree(managed.proc)
            chunk, _, exit_code = self._drain_session(managed, wait_seconds=1.0)
            self._watcher.scan_once(actor=f"{managed.actor}:exec")
            return {
                "text": (
                    f"[killed {session_id} | exit={exit_code}]\n"
                    + (truncate_head_tail(chunk) if chunk else "<no remaining output>")
                ),
                "running": False,
                "exit_code": exit_code,
            }

        raise ValueError(f"Unsupported process_io action: {action!r}. Expected status|read|write|kill.")

    def kill_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
        for managed in sessions:
            _kill_process_tree(managed.proc)
            try:
                managed.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
