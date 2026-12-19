"""Canonical workspace path confinement and root management."""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from pathlib import Path

IGNORED_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
    }
)


class WorkspaceError(Exception):
    """Base error for workspace operations."""


class WorkspaceSecurityError(WorkspaceError):
    """Raised when a path escapes approved workspace roots."""


@dataclass(frozen=True)
class WorkspaceRoot:
    """An approved directory root with a unique alias."""

    name: str
    path: Path


def _is_within(candidate: Path, root: Path) -> bool:
    return candidate == root or root in candidate.parents


class Workspace:
    """Confines all file and shell operations to canonical approved directories."""

    def __init__(self, roots: list[Path] | None = None) -> None:
        self._lock = threading.RLock()
        self._roots = self._validate_roots(roots or [Path.cwd()])

    @staticmethod
    def _validate_roots(raw_roots: list[Path]) -> list[WorkspaceRoot]:
        if not raw_roots:
            raise WorkspaceError("At least one workspace root is required.")
        resolved_roots: list[WorkspaceRoot] = []
        used_names: set[str] = set()
        for idx, raw in enumerate(raw_roots):
            canonical = Path(raw).expanduser().resolve()
            if not canonical.exists():
                raise WorkspaceError(f"Workspace root does not exist: {canonical}")
            if not canonical.is_dir():
                raise WorkspaceError(f"Workspace root is not a directory: {canonical}")
            base_name = canonical.name or f"root-{idx}"
            name = base_name
            suffix = 2
            while name in used_names:
                name = f"{base_name}-{suffix}"
                suffix += 1
            used_names.add(name)
            resolved_roots.append(WorkspaceRoot(name=name, path=canonical))
        return resolved_roots

    def set_roots(self, roots: list[Path]) -> list[WorkspaceRoot]:
        """Validate and atomically replace approved workspace roots."""
        resolved_roots = self._validate_roots(roots)
        with self._lock:
            self._roots = resolved_roots
            return list(self._roots)

    @property
    def roots(self) -> list[WorkspaceRoot]:
        with self._lock:
            return list(self._roots)

    @property
    def primary_root(self) -> Path:
        with self._lock:
            return self._roots[0].path

    def _find_containing_root(
        self, resolved: Path, roots: list[WorkspaceRoot] | None = None
    ) -> WorkspaceRoot | None:
        # Prefer the deepest matching root if roots are nested.
        active = roots if roots is not None else self.roots
        matches = [r for r in active if _is_within(resolved, r.path)]
        if not matches:
            return None
        return max(matches, key=lambda r: len(r.path.parts))

    def resolve(
        self,
        raw_path: str = ".",
        *,
        must_exist: bool = False,
        allow_dir: bool = True,
    ) -> Path:
        """Resolve a user/AI path strictly inside an approved workspace root."""
        if not isinstance(raw_path, str):
            raise WorkspaceSecurityError("Path must be a string.")
        if "\x00" in raw_path:
            raise WorkspaceSecurityError("Path contains null byte.")

        roots = self.roots
        primary = roots[0].path
        cleaned = raw_path.strip()
        if not cleaned or cleaned == ".":
            resolved = primary
        else:
            candidate = Path(cleaned)
            if candidate.is_absolute():
                resolved = candidate.resolve(strict=False)
            else:
                # For multi-root workspaces, allow `<root_name>/subpath` prefix.
                parts = candidate.parts
                matched_root = roots[0]
                rel_subpath = candidate
                if len(roots) > 1 and parts:
                    for root in roots:
                        if parts[0] == root.name:
                            matched_root = root
                            rel_subpath = Path(*parts[1:]) if len(parts) > 1 else Path(".")
                            break
                joined = matched_root.path / rel_subpath
                resolved = joined.resolve(strict=False)

        owner = self._find_containing_root(resolved, roots)
        if owner is None:
            raise WorkspaceSecurityError(
                f"Access denied: {raw_path!r} resolves outside approved workspace roots."
            )

        # Also check nearest existing ancestor in case of dangling symlinks escaping outside.
        probe = resolved
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        if probe.exists():
            real_probe = probe.resolve(strict=True)
            if self._find_containing_root(real_probe, roots) is None:
                raise WorkspaceSecurityError(
                    f"Access denied: symlink target for {raw_path!r} escapes workspace."
                )

        if must_exist and not resolved.exists():
            raise FileNotFoundError(f"Path not found: {self.rel_path(resolved)}")
        if not allow_dir and resolved.exists() and resolved.is_dir():
            raise IsADirectoryError(f"Expected a file, got directory: {self.rel_path(resolved)}")
        return resolved

    def rel_path(self, abs_path: Path) -> str:
        """Return a normalized POSIX relative path for display and tracking."""
        roots = self.roots
        resolved = Path(abs_path).resolve(strict=False)
        owner = self._find_containing_root(resolved, roots)
        if owner is None:
            return resolved.as_posix()
        rel = resolved.relative_to(owner.path)
        rel_str = "." if rel == Path(".") else rel.as_posix()
        if len(roots) == 1 or owner.path == roots[0].path:
            return rel_str
        return owner.name if rel_str == "." else f"{owner.name}/{rel_str}"

    def is_ignored(self, rel_path: str) -> bool:
        """Return True if any path segment is in the noisy-directory ignore list."""
        parts = [p for p in rel_path.replace("\\", "/").split("/") if p and p != "."]
        return any(part in IGNORED_DIR_NAMES for part in parts)

    def iter_files(self, start_dir: Path | None = None) -> list[Path]:
        """Walk non-ignored regular files strictly inside approved roots."""
        results: list[Path] = []
        roots = self.roots
        bases = [start_dir] if start_dir is not None else [r.path for r in roots]
        for base in bases:
            canonical_base = base.resolve(strict=False)
            if not canonical_base.exists() or not canonical_base.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(canonical_base, followlinks=False):
                current = Path(dirpath)
                # Prune ignored directories and symlinks in-place.
                dirnames[:] = sorted(
                    d
                    for d in dirnames
                    if d not in IGNORED_DIR_NAMES and not (current / d).is_symlink()
                )
                for filename in sorted(filenames):
                    file_path = current / filename
                    if file_path.is_symlink():
                        # Skip symlinks pointing outside roots; allow internal symlinks.
                        try:
                            target = file_path.resolve(strict=True)
                        except OSError:
                            continue
                        if self._find_containing_root(target, roots) is None:
                            continue
                    results.append(file_path)
        return results
