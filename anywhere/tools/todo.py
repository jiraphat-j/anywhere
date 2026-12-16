"""Persistent per-workspace task checklist (`todo_list`) for multi-step AI workflows."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from ..fsutil import atomic_replace, chmod_private

VALID_TODO_STATUSES: tuple[str, ...] = ("pending", "in_progress", "completed", "cancelled")
VALID_TODO_PRIORITIES: tuple[str, ...] = ("low", "medium", "high")

_STATUS_ICON: dict[str, str] = {
    "pending": "[ ]",
    "in_progress": "[~]",
    "completed": "[x]",
    "cancelled": "[-]",
}


class TodoStore:
    """Thread-safe JSON-backed checklist stored inside Anywhere's state directory."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()

    @property
    def path(self) -> Path:
        return self._path

    def _load(self) -> list[dict[str, str]]:
        if not self._path.exists():
            return []
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        items = data.get("todos") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return []
        cleaned: list[dict[str, str]] = []
        for idx, item in enumerate(items, start=1):
            if not isinstance(item, dict):
                continue
            content = str(item.get("content") or "").strip()
            if not content:
                continue
            status = str(item.get("status") or "pending").strip().lower()
            if status not in VALID_TODO_STATUSES:
                status = "pending"
            priority = str(item.get("priority") or "medium").strip().lower()
            if priority not in VALID_TODO_PRIORITIES:
                priority = "medium"
            cleaned.append(
                {
                    "id": str(item.get("id") or idx).strip() or str(idx),
                    "content": content,
                    "status": status,
                    "priority": priority,
                    "owner": str(item.get("owner") or "agent").strip() or "agent",
                }
            )
        return cleaned

    def _save(self, items: list[dict[str, str]]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(f".{self._path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            payload = {"version": 1, "todos": items}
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

    def read(self) -> list[dict[str, str]]:
        with self._lock:
            return self._load()

    def write(self, todos: list[dict[str, Any]], *, actor: str) -> list[dict[str, str]]:
        if not isinstance(todos, list):
            raise ValueError("todos must be a list of todo objects.")
        normalized: list[dict[str, str]] = []
        for idx, raw in enumerate(todos, start=1):
            if not isinstance(raw, dict):
                raise ValueError(f"Todo item #{idx} must be an object.")
            content = str(raw.get("content") or "").strip()
            if not content:
                raise ValueError(f"Todo item #{idx} requires non-empty 'content'.")
            status = str(raw.get("status") or "pending").strip().lower()
            if status not in VALID_TODO_STATUSES:
                raise ValueError(
                    f"Todo item #{idx} invalid status {status!r}. Expected one of {VALID_TODO_STATUSES}."
                )
            priority = str(raw.get("priority") or "medium").strip().lower()
            if priority not in VALID_TODO_PRIORITIES:
                raise ValueError(
                    f"Todo item #{idx} invalid priority {priority!r}. Expected one of {VALID_TODO_PRIORITIES}."
                )
            item_id = str(raw.get("id") if raw.get("id") is not None else idx).strip() or str(idx)
            owner = str(raw.get("owner") or actor or "agent").strip() or "agent"
            normalized.append(
                {
                    "id": item_id,
                    "content": content,
                    "status": status,
                    "priority": priority,
                    "owner": owner,
                }
            )

        with self._lock:
            self._save(normalized)
        return normalized

    @staticmethod
    def format_list(items: list[dict[str, str]]) -> str:
        if not items:
            return "[todo_list | 0 item(s)]\n<no todos recorded>"
        counts: dict[str, int] = {k: 0 for k in VALID_TODO_STATUSES}
        for item in items:
            counts[item["status"]] = counts.get(item["status"], 0) + 1
        summary = ", ".join(f"{k}={v}" for k, v in counts.items() if v > 0)
        lines = [f"[todo_list | {len(items)} item(s) | {summary}]"]
        for item in items:
            icon = _STATUS_ICON.get(item["status"], "[ ]")
            lines.append(
                f"- {icon} ({item['id']}) [{item['priority']}] {item['content']} (by: {item['owner']})"
            )
        return "\n".join(lines)
