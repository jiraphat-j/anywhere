"""File read, list, write, edit, and management tools with live metadata."""

from __future__ import annotations

import difflib
import os
import shutil
import threading
from pathlib import Path
from typing import Any

from ..fsutil import atomic_replace
from ..watcher import WorkspaceWatcher, format_iso_utc, format_relative_age
from ..workspace import Workspace, WorkspaceSecurityError
from .media import KNOWN_NON_TEXT_EXTS, inspect_non_text_file

BINARY_SNIFF_BYTES = 4096


def _is_binary_bytes(sample: bytes) -> bool:
    return b"\x00" in sample[:BINARY_SNIFF_BYTES]


def _sha256_matches(actual: str, expected: str) -> bool:
    clean = expected.strip().lower()
    if len(clean) < 8:
        return False
    return actual.lower() == clean or actual.lower().startswith(clean)


def _atomic_write_text(path: Path, content: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8", newline="")
        atomic_replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def format_file_header(meta: dict[str, Any], start_line: int, end_line: int, total_lines: int) -> str:
    return (
        f"[file: {meta['rel_path']} | "
        f"modified: {meta['mtime_iso']} ({meta['age']}) | "
        f"by: {meta['last_actor']} | "
        f"size: {meta['size']}B | "
        f"lines: {start_line}-{end_line}/{total_lines} | "
        f"sha256: {meta['sha256_short']} | "
        f"rev: {meta['workspace_rev']}]"
    )


def read_file(
    workspace: Workspace,
    watcher: WorkspaceWatcher,
    *,
    path: str,
    start_line: int = 1,
    end_line: int | None = None,
    max_bytes: int = 65536,
) -> dict[str, Any]:
    """Read a workspace file with line numbers and fresh modification metadata."""
    target = workspace.resolve(path, must_exist=True, allow_dir=False)
    meta = watcher.file_metadata(target)
    raw = target.read_bytes()
    if target.suffix.lower() in KNOWN_NON_TEXT_EXTS or _is_binary_bytes(raw):
        media_res = inspect_non_text_file(
            target,
            raw,
            meta,
            format_file_header,
            max_bytes=max_bytes,
        )
        if media_res is not None:
            return media_res
        if _is_binary_bytes(raw):
            header = format_file_header(meta, 0, 0, 0)
            return {
                "text": f"{header}\n<binary file: {meta['size']} bytes>",
                "meta": meta,
                "is_binary": True,
            }

    text = raw.decode("utf-8", errors="replace")
    all_lines = text.splitlines()
    total_lines = len(all_lines)
    if total_lines == 0:
        header = format_file_header(meta, 0, 0, 0)
        return {"text": f"{header}\n<empty file>", "meta": meta, "is_binary": False}

    s = max(1, int(start_line))
    e = total_lines if end_line is None else min(total_lines, max(s, int(end_line)))
    if s > total_lines:
        header = format_file_header(meta, total_lines, total_lines, total_lines)
        return {
            "text": f"{header}\n<start_line {s} exceeds total lines ({total_lines})>",
            "meta": meta,
            "is_binary": False,
        }

    selected: list[str] = []
    byte_budget = max(512, int(max_bytes))
    used_bytes = 0
    actual_end = s - 1
    truncated = False

    for line_no in range(s, e + 1):
        rendered = f"{line_no}: {all_lines[line_no - 1]}"
        encoded_len = len(rendered.encode("utf-8")) + 1
        if selected and used_bytes + encoded_len > byte_budget:
            truncated = True
            break
        selected.append(rendered)
        used_bytes += encoded_len
        actual_end = line_no

    header = format_file_header(meta, s, actual_end, total_lines)
    body = "\n".join(selected)
    if truncated:
        body += f"\n[... truncated at {byte_budget} bytes; read lines {actual_end + 1}-{total_lines} to continue ...]"
    return {
        "text": f"{header}\n{body}",
        "meta": meta,
        "is_binary": False,
    }


def list_dir(
    workspace: Workspace,
    watcher: WorkspaceWatcher,
    *,
    path: str = ".",
    recursive: bool = False,
    max_entries: int = 200,
) -> dict[str, Any]:
    """List files and subdirectories with latest modification timestamps."""
    target = workspace.resolve(path, must_exist=True, allow_dir=True)
    if not target.is_dir():
        raise NotADirectoryError(f"Not a directory: {workspace.rel_path(target)}")

    rel_dir = workspace.rel_path(target)
    cap = max(1, min(1000, int(max_entries)))
    entries: list[str] = []
    total_seen = 0

    if recursive:
        for file_path in workspace.iter_files(target):
            total_seen += 1
            if len(entries) >= cap:
                continue
            meta = watcher.file_metadata(file_path)
            entries.append(
                f"[FILE] {meta['rel_path']} | {meta['size']}B | "
                f"modified: {meta['mtime_iso']} ({meta['age']}) | by: {meta['last_actor']}"
            )
    else:
        children = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        for child in children:
            rel_child = workspace.rel_path(child)
            if workspace.is_ignored(rel_child):
                continue
            if child.is_symlink():
                try:
                    resolved_child = child.resolve(strict=True)
                    workspace.resolve(str(resolved_child), must_exist=False, allow_dir=True)
                except (OSError, WorkspaceSecurityError):
                    continue
            total_seen += 1
            if len(entries) >= cap:
                continue
            try:
                st = child.stat()
            except OSError:
                continue
            if child.is_dir():
                entries.append(
                    f"[DIR]  {child.name}/ | modified: {format_iso_utc(st.st_mtime)} "
                    f"({format_relative_age(st.st_mtime)})"
                )
            else:
                meta = watcher.file_metadata(child)
                entries.append(
                    f"[FILE] {child.name} | {meta['size']}B | "
                    f"modified: {meta['mtime_iso']} ({meta['age']}) | by: {meta['last_actor']}"
                )

    header = f"[dir: {rel_dir} | showing {len(entries)}/{total_seen} entries | rev: {watcher.rev}]"
    if not entries:
        return {"text": f"{header}\n<empty directory>", "count": 0}
    text = f"{header}\n" + "\n".join(entries)
    if total_seen > len(entries):
        text += f"\n[... {total_seen - len(entries)} more entries omitted (max_entries={cap}) ...]"
    return {"text": text, "count": len(entries)}


def write_file(
    workspace: Workspace,
    watcher: WorkspaceWatcher,
    *,
    path: str,
    content: str,
    actor: str,
    expected_sha256: str | None = None,
    create_dirs: bool = True,
) -> dict[str, Any]:
    """Create or overwrite a file inside the workspace with optional optimistic locking."""
    target = workspace.resolve(path, must_exist=False, allow_dir=False)
    existed = target.exists()
    if existed:
        if target.is_dir():
            raise IsADirectoryError(f"Cannot overwrite directory: {workspace.rel_path(target)}")
        if expected_sha256:
            current_meta = watcher.file_metadata(target)
            if not _sha256_matches(current_meta["sha256"], expected_sha256):
                raise ValueError(
                    f"Conflict on {current_meta['rel_path']}: expected sha256 {expected_sha256}, "
                    f"but current file is {current_meta['sha256_short']} "
                    f"(modified {current_meta['mtime_iso']} by {current_meta['last_actor']}). "
                    f"Re-read the file before writing."
                )
    if create_dirs:
        target.parent.mkdir(parents=True, exist_ok=True)
    elif not target.parent.exists():
        raise FileNotFoundError(f"Parent directory does not exist: {workspace.rel_path(target.parent)}")

    _atomic_write_text(target, content)
    line_count = len(content.splitlines())
    event = watcher.record_mutation(
        target,
        "modified" if existed else "created",
        actor=actor,
        summary=f"{'updated' if existed else 'created'} ({line_count} lines, {len(content.encode('utf-8'))}B)",
    )
    meta = watcher.file_metadata(target)
    return {
        "text": (
            f"Wrote {meta['rel_path']} ({line_count} lines, {meta['size']}B) | "
            f"modified: {meta['mtime_iso']} ({meta['age']}) | "
            f"sha256: {meta['sha256_short']} | rev: {event.rev}"
        ),
        "meta": meta,
        "rev": event.rev,
    }


def edit_file(
    workspace: Workspace,
    watcher: WorkspaceWatcher,
    *,
    path: str,
    old_text: str,
    new_text: str,
    actor: str,
    replace_all: bool = False,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    """Perform exact search-and-replace editing with conflict checking and diff summary."""
    if not old_text:
        raise ValueError("old_text must be non-empty.")
    target = workspace.resolve(path, must_exist=True, allow_dir=False)
    current_meta = watcher.file_metadata(target)
    if expected_sha256 and not _sha256_matches(current_meta["sha256"], expected_sha256):
        raise ValueError(
            f"Conflict on {current_meta['rel_path']}: expected sha256 {expected_sha256}, "
            f"but current file is {current_meta['sha256_short']} "
            f"(modified {current_meta['mtime_iso']} by {current_meta['last_actor']}). "
            f"Re-read the file before editing."
        )

    raw = target.read_bytes()
    if _is_binary_bytes(raw):
        raise ValueError(f"Cannot text-edit binary file: {current_meta['rel_path']}")
    original = raw.decode("utf-8", errors="replace")

    occurrences = original.count(old_text)
    if occurrences == 0:
        raise ValueError(
            f"old_text was not found in {current_meta['rel_path']}. Re-read the file and verify exact indentation/text."
        )
    if not replace_all and occurrences > 1:
        raise ValueError(
            f"old_text matched {occurrences} times in {current_meta['rel_path']}. "
            f"Provide more surrounding context or pass replace_all=true."
        )

    updated = original.replace(old_text, new_text) if replace_all else original.replace(old_text, new_text, 1)
    _atomic_write_text(target, updated)

    diff_lines = list(
        difflib.unified_diff(
            original.splitlines(),
            updated.splitlines(),
            fromfile=f"a/{current_meta['rel_path']}",
            tofile=f"b/{current_meta['rel_path']}",
            lineterm="",
            n=2,
        )
    )
    added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
    summary = f"+{added}/-{removed} lines"

    event = watcher.record_mutation(target, "modified", actor=actor, summary=summary)
    new_meta = watcher.file_metadata(target)
    diff_preview = "\n".join(diff_lines[:80])
    if len(diff_lines) > 80:
        diff_preview += f"\n... ({len(diff_lines) - 80} more diff lines)"

    return {
        "text": (
            f"Edited {new_meta['rel_path']} ({summary}, {occurrences if replace_all else 1} replacement(s)) | "
            f"modified: {new_meta['mtime_iso']} ({new_meta['age']}) | "
            f"sha256: {new_meta['sha256_short']} | rev: {event.rev}\n"
            f"{diff_preview}"
        ),
        "meta": new_meta,
        "rev": event.rev,
        "summary": summary,
    }


def manage_file(
    workspace: Workspace,
    watcher: WorkspaceWatcher,
    *,
    action: str,
    path: str,
    actor: str,
    destination: str | None = None,
) -> dict[str, Any]:
    """Move/rename or delete files inside approved workspace roots."""
    src = workspace.resolve(path, must_exist=True, allow_dir=True)
    for root in workspace.roots:
        if src == root.path:
            raise WorkspaceSecurityError("Refusing to move or delete a workspace root directory.")

    if action == "delete":
        rel = workspace.rel_path(src)
        if src.is_dir():
            shutil.rmtree(src)
            watcher.scan_once(actor=actor)
            return {"text": f"Deleted directory {rel} | rev: {watcher.rev}"}
        src.unlink()
        ev = watcher.record_mutation(src, "deleted", actor=actor, summary="deleted")
        return {"text": f"Deleted {rel} | rev: {ev.rev}"}

    if action == "move":
        if not destination:
            raise ValueError("destination is required when action='move'.")
        dst = workspace.resolve(destination, must_exist=False, allow_dir=True)
        if dst.exists() and dst.is_dir():
            dst = workspace.resolve(str(dst / src.name), must_exist=False, allow_dir=True)
        dst.parent.mkdir(parents=True, exist_ok=True)
        src_rel = workspace.rel_path(src)
        dst_rel = workspace.rel_path(dst)
        was_dir = src.is_dir()
        shutil.move(str(src), str(dst))
        if was_dir:
            watcher.scan_once(actor=actor)
            return {"text": f"Moved directory {src_rel} -> {dst_rel} | rev: {watcher.rev}"}
        watcher.record_mutation(src, "deleted", actor=actor, summary=f"moved -> {dst_rel}")
        ev = watcher.record_mutation(dst, "created", actor=actor, summary=f"moved <- {src_rel}")
        meta = watcher.file_metadata(dst)
        return {
            "text": (
                f"Moved {src_rel} -> {dst_rel} | "
                f"modified: {meta['mtime_iso']} ({meta['age']}) | rev: {ev.rev}"
            )
        }

    raise ValueError(f"Unsupported manage_file action: {action!r}. Expected 'move' or 'delete'.")
