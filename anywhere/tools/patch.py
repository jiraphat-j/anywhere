"""OpenCode/Codex-style multi-file structured patch application tool."""

from __future__ import annotations

import difflib
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..fsutil import atomic_replace
from ..watcher import WorkspaceWatcher
from ..workspace import Workspace, WorkspaceSecurityError
from .files import _is_binary_bytes


@dataclass
class _Hunk:
    header: str
    old_lines: list[str]
    new_lines: list[str]
    no_eof_newline: bool = False


@dataclass
class _FileOp:
    kind: str  # "add" | "delete" | "update"
    path: str
    move_to: str | None = None
    add_lines: list[str] | None = None
    hunks: list[_Hunk] | None = None


def _write_text_atomic(path: Path, content: str) -> None:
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


def _parse_patch(patch_text: str) -> list[_FileOp]:
    if not isinstance(patch_text, str) or not patch_text.strip():
        raise ValueError("patch_text must be non-empty.")

    lines = patch_text.splitlines()
    idx = 0
    if idx < len(lines) and lines[idx].strip() == "*** Begin Patch":
        idx += 1
    if len(lines) > idx and lines[-1].strip() == "*** End Patch":
        lines = lines[: len(lines) - 1]

    ops: list[_FileOp] = []
    n = len(lines)

    while idx < n:
        line = lines[idx]
        if not line.strip():
            idx += 1
            continue

        if line.startswith("*** Add File: "):
            path = line[len("*** Add File: ") :].strip()
            if not path:
                raise ValueError("Empty path in '*** Add File:' directive.")
            idx += 1
            add_lines: list[str] = []
            while idx < n and not lines[idx].startswith("*** "):
                cur = lines[idx]
                if cur.startswith("+"):
                    add_lines.append(cur[1:])
                elif cur == "\\ No newline at end of file":
                    pass
                else:
                    raise ValueError(f"Expected '+' line inside '*** Add File: {path}', got: {cur!r}")
                idx += 1
            ops.append(_FileOp(kind="add", path=path, add_lines=add_lines))
            continue

        if line.startswith("*** Delete File: "):
            path = line[len("*** Delete File: ") :].strip()
            if not path:
                raise ValueError("Empty path in '*** Delete File:' directive.")
            idx += 1
            ops.append(_FileOp(kind="delete", path=path))
            continue

        if line.startswith("*** Update File: "):
            path = line[len("*** Update File: ") :].strip()
            if not path:
                raise ValueError("Empty path in '*** Update File:' directive.")
            idx += 1
            move_to: str | None = None
            if idx < n and lines[idx].startswith("*** Move to: "):
                move_to = lines[idx][len("*** Move to: ") :].strip()
                if not move_to:
                    raise ValueError(f"Empty destination in '*** Move to:' for {path}.")
                idx += 1

            hunks: list[_Hunk] = []
            while idx < n and not lines[idx].startswith("*** "):
                cur = lines[idx]
                if not cur.strip() and not cur.startswith(" "):
                    idx += 1
                    continue
                if not cur.startswith("@@"):
                    raise ValueError(f"Expected '@@' hunk header in '*** Update File: {path}', got: {cur!r}")
                header = cur
                idx += 1
                old_lines: list[str] = []
                new_lines: list[str] = []
                no_eof_nl = False
                while idx < n and not lines[idx].startswith("@@") and not lines[idx].startswith("*** "):
                    hline = lines[idx]
                    if hline == "\\ No newline at end of file":
                        no_eof_nl = True
                    elif hline.startswith(" "):
                        text = hline[1:]
                        old_lines.append(text)
                        new_lines.append(text)
                    elif hline.startswith("-"):
                        old_lines.append(hline[1:])
                    elif hline.startswith("+"):
                        new_lines.append(hline[1:])
                    elif hline == "":
                        # Tolerate blank context lines whose leading space was trimmed.
                        old_lines.append("")
                        new_lines.append("")
                    else:
                        raise ValueError(
                            f"Invalid hunk line in '*** Update File: {path}' ({header}): {hline!r}"
                        )
                    idx += 1
                if not old_lines and not new_lines:
                    raise ValueError(f"Empty hunk in '*** Update File: {path}' ({header}).")
                hunks.append(
                    _Hunk(
                        header=header,
                        old_lines=old_lines,
                        new_lines=new_lines,
                        no_eof_newline=no_eof_nl,
                    )
                )

            if not hunks and not move_to:
                raise ValueError(f"'*** Update File: {path}' has no hunks or '*** Move to:'.")
            ops.append(_FileOp(kind="update", path=path, move_to=move_to, hunks=hunks))
            continue

        raise ValueError(f"Unexpected patch directive: {line!r}")

    if not ops:
        raise ValueError("Patch contained no file operations.")
    return ops


def _find_subsequence(
    haystack: list[str],
    needle: list[str],
    start_idx: int,
) -> int:
    if not needle:
        return start_idx
    limit = len(haystack) - len(needle) + 1
    for i in range(start_idx, max(start_idx, limit)):
        if haystack[i : i + len(needle)] == needle:
            return i
    # Fallback: compare stripped lines if indentation/trailing spaces differ slightly.
    stripped_needle = [ln.strip() for ln in needle]
    for i in range(start_idx, max(start_idx, limit)):
        if [ln.strip() for ln in haystack[i : i + len(needle)]] == stripped_needle:
            return i
    return -1


