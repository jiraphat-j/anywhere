"""Real-time operator steering and task queue store for live AI input."""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .fsutil import atomic_replace, chmod_private
from .watcher import format_iso_utc, format_relative_age

VALID_KINDS: tuple[str, ...] = ("steer", "queue")
VALID_STATUSES: tuple[str, ...] = ("pending", "delivered", "in_progress", "done", "cancelled")
MAX_WAIT_SECONDS = 15.0


@dataclass
class QueueItem:
    id: int
    kind: str
    message: str
    to: str
    sender: str
    status: str
    created_iso: str
    created_epoch: float
    delivered_to: list[str] = field(default_factory=list)
    claimed_by: str | None = None
    note: str = ""
    updated_iso: str = ""
    updated_epoch: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "message": self.message,
            "to": self.to,
            "sender": self.sender,
            "status": self.status,
            "created_at": self.created_iso,
            "created_epoch": self.created_epoch,
            "age": format_relative_age(self.created_epoch),
            "delivered_to": list(self.delivered_to),
            "claimed_by": self.claimed_by,
            "note": self.note,
            "updated_at": self.updated_iso or self.created_iso,
            "updated_epoch": self.updated_epoch or self.created_epoch,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> QueueItem | None:
        try:
            item_id = int(raw["id"])
            kind = str(raw["kind"])
            message = str(raw["message"])
            if kind not in VALID_KINDS or not message.strip():
                return None
            status = str(raw.get("status") or "pending")
            if status not in VALID_STATUSES:
                status = "pending"
            created_epoch = float(raw.get("created_epoch") or time.time())
            created_iso = str(raw.get("created_at") or format_iso_utc(created_epoch))
            delivered = [str(x) for x in (raw.get("delivered_to") or []) if str(x).strip()]
            claimed = raw.get("claimed_by")
            claimed_by = str(claimed) if claimed else None
            updated_epoch = float(raw.get("updated_epoch") or created_epoch)
            updated_iso = str(raw.get("updated_at") or created_iso)
            return cls(
                id=item_id,
                kind=kind,
                message=message,
                to=str(raw.get("to") or "all"),
                sender=str(raw.get("sender") or "human"),
                status=status,
                created_iso=created_iso,
                created_epoch=created_epoch,
                delivered_to=delivered,
                claimed_by=claimed_by,
                note=str(raw.get("note") or ""),
                updated_iso=updated_iso,
                updated_epoch=updated_epoch,
            )
        except (KeyError, TypeError, ValueError):
            return None

    def copy(self) -> QueueItem:
        return QueueItem(
            id=self.id,
            kind=self.kind,
            message=self.message,
            to=self.to,
            sender=self.sender,
            status=self.status,
            created_iso=self.created_iso,
            created_epoch=self.created_epoch,
            delivered_to=list(self.delivered_to),
            claimed_by=self.claimed_by,
            note=self.note,
            updated_iso=self.updated_iso,
            updated_epoch=self.updated_epoch,
        )


