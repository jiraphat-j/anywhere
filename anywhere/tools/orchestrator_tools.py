"""Compact Planner/Worker helper tools: repo_map, run_python, write_binary, and export_artifact."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from ..fsutil import atomic_replace
from ..watcher import WorkspaceWatcher
from ..workspace import Workspace
from .media import _sniff_magic_image_mime
from .shell import truncate_head_tail

MAX_BINARY_WRITE_BYTES = 20 * 1024 * 1024
MAX_EXPORT_CHUNK_BYTES = 2 * 1024 * 1024
MAX_EXPORT_IMAGE_BYTES = 4 * 1024 * 1024

_SOURCE_EXTS = frozenset({".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".cs", ".rb", ".c", ".h", ".cpp"})
_SYMBOL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\("),
    re.compile(r"^\s*class\s+([A-Za-z_][A-Za-z0-9_]*)\b"),
    re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_][A-Za-z0-9_]*)\s*\("),
    re.compile(r"^\s*(?:export\s+)?(?:interface|type|struct|enum)\s+([A-Za-z_][A-Za-z0-9_]*)\b"),
    re.compile(r"^\s*func\s+(?:\([^)]+\)\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*\("),
    re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)\s*[<(]"),
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_bytes(dest: Path, data: bytes, *, create_dirs: bool = True) -> None:
    if create_dirs:
        dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_bytes(data)
        atomic_replace(tmp, dest)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _git_cmd(cwd: Path, args: list[str], timeout: float = 4.0) -> str | None:
    git_bin = shutil.which("git")
    if not git_bin:
        return None
    try:
        res = subprocess.run(
            [git_bin, *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return res.stdout.strip() if res.returncode == 0 else None
    except Exception:
        return None


def _extract_symbols(path: Path, *, max_symbols: int = 12) -> list[str]:
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    if len(raw) > 256 * 1024 or b"\x00" in raw[:4096]:
        return []
    text = raw.decode("utf-8", errors="replace")
    found: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        if line.startswith((" ", "\t")) and len(line) - len(line.lstrip()) >= 4:
            # Skip deeply nested defs to keep the map compact
            continue
        for pat in _SYMBOL_PATTERNS:
            m = pat.match(line)
            if m:
                sym = m.group(1)
                if sym not in seen and not sym.startswith("__"):
                    seen.add(sym)
                    found.append(sym)
                break
        if len(found) >= max_symbols:
            break
    return found


def repo_map(
    workspace: Workspace,
    *,
    path: str = ".",
    max_files: int = 120,
    include_symbols: bool = True,
    max_chars: int = 12000,
) -> dict[str, Any]:
    """Generate a compact 1-call workspace overview (git state, file tree, top-level symbols)."""
    target = workspace.resolve(path, must_exist=True, allow_dir=True)
    rel_root = workspace.rel_path(target)
    cap_files = max(10, min(500, int(max_files)))
    cap_chars = max(1000, min(40000, int(max_chars)))

    files = list(workspace.iter_files(target))
    files.sort(key=lambda p: workspace.rel_path(p))

    lines = [f"[repo_map: {rel_root} | files={len(files)}]"]

    branch = _git_cmd(workspace.primary_root, ["branch", "--show-current"])
    if branch is not None:
        status = _git_cmd(workspace.primary_root, ["status", "--short"]) or "(clean)"
        recent = _git_cmd(workspace.primary_root, ["log", "-n", "5", "--oneline"]) or ""
        lines.append(f"Git branch: {branch or '(detached)'}")
        lines.append(f"Git status: {status.replace(chr(10), ' | ')[:260]}")
        if recent:
            lines.append("Recent commits:")
            for ln in recent.splitlines()[:5]:
                lines.append(f"  {ln[:120]}")

    lines.append("")
    lines.append(f"Files (showing {min(cap_files, len(files))}/{len(files)}):")
    symbol_budget = 30
    for fp in files[:cap_files]:
        rel = workspace.rel_path(fp)
        try:
            size = fp.stat().st_size
        except OSError:
            size = 0
        sym_suffix = ""
        if include_symbols and symbol_budget > 0 and fp.suffix.lower() in _SOURCE_EXTS:
            syms = _extract_symbols(fp)
            if syms:
                sym_suffix = f"  [{', '.join(syms)}]"
                symbol_budget -= 1
        lines.append(f"- {rel} ({size}B){sym_suffix}")
    if len(files) > cap_files:
        lines.append(f"... ({len(files) - cap_files} more file(s); narrow with `path`)")

    text = truncate_head_tail("\n".join(lines), max_chars=cap_chars)
    return {"text": text, "file_count": len(files), "git_branch": branch}


def write_binary(
    workspace: Workspace,
    watcher: WorkspaceWatcher,
    *,
    path: str,
    content_base64: str,
    actor: str,
    expected_sha256: str | None = None,
    overwrite: bool = True,
    create_dirs: bool = True,
) -> dict[str, Any]:
    """Decode base64 bytes and atomically write a binary file inside the workspace."""
    if not isinstance(content_base64, str) or not content_base64.strip():
        raise ValueError("content_base64 must be a non-empty base64 string.")
    cleaned = re.sub(r"\s+", "", content_base64)
    try:
        raw = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"Invalid base64 payload: {exc}") from exc

    if len(raw) > MAX_BINARY_WRITE_BYTES:
        raise ValueError(f"Decoded payload is {len(raw)} bytes (limit: {MAX_BINARY_WRITE_BYTES} bytes).")

    target = workspace.resolve(path, must_exist=False, allow_dir=False)
    rel = workspace.rel_path(target)
    if target.exists() and not overwrite:
        raise FileExistsError(f"Target file already exists and overwrite=False: {rel}")

    sha256 = hashlib.sha256(raw).hexdigest()
    if expected_sha256 and sha256.lower() != expected_sha256.strip().lower():
        raise ValueError(f"SHA-256 mismatch before write: expected {expected_sha256.strip()}, got {sha256}.")

    existed = target.exists()
    _atomic_write_bytes(target, raw, create_dirs=create_dirs)
    watcher.record_mutation(
        target,
        "modified" if existed else "created",
        actor=actor,
        summary=f"write_binary {len(raw)}B sha256={sha256[:12]}",
    )
    return {
        "text": f"[write_binary: {rel} | size={len(raw)}B | sha256={sha256}]",
        "path": rel,
        "size": len(raw),
        "sha256": sha256,
    }


def export_artifact(
    workspace: Workspace,
    *,
    path: str,
    offset: int = 0,
    max_bytes: int = 196608,
    as_image: bool = True,
) -> dict[str, Any]:
    """Read and export a workspace file as chunked base64 (or native MCP image when supported)."""
    target = workspace.resolve(path, must_exist=True, allow_dir=False)
    rel = workspace.rel_path(target)
    total = target.stat().st_size
    off = max(0, int(offset))
    if off > total:
        raise ValueError(f"offset ({off}) exceeds file size ({total} bytes).")

    cap = max(1024, min(MAX_EXPORT_CHUNK_BYTES, int(max_bytes)))
    sha256 = _sha256_file(target)

    with target.open("rb") as fh:
        head = fh.read(4096)
        fh.seek(off)
        chunk = fh.read(cap)

    img_mime = _sniff_magic_image_mime(head)
    guessed_mime, _ = mimetypes.guess_type(target.name)
    mime = img_mime or guessed_mime or "application/octet-stream"

    if as_image and img_mime is not None and off == 0 and total <= MAX_EXPORT_IMAGE_BYTES:
        full_b64 = base64.b64encode(target.read_bytes()).decode("ascii")
        return {
            "text": f"[export_artifact: {rel} | image_attached | {mime} | {total} bytes | sha256={sha256}]",
            "extra_content": [{"type": "image", "data": full_b64, "mimeType": mime}],
            "path": rel,
            "total_bytes": total,
            "bytes_returned": total,
            "offset": 0,
            "eof": True,
            "next_offset": None,
            "sha256": sha256,
            "mime_type": mime,
        }

    next_off = off + len(chunk)
    eof = next_off >= total
    b64 = base64.b64encode(chunk).decode("ascii")
    lines = [
        f"[export_artifact: {rel} | offset={off} | returned={len(chunk)}/{total} bytes | eof={eof} | mime={mime} | sha256={sha256}]",
        f"content_base64={b64}",
    ]
    if not eof:
        lines.append(f"Next chunk: export_artifact(path={rel!r}, offset={next_off}, max_bytes={cap})")
    return {
        "text": "\n".join(lines),
        "path": rel,
        "total_bytes": total,
        "bytes_returned": len(chunk),
        "offset": off,
        "eof": eof,
        "next_offset": None if eof else next_off,
        "sha256": sha256,
        "mime_type": mime,
        "content_base64": b64,
    }


def run_python(
    workspace: Workspace,
    watcher: WorkspaceWatcher,
    *,
    code: str,
    actor: str,
    cwd: str | None = None,
    save_as: str | None = None,
    args: list[str] | None = None,
    timeout_seconds: float = 60.0,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Execute inline or saved Python 3 code with timing, output capping, and JSON auto-parse."""
    if not isinstance(code, str) or not code.strip():
        raise ValueError("Python code must be a non-empty string.")

    cwd_path = workspace.resolve(cwd or ".", must_exist=True, allow_dir=True)
    timeout = max(1.0, min(300.0, float(timeout_seconds)))
    script_args = [str(a) for a in (args or ())]

    saved_rel: str | None = None
    temp_script: Path | None = None
    if save_as and save_as.strip():
        script_path = workspace.resolve(save_as.strip(), must_exist=False, allow_dir=False)
        existed = script_path.exists()
        _atomic_write_bytes(script_path, code.encode("utf-8"), create_dirs=True)
        saved_rel = workspace.rel_path(script_path)
        watcher.record_mutation(
            script_path,
            "modified" if existed else "created",
            actor=actor,
            summary="run_python script",
        )
    else:
        with tempfile.NamedTemporaryFile("w", suffix=".py", prefix="aw_py_", delete=False, encoding="utf-8") as tf:
            tf.write(code)
            temp_script = Path(tf.name)
        script_path = temp_script

    run_env = os.environ.copy()
    run_env["PYTHONIOENCODING"] = "utf-8"
    run_env["ANYWHERE_ROOT_DIR"] = str(workspace.primary_root)
    if env:
        for k, v in env.items():
            run_env[str(k)] = str(v)

    t0 = time.monotonic()
    timed_out = False
    exit_code = -1
    stdout_text = ""
    stderr_text = ""
    try:
        res = subprocess.run(
            [sys.executable, str(script_path), *script_args],
            cwd=str(cwd_path),
            env=run_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        exit_code = int(res.returncode)
        stdout_text = res.stdout or ""
        stderr_text = res.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout_text = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr_text = f"Timed out after {timeout:.1f}s."
    finally:
        if temp_script is not None and temp_script.exists():
            try:
                temp_script.unlink()
            except OSError:
                pass

    duration_ms = int(round((time.monotonic() - t0) * 1000))
    parsed_json: Any = None
    stripped_out = stdout_text.strip()
    if stripped_out:
        try:
            parsed_json = json.loads(stripped_out)
        except json.JSONDecodeError:
            last_line = stripped_out.splitlines()[-1].strip()
            if last_line.startswith(("{", "[")):
                try:
                    parsed_json = json.loads(last_line)
                except json.JSONDecodeError:
                    parsed_json = None

    stdout_trunc = truncate_head_tail(stdout_text.rstrip()) if stdout_text.strip() else ""
    stderr_trunc = truncate_head_tail(stderr_text.rstrip()) if stderr_text.strip() else ""
    save_note = f" | saved={saved_rel}" if saved_rel else ""
    json_note = " | json_parsed=true" if parsed_json is not None else ""
    lines = [f"[run_python | exit={exit_code} | timed_out={timed_out} | {duration_ms}ms{save_note}{json_note}]"]
    if stdout_trunc:
        lines.extend(["--- stdout ---", stdout_trunc])
    if stderr_trunc:
        lines.extend(["--- stderr ---", stderr_trunc])
    if not stdout_trunc and not stderr_trunc:
        lines.append("<no output>")

    return {
        "text": "\n".join(lines),
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_ms": duration_ms,
        "stdout": stdout_trunc,
        "stderr": stderr_trunc,
        "parsed_json": parsed_json,
        "saved_as": saved_rel,
    }
