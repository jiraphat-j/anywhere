"""Workspace text/regex search using ripgrep when available with pure-Python fallback."""

from __future__ import annotations

import fnmatch
import os
import re
import shutil
import subprocess
from collections import defaultdict
from pathlib import Path, PurePosixPath
from typing import Any

from ..watcher import WorkspaceWatcher
from ..workspace import IGNORED_DIR_NAMES, Workspace

MAX_SEARCH_FILE_BYTES = 2 * 1024 * 1024


def _search_with_ripgrep(
    rg_bin: str,
    workspace: Workspace,
    base_dir: Path,
    *,
    query: str,
    glob: str | None,
    regex: bool,
    case_sensitive: bool,
    max_results: int,
) -> list[tuple[Path, int, str]] | None:
    cmd = [
        rg_bin,
        "--line-number",
        "--with-filename",
        "--no-heading",
        "--color=never",
        "--max-count",
        str(max_results),
    ]
    if not regex:
        cmd.append("--fixed-strings")
    if not case_sensitive:
        cmd.append("--ignore-case")
    for ignored in sorted(IGNORED_DIR_NAMES):
        cmd.extend(["--glob", f"!{ignored}/**"])
    if glob:
        cmd.extend(["--glob", glob])
    cmd.extend(["--", query, str(base_dir)])

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None

    if proc.returncode not in (0, 1):
        return None

    hits: list[tuple[Path, int, str]] = []
    for line in proc.stdout.splitlines():
        # Handle Windows drive prefixes like C:\dir\file.py:12:text cleanly.
        m = re.match(r"^(.+?):(\d+):(.*)$", line)
        if not m:
            continue
        raw_file, raw_line, text = m.group(1), m.group(2), m.group(3)
        try:
            resolved = workspace.resolve(raw_file, must_exist=True, allow_dir=False)
        except Exception:
            continue
        hits.append((resolved, int(raw_line), text))
        if len(hits) >= max_results:
            break
    return hits


def _search_python(
    workspace: Workspace,
    base_dir: Path,
    *,
    query: str,
    glob: str | None,
    regex: bool,
    case_sensitive: bool,
    max_results: int,
) -> list[tuple[Path, int, str]]:
    flags = 0 if case_sensitive else re.IGNORECASE
    pattern = re.compile(query if regex else re.escape(query), flags)
    hits: list[tuple[Path, int, str]] = []

    files = [base_dir] if base_dir.is_file() else workspace.iter_files(base_dir)
    for file_path in files:
        rel = workspace.rel_path(file_path)
        if glob and not (fnmatch.fnmatch(rel, glob) or fnmatch.fnmatch(file_path.name, glob)):
            continue
        try:
            if file_path.stat().st_size > MAX_SEARCH_FILE_BYTES:
                continue
            raw = file_path.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        text = raw.decode("utf-8", errors="replace")
        for idx, line in enumerate(text.splitlines(), start=1):
            if pattern.search(line):
                hits.append((file_path, idx, line))
                if len(hits) >= max_results:
                    return hits
    return hits