class OperatorQueue:
    """Thread-safe persistent steer & follow-up task queue."""

    def __init__(
        self,
        path: Path,
        *,
        on_event: Callable[[str, QueueItem, str], None] | None = None,
    ) -> None:
        self._path = Path(path)
        self._on_event = on_event
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._items: list[QueueItem] = []
        self._next_id = 1
        self._load()

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> None:
        if not self._path.exists() or not self._path.is_file():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict):
            return
        raw_items = data.get("items") or []
        if not isinstance(raw_items, list):
            return
        loaded: list[QueueItem] = []
        max_id = 0
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            item = QueueItem.from_dict(raw)
            if item is not None:
                loaded.append(item)
                max_id = max(max_id, item.id)
        loaded.sort(key=lambda x: x.id)
        self._items = loaded
        raw_next = data.get("next_id")
        self._next_id = max(max_id + 1, int(raw_next) if isinstance(raw_next, int) else 1)

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(f".{self._path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        payload = {
            "version": 1,
            "next_id": self._next_id,
            "items": [item.to_dict() for item in self._items],
        }
        try:
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            chmod_private(tmp)
            atomic_replace(tmp, self._path)
            chmod_private(self._path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def _emit(self, events: list[tuple[str, QueueItem, str]]) -> None:
        if not events or self._on_event is None:
            return
        for event_type, item, detail in events:
            try:
                self._on_event(event_type, item, detail)
            except Exception:
                pass

    def add(
        self,
        *,
        kind: str,
        message: str,
        to: str = "all",
        sender: str = "human",
    ) -> QueueItem:
        clean_kind = (kind or "").strip().lower()
        if clean_kind not in VALID_KINDS:
            raise ValueError(f"Unsupported queue kind {kind!r}. Expected one of {VALID_KINDS}.")
        clean_msg = (message or "").strip()
        if not clean_msg:
            raise ValueError(f"{clean_kind.capitalize()} message cannot be empty.")
        clean_to = (to or "all").strip() or "all"
        clean_sender = (sender or "human").strip() or "human"

        now_epoch = time.time()
        now_iso = format_iso_utc(now_epoch)
        with self._lock:
            item = QueueItem(
                id=self._next_id,
                kind=clean_kind,
                message=clean_msg,
                to=clean_to,
                sender=clean_sender,
                status="pending",
                created_iso=now_iso,
                created_epoch=now_epoch,
                updated_iso=now_iso,
                updated_epoch=now_epoch,
            )
            self._next_id += 1
            self._items.append(item)
            self._save()
            self._cond.notify_all()
            snapshot = item.copy()

        self._emit([("added", snapshot, clean_sender)])
        return snapshot

    def deliver_steers(self, actor: str) -> list[QueueItem]:
        """Mark undelivered matching steers as delivered to `actor` and return them."""
        clean_actor = (actor or "unknown").strip() or "unknown"
        delivered: list[QueueItem] = []
        events: list[tuple[str, QueueItem, str]] = []
        now_epoch = time.time()
        now_iso = format_iso_utc(now_epoch)

        with self._lock:
            changed = False
            for item in self._items:
                if item.kind != "steer":
                    continue
                if item.status not in {"pending", "delivered"}:
                    continue
                if item.to not in {"all", clean_actor}:
                    continue
                if clean_actor in item.delivered_to:
                    continue
                item.delivered_to.append(clean_actor)
                item.status = "delivered"
                item.updated_iso = now_iso
                item.updated_epoch = now_epoch
                changed = True
                snap = item.copy()
                delivered.append(snap)
                events.append(("delivered", snap, clean_actor))
            if changed:
                self._save()

        self._emit(events)
        return delivered

    def pending_queue_for(self, actor: str) -> list[QueueItem]:
        """Non-mutating peek of pending queued follow-up items addressed to `actor` or `'all'`."""
        clean_actor = (actor or "unknown").strip() or "unknown"
        with self._lock:
            return [
                item.copy()
                for item in self._items
                if item.kind == "queue"
                and item.status == "pending"
                and item.to in {"all", clean_actor}
            ]

    def claim_next(self, actor: str, *, wait_seconds: float = 0.0) -> QueueItem | None:
        """Claim the next pending queued task for `actor`, optionally long-polling."""
        clean_actor = (actor or "unknown").strip() or "unknown"
        capped_wait = min(max(0.0, float(wait_seconds)), MAX_WAIT_SECONDS)
        deadline = time.monotonic() + capped_wait
        claimed_snap: QueueItem | None = None

        with self._lock:
            while True:
                for item in self._items:
                    if (
                        item.kind == "queue"
                        and item.status == "pending"
                        and item.to in {"all", clean_actor}
                    ):
                        now_epoch = time.time()
                        now_iso = format_iso_utc(now_epoch)
                        item.status = "in_progress"
                        item.claimed_by = clean_actor
                        if clean_actor not in item.delivered_to:
                            item.delivered_to.append(clean_actor)
                        item.updated_iso = now_iso
                        item.updated_epoch = now_epoch
                        self._save()
                        claimed_snap = item.copy()
                        break
                if claimed_snap is not None or capped_wait <= 0:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)

        if claimed_snap is not None:
            self._emit([("claimed", claimed_snap, clean_actor)])
        return claimed_snap

    def ack(self, item_id: int, *, actor: str, note: str = "") -> QueueItem:
        """Mark a steer or queued task as done."""
        clean_actor = (actor or "unknown").strip() or "unknown"
        clean_note = (note or "").strip()
        now_epoch = time.time()
        now_iso = format_iso_utc(now_epoch)
        with self._lock:
            for item in self._items:
                if item.id == item_id:
                    item.status = "done"
                    item.claimed_by = item.claimed_by or clean_actor
                    if clean_actor not in item.delivered_to:
                        item.delivered_to.append(clean_actor)
                    if clean_note:
                        item.note = clean_note
                    item.updated_iso = now_iso
                    item.updated_epoch = now_epoch
                    self._save()
                    snap = item.copy()
                    break
            else:
                raise KeyError(f"Queue item #{item_id} not found.")

        self._emit([("acked", snap, clean_actor)])
        return snap

    def cancel(self, item_id: int) -> QueueItem:
        """Cancel an active steer or queued item."""
        now_epoch = time.time()
        now_iso = format_iso_utc(now_epoch)
        with self._lock:
            for item in self._items:
                if item.id == item_id:
                    if item.status in {"done", "cancelled"}:
                        return item.copy()
                    item.status = "cancelled"
                    item.updated_iso = now_iso
                    item.updated_epoch = now_epoch
                    self._save()
                    snap = item.copy()
                    break
            else:
                raise KeyError(f"Queue item #{item_id} not found.")

        self._emit([("cancelled", snap, "human")])
        return snap

    def clear_pending(self) -> int:
        """Cancel all pending/delivered items in the queue."""
        now_epoch = time.time()
        now_iso = format_iso_utc(now_epoch)
        events: list[tuple[str, QueueItem, str]] = []
        with self._lock:
            count = 0
            for item in self._items:
                if item.status in {"pending", "delivered"}:
                    item.status = "cancelled"
                    item.updated_iso = now_iso
                    item.updated_epoch = now_epoch
                    count += 1
                    events.append(("cancelled", item.copy(), "human"))
            if count:
                self._save()

        self._emit(events)
        return count

    def list_items(
        self,
        *,
        include_done: bool = False,
        actor: str | None = None,
    ) -> list[QueueItem]:
        clean_actor = actor.strip() if actor else None
        with self._lock:
            result: list[QueueItem] = []
            for item in self._items:
                if not include_done and item.status in {"done", "cancelled"}:
                    continue
                if clean_actor and item.to not in {"all", clean_actor} and item.claimed_by != clean_actor:
                    continue
                result.append(item.copy())
            return result

    def counts(self) -> dict[str, int]:
        with self._lock:
            pending_steers = 0
            pending_queue = 0
            in_progress = 0
            for item in self._items:
                if item.kind == "steer" and item.status == "pending":
                    pending_steers += 1
                elif item.kind == "queue" and item.status == "pending":
                    pending_queue += 1
                elif item.status == "in_progress":
                    in_progress += 1
            return {
                "pending_steers": pending_steers,
                "pending_queue": pending_queue,
                "in_progress": in_progress,
            }