def _apply_hunks(original_lines: list[str], hunks: list[_Hunk], rel_path: str) -> list[str]:
    lines = list(original_lines)
    cursor = 0
    for hunk in hunks:
        pos = _find_subsequence(lines, hunk.old_lines, cursor)
        if pos < 0 and cursor > 0:
            # Retry from top if hunks were supplied out of file order.
            pos = _find_subsequence(lines, hunk.old_lines, 0)
        if pos < 0:
            preview = hunk.old_lines[0] if hunk.old_lines else hunk.header
            raise ValueError(
                f"Failed to match hunk in {rel_path} ({hunk.header}) near {preview!r}. "
                "Re-read the file and provide accurate context lines."
            )
        lines[pos : pos + len(hunk.old_lines)] = hunk.new_lines
        cursor = pos + len(hunk.new_lines)
    return lines


def apply_patch(
    workspace: Workspace,
    watcher: WorkspaceWatcher,
    *,
    patch_text: str,
    actor: str,
) -> dict[str, Any]:
    """Apply an OpenCode/Codex-style multi-file structured patch inside workspace bounds."""
    ops = _parse_patch(patch_text)

    # Phase 1: pre-validate every path and prepare updated file contents before mutating disk.
    prepared: list[dict[str, Any]] = []
    root_paths = {r.path for r in workspace.roots}

    for op in ops:
        if op.kind == "add":
            target = workspace.resolve(op.path, must_exist=False, allow_dir=False)
            if target.exists():
                raise FileExistsError(f"Cannot add existing file: {workspace.rel_path(target)}")
            content = "\n".join(op.add_lines or []) + ("\n" if op.add_lines else "")
            prepared.append({"kind": "add", "target": target, "content": content})

        elif op.kind == "delete":
            target = workspace.resolve(op.path, must_exist=True, allow_dir=False)
            if target in root_paths:
                raise WorkspaceSecurityError("Refusing to delete a workspace root directory.")
            prepared.append({"kind": "delete", "target": target})

        elif op.kind == "update":
            src = workspace.resolve(op.path, must_exist=True, allow_dir=False)
            raw = src.read_bytes()
            if _is_binary_bytes(raw):
                raise ValueError(f"Cannot patch binary file: {workspace.rel_path(src)}")
            original_text = raw.decode("utf-8", errors="replace")
            line_sep = "\r\n" if "\r\n" in original_text else "\n"
            had_trailing_nl = original_text.endswith(("\n", "\r"))
            orig_lines = original_text.splitlines()
            new_lines = _apply_hunks(orig_lines, op.hunks or [], workspace.rel_path(src))

            no_eof = bool(op.hunks and op.hunks[-1].no_eof_newline)
            updated_text = line_sep.join(new_lines)
            if new_lines and (had_trailing_nl or not no_eof):
                updated_text += line_sep

            dst = src
            if op.move_to:
                dst = workspace.resolve(op.move_to, must_exist=False, allow_dir=False)
                if dst.exists() and dst != src:
                    raise FileExistsError(f"Move destination already exists: {workspace.rel_path(dst)}")

            diff_lines = list(
                difflib.unified_diff(
                    orig_lines,
                    new_lines,
                    fromfile=f"a/{workspace.rel_path(src)}",
                    tofile=f"b/{workspace.rel_path(dst)}",
                    lineterm="",
                    n=2,
                )
            )
            added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
            removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
            prepared.append(
                {
                    "kind": "update",
                    "src": src,
                    "dst": dst,
                    "content": updated_text,
                    "added": added,
                    "removed": removed,
                }
            )

    # Phase 2: execute validated filesystem mutations.
    summary_lines: list[str] = []
    changed_paths: list[str] = []

    for item in prepared:
        kind = item["kind"]
        if kind == "add":
            target = item["target"]
            target.parent.mkdir(parents=True, exist_ok=True)
            _write_text_atomic(target, item["content"])
            rel = workspace.rel_path(target)
            ev = watcher.record_mutation(target, "created", actor=actor, summary="patch add")
            summary_lines.append(f"A {rel} (rev {ev.rev})")
            changed_paths.append(rel)

        elif kind == "delete":
            target = item["target"]
            rel = workspace.rel_path(target)
            target.unlink()
            ev = watcher.record_mutation(target, "deleted", actor=actor, summary="patch delete")
            summary_lines.append(f"D {rel} (rev {ev.rev})")
            changed_paths.append(rel)

        elif kind == "update":
            src = item["src"]
            dst = item["dst"]
            src_rel = workspace.rel_path(src)
            dst_rel = workspace.rel_path(dst)
            diff_summary = f"+{item['added']}/-{item['removed']}"
            dst.parent.mkdir(parents=True, exist_ok=True)
            _write_text_atomic(dst, item["content"])
            if dst != src:
                src.unlink()
                watcher.record_mutation(src, "deleted", actor=actor, summary=f"moved -> {dst_rel}")
                ev = watcher.record_mutation(
                    dst, "created", actor=actor, summary=f"moved <- {src_rel} ({diff_summary})"
                )
                summary_lines.append(f"R {src_rel} -> {dst_rel} ({diff_summary}, rev {ev.rev})")
                changed_paths.append(dst_rel)
            else:
                ev = watcher.record_mutation(dst, "modified", actor=actor, summary=f"patch {diff_summary}")
                summary_lines.append(f"M {dst_rel} ({diff_summary}, rev {ev.rev})")
                changed_paths.append(dst_rel)

    header = f"Applied patch to {len(changed_paths)} file(s) | rev: {watcher.rev}"
    return {
        "text": "\n".join([header, *summary_lines]),
        "changed": changed_paths,
        "rev": watcher.rev,
    }
