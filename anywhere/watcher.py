"""Real-time workspace file change watcher and metadata provider."""

from __future__ import annotations

import fnmatch
import hashlib
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .workspace import Workspace

MAX_HASH_BYTES = 8 * 1024 * 1024
MAX_EVENT_HISTORY = 2000
MAX_WAIT_SECONDS = 15.0


def format_iso_utc(epoch_seconds: float) -> str:
    """Format epoch seconds as an ISO-8601 UTC timestamp with second precision."""
    return datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_relative_age(epoch_seconds: float, now: float | None = None) -> str:
    """Format elapsed time since `epoch_seconds` as a compact human-readable string."""
    ref = time.time() if now is None else now
    delta = max(0, int(ref - epoch_seconds))
    if delta < 2:
        return "just now"
    if delta < 60:
        return f"{delta}s ago"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    return f"{delta // 86400}d ago"


def compute_sha256(path: Path) -> str:
    """Compute SHA-256 hex digest for files up to MAX_HASH_BYTES."""
    size = path.stat().st_size
    if size > MAX_HASH_BYTES:
        return f"size:{size}"
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class FileSnapshot:
    rel_path: str
    mtime_ns: int
    mtime_iso: str
    size: int
    sha256: str
    last_actor: str


@dataclass(frozen=True)
class ChangeEvent:
    rev: int
    event: str  # "created" | "modified" | "deleted"
    rel_path: str
    timestamp_iso: str
    timestamp_epoch: float
    size: int
    sha256: str
    actor: str
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "rev": self.rev,
            "event": self.event,
            "path": self.rel_path,
            "timestamp": self.timestamp_iso,
            "age": format_relative_age(self.timestamp_epoch),
            "size": self.size,
            "sha256": self.sha256[:12] if len(self.sha256) >= 12 else self.sha256,
            "actor": self.actor,
            "summary": self.summary,
        }