def search_files(
    workspace: Workspace,
    watcher: WorkspaceWatcher,
    *,
    query: str,
    path: str = ".",
    glob: str | None = None,
    regex: bool = False,
    case_sensitive: bool = False,
    max_results: int = 100,
) -> dict[str, Any]:
    """Search files inside the workspace and return matches with latest file timestamps."""
    if not query:
        raise ValueError("query must be non-empty.")
    target = workspace.resolve(path, must_exist=True, allow_dir=True)
    cap = max(1, min(500, int(max_results)))

    rg_bin = shutil.which("rg")
    hits: list[tuple[Path, int, str]] | None = None
    engine = "python"
    if rg_bin and os.environ.get("ANYWHERE_NO_RG") != "1":
        hits = _search_with_ripgrep(
            rg_bin,
            workspace,
            target,
            query=query,
            glob=glob,
            regex=regex,
            case_sensitive=case_sensitive,
            max_results=cap,
        )
        if hits is not None:
            engine = "ripgrep"
    if hits is None:
        hits = _search_python(
            workspace,
            target,
            query=query,
            glob=glob,
            regex=regex,
            case_sensitive=case_sensitive,
            max_results=cap,
        )

    if not hits:
        return {
            "text": f"[search: {query!r} in {workspace.rel_path(target)} | engine: {engine} | 0 matches]",
            "matches": 0,
        }

    grouped: dict[Path, list[tuple[int, str]]] = defaultdict(list)
    for file_path, line_no, line_text in hits:
        grouped[file_path].append((line_no, line_text))

    lines: list[str] = [
        f"[search: {query!r} in {workspace.rel_path(target)} | engine: {engine} | {len(hits)} match(es) across {len(grouped)} file(s)]"
    ]
    for file_path, file_hits in grouped.items():
        meta = watcher.file_metadata(file_path)
        lines.append(
            f"\n-- {meta['rel_path']} (modified: {meta['mtime_iso']} ({meta['age']}) | by: {meta['last_actor']}) --"
        )
        for line_no, line_text in file_hits:
            snippet = line_text[:300] + ("..." if len(line_text) > 300 else "")
            lines.append(f"  {line_no}: {snippet}")

    return {"text": "\n".join(lines), "matches": len(hits)}


def _match_glob_candidate(rel_posix: str, filename: str, pattern: str) -> bool:
    pat = pattern.replace("\\", "/").strip()
    if not pat:
        return False
    if pat.startswith("./"):
        pat = pat[2:]
    patterns = [pat]
    if pat.startswith("**/") and len(pat) > 3:
        patterns.append(pat[3:])
    if "/**/" in pat:
        patterns.append(pat.replace("/**/", "/"))

    for p in patterns:
        if "/" not in p and fnmatch.fnmatch(filename, p):
            return True
        if fnmatch.fnmatch(rel_posix, p):
            return True
        try:
            if PurePosixPath(rel_posix).match(p):
                return True
        except ValueError:
            pass
    return False


def glob_files(
    workspace: Workspace,
    watcher: WorkspaceWatcher,
    *,
    pattern: str,
    path: str = ".",
    max_results: int = 100,
) -> dict[str, Any]:
    """Find files matching a glob pattern, sorted newest-modified first."""
    clean_pattern = pattern.strip()
    if not clean_pattern:
        raise ValueError("pattern must be non-empty.")

    target = workspace.resolve(path, must_exist=True, allow_dir=True)
    cap = max(1, min(500, int(max_results)))
    candidates = [target] if target.is_file() else workspace.iter_files(target)

    matched: list[tuple[int, str, Path]] = []
    for file_path in candidates:
        rel = workspace.rel_path(file_path)
        if target.is_dir():
            try:
                sub_rel = file_path.relative_to(target).as_posix()
            except ValueError:
                sub_rel = rel
        else:
            sub_rel = file_path.name

        if not (
            _match_glob_candidate(rel, file_path.name, clean_pattern)
            or _match_glob_candidate(sub_rel, file_path.name, clean_pattern)
        ):
            continue
        try:
            st = file_path.stat()
        except OSError:
            continue
        matched.append((st.st_mtime_ns, rel, file_path))

    # Newest modified first, tie-break alphabetically by relative path.
    matched.sort(key=lambda item: (-item[0], item[1]))
    total = len(matched)
    shown_items = matched[:cap]

    header = (
        f"[glob: {clean_pattern!r} in {workspace.rel_path(target)} | "
        f"showing {len(shown_items)}/{total} file(s)]"
    )
    if not shown_items:
        return {"text": f"{header}\n<no matching files>", "count": 0, "files": []}

    lines = [header]
    files_out: list[str] = []
    for _, rel, file_path in shown_items:
        files_out.append(rel)
        try:
            meta = watcher.file_metadata(file_path)
            lines.append(
                f"- {meta['rel_path']} | {meta['size']}B | "
                f"modified: {meta['mtime_iso']} ({meta['age']}) | by: {meta['last_actor']}"
            )
        except OSError:
            lines.append(f"- {rel}")

    if total > len(shown_items):
        lines.append(f"[... {total - len(shown_items)} more file(s) omitted (max_results={cap}) ...]")
    return {"text": "\n".join(lines), "count": total, "files": files_out}