class WorkspaceWatcher:
    """Tracks live file metadata and changes across workspace roots."""

    def __init__(
        self,
        workspace: Workspace,
        *,
        poll_interval: float = 1.0,
        on_event: Callable[[ChangeEvent], None] | None = None,
        suppress_paths: set[str] | None = None,
    ) -> None:
        self._workspace = workspace
        self._poll_interval = max(0.1, float(poll_interval))
        self._on_event = on_event
        self._suppress_paths = set(suppress_paths or ())
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._snapshots: dict[str, FileSnapshot] = {}
        self._events: deque[ChangeEvent] = deque(maxlen=MAX_EVENT_HISTORY)
        self._rev = 0
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._seed_initial_snapshots()

    @property
    def rev(self) -> int:
        with self._lock:
            return self._rev

    def add_suppressed_path(self, rel_path: str) -> None:
        with self._lock:
            self._suppress_paths.add(rel_path)

    def reset(self) -> int:
        """Reset tracked snapshots/events and re-seed after a live workspace switch."""
        with self._lock:
            self._snapshots.clear()
            self._events.clear()
            self._rev += 1
            self._seed_initial_snapshots()
            self._cond.notify_all()
            return self._rev

    def _seed_initial_snapshots(self) -> None:
        for file_path in self._workspace.iter_files():
            rel = self._workspace.rel_path(file_path)
            try:
                st = file_path.stat()
                digest = compute_sha256(file_path)
            except OSError:
                continue
            self._snapshots[rel] = FileSnapshot(
                rel_path=rel,
                mtime_ns=st.st_mtime_ns,
                mtime_iso=format_iso_utc(st.st_mtime),
                size=st.st_size,
                sha256=digest,
                last_actor="initial",
            )

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._poll_loop,
                name="anywhere-watcher",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def _poll_loop(self) -> None:
        while not self._stop_event.wait(self._poll_interval):
            try:
                self.scan_once(actor="external")
            except Exception:
                # Never crash the background watcher thread on transient FS errors.
                continue

    def _emit_events(self, events: list[ChangeEvent]) -> None:
        if not events or self._on_event is None:
            return
        for ev in events:
            if ev.rel_path in self._suppress_paths:
                continue
            try:
                self._on_event(ev)
            except Exception:
                pass

    def scan_once(self, actor: str = "external") -> list[ChangeEvent]:
        """Scan workspace files and emit ChangeEvents for external creations/edits/deletions."""
        current_disk: dict[str, tuple[Path, int, float, int]] = {}
        for file_path in self._workspace.iter_files():
            rel = self._workspace.rel_path(file_path)
            try:
                st = file_path.stat()
            except OSError:
                continue
            current_disk[rel] = (file_path, st.st_mtime_ns, st.st_mtime, st.st_size)

        emitted: list[ChangeEvent] = []
        with self._lock:
            now_epoch = time.time()
            # Created or modified files
            for rel, (file_path, mtime_ns, mtime_epoch, size) in sorted(current_disk.items()):
                prev = self._snapshots.get(rel)
                if prev is None:
                    try:
                        digest = compute_sha256(file_path)
                    except OSError:
                        continue
                    mtime_iso = format_iso_utc(mtime_epoch)
                    self._snapshots[rel] = FileSnapshot(
                        rel_path=rel,
                        mtime_ns=mtime_ns,
                        mtime_iso=mtime_iso,
                        size=size,
                        sha256=digest,
                        last_actor=actor,
                    )
                    self._rev += 1
                    ev = ChangeEvent(
                        rev=self._rev,
                        event="created",
                        rel_path=rel,
                        timestamp_iso=mtime_iso,
                        timestamp_epoch=mtime_epoch,
                        size=size,
                        sha256=digest,
                        actor=actor,
                        summary=f"created ({size} B)",
                    )
                    self._events.append(ev)
                    emitted.append(ev)
                elif prev.mtime_ns != mtime_ns or prev.size != size:
                    try:
                        digest = compute_sha256(file_path)
                    except OSError:
                        continue
                    mtime_iso = format_iso_utc(mtime_epoch)
                    self._snapshots[rel] = FileSnapshot(
                        rel_path=rel,
                        mtime_ns=mtime_ns,
                        mtime_iso=mtime_iso,
                        size=size,
                        sha256=digest,
                        last_actor=actor,
                    )
                    if digest != prev.sha256 or prev.size != size:
                        self._rev += 1
                        ev = ChangeEvent(
                            rev=self._rev,
                            event="modified",
                            rel_path=rel,
                            timestamp_iso=mtime_iso,
                            timestamp_epoch=mtime_epoch,
                            size=size,
                            sha256=digest,
                            actor=actor,
                            summary=f"modified ({prev.size} -> {size} B)",
                        )
                        self._events.append(ev)
                        emitted.append(ev)

            # Deleted files
            deleted_keys = sorted(set(self._snapshots.keys()) - set(current_disk.keys()))
            for rel in deleted_keys:
                prev = self._snapshots.pop(rel)
                self._rev += 1
                ev = ChangeEvent(
                    rev=self._rev,
                    event="deleted",
                    rel_path=rel,
                    timestamp_iso=format_iso_utc(now_epoch),
                    timestamp_epoch=now_epoch,
                    size=0,
                    sha256=prev.sha256,
                    actor=actor,
                    summary="deleted",
                )
                self._events.append(ev)
                emitted.append(ev)

            if emitted:
                self._cond.notify_all()

        self._emit_events(emitted)
        return emitted

    def record_mutation(
        self,
        abs_path: Path,
        event: str,
        actor: str,
        summary: str = "",
    ) -> ChangeEvent:
        """Record a synchronous tool mutation immediately so actor and summary are exact."""
        rel = self._workspace.rel_path(abs_path)
        with self._lock:
            if event == "deleted" or not abs_path.exists():
                prev = self._snapshots.pop(rel, None)
                now_epoch = time.time()
                self._rev += 1
                ev = ChangeEvent(
                    rev=self._rev,
                    event="deleted",
                    rel_path=rel,
                    timestamp_iso=format_iso_utc(now_epoch),
                    timestamp_epoch=now_epoch,
                    size=0,
                    sha256=prev.sha256 if prev else "",
                    actor=actor,
                    summary=summary or "deleted",
                )
            else:
                st = abs_path.stat()
                digest = compute_sha256(abs_path)
                mtime_iso = format_iso_utc(st.st_mtime)
                actual_event = event
                if actual_event == "modified" and rel not in self._snapshots:
                    actual_event = "created"
                self._snapshots[rel] = FileSnapshot(
                    rel_path=rel,
                    mtime_ns=st.st_mtime_ns,
                    mtime_iso=mtime_iso,
                    size=st.st_size,
                    sha256=digest,
                    last_actor=actor,
                )
                self._rev += 1
                ev = ChangeEvent(
                    rev=self._rev,
                    event=actual_event,
                    rel_path=rel,
                    timestamp_iso=mtime_iso,
                    timestamp_epoch=st.st_mtime,
                    size=st.st_size,
                    sha256=digest,
                    actor=actor,
                    summary=summary or actual_event,
                )
            self._events.append(ev)
            self._cond.notify_all()

        self._emit_events([ev])
        return ev

    def file_metadata(self, abs_path: Path) -> dict[str, Any]:
        """Return live on-disk file metadata merged with latest known actor."""
        rel = self._workspace.rel_path(abs_path)
        st = abs_path.stat()
        digest = compute_sha256(abs_path)
        mtime_iso = format_iso_utc(st.st_mtime)
        now_epoch = time.time()
        with self._lock:
            snap = self._snapshots.get(rel)
            if snap is not None and snap.mtime_ns == st.st_mtime_ns and snap.sha256 == digest:
                last_actor = snap.last_actor
            else:
                last_actor = "external" if snap is not None else "unknown"
                self._snapshots[rel] = FileSnapshot(
                    rel_path=rel,
                    mtime_ns=st.st_mtime_ns,
                    mtime_iso=mtime_iso,
                    size=st.st_size,
                    sha256=digest,
                    last_actor=last_actor,
                )
            rev = self._rev
        return {
            "rel_path": rel,
            "mtime_iso": mtime_iso,
            "mtime_epoch": st.st_mtime,
            "age": format_relative_age(st.st_mtime, now=now_epoch),
            "size": st.st_size,
            "sha256": digest,
            "sha256_short": digest[:12],
            "last_actor": last_actor,
            "workspace_rev": rev,
        }

    def get_changes(
        self,
        *,
        since_rev: int | None = None,
        since_seconds: float | None = None,
        path_glob: str | None = None,
        wait_seconds: float = 0.0,
        exclude_actor: str | None = None,
        exclude_paths: set[str] | None = None,
        limit: int = 100,
    ) -> tuple[int, list[ChangeEvent]]:
        """Return `(current_rev, matching_events)` with optional bounded long-polling."""
        capped_wait = min(max(0.0, float(wait_seconds)), MAX_WAIT_SECONDS)
        cutoff_epoch = (time.time() - float(since_seconds)) if since_seconds is not None else None

        def _filter() -> list[ChangeEvent]:
            items: list[ChangeEvent] = []
            for ev in self._events:
                if since_rev is not None and ev.rev <= since_rev:
                    continue
                if cutoff_epoch is not None and ev.timestamp_epoch < cutoff_epoch:
                    continue
                if exclude_actor is not None and ev.actor == exclude_actor:
                    continue
                if exclude_paths and ev.rel_path in exclude_paths:
                    continue
                if path_glob and not fnmatch.fnmatch(ev.rel_path, path_glob):
                    continue
                items.append(ev)
            if limit > 0 and len(items) > limit:
                items = items[-limit:]
            return items

        deadline = time.monotonic() + capped_wait
        with self._lock:
            matched = _filter()
            while not matched and capped_wait > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)
                matched = _filter()
            return self._rev, matched
