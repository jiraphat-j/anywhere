"""Markdown-backed real-time AI-to-AI collaboration board."""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .fsutil import atomic_replace
from .watcher import MAX_WAIT_SECONDS, WorkspaceWatcher, format_iso_utc, format_relative_age

HEADER_RE = re.compile(
    r"^## #(?P<id>\d+) \| (?P<iso>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z) \| "
    r"from: `(?P<sender>[^`]+)` -> `(?P<to>[^`]+)`\s*$"
)
FILES_RE = re.compile(r"^- Files:\s*(?P<files>.+?)\s*$")
FILE_ITEM_RE = re.compile(r"`([^`]+)`")


def _parse_iso_epoch(iso_str: str) -> float:
    return datetime.strptime(iso_str, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


@dataclass(frozen=True)
class BoardMessage:
    id: int
    timestamp_iso: str
    timestamp_epoch: float
    sender: str
    to: str
    message: str
    files: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "timestamp": self.timestamp_iso,
            "age": format_relative_age(self.timestamp_epoch),
            "from": self.sender,
            "to": self.to,
            "message": self.message,
            "files": list(self.files),
        }


@dataclass
class AgentPresence:
    name: str
    last_seen_epoch: float
    last_seen_iso: str
    last_action: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent": self.name,
            "last_seen": self.last_seen_iso,
            "age": format_relative_age(self.last_seen_epoch),
            "last_action": self.last_action,
        }


class MarkdownBoard:
    """Thread-safe shared Markdown board stored at `<workspace>/<board_file>`."""

    def __init__(
        self,
        board_path: Path,
        *,
        watcher: WorkspaceWatcher | None = None,
        on_message: Callable[[BoardMessage], None] | None = None,
    ) -> None:
        self._path = Path(board_path)
        self._watcher = watcher
        self._on_message = on_message
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._messages: list[BoardMessage] = []
        self._agents: dict[str, AgentPresence] = {}
        self._next_id = 1
        self._load_existing()

    @property
    def path(self) -> Path:
        with self._lock:
            return self._path

    def switch_path(self, board_path: Path) -> None:
        """Point the board at a new workspace's Markdown file and reload messages."""
        with self._lock:
            self._path = Path(board_path)
            self._messages.clear()
            self._next_id = 1
            self._load_existing()
            self._cond.notify_all()

    @property
    def latest_id(self) -> int:
        with self._lock:
            return self._messages[-1].id if self._messages else 0

    def _load_existing(self) -> None:
        if not self._path.exists() or not self._path.is_file():
            return
        try:
            raw = self._path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return

        current_meta: dict[str, Any] | None = None
        body_lines: list[str] = []
        files_list: list[str] = []

        def _flush() -> None:
            nonlocal current_meta, body_lines, files_list
            if current_meta is None:
                return
            msg_text = "\n".join(body_lines).strip()
            msg = BoardMessage(
                id=current_meta["id"],
                timestamp_iso=current_meta["iso"],
                timestamp_epoch=current_meta["epoch"],
                sender=current_meta["sender"],
                to=current_meta["to"],
                message=msg_text,
                files=tuple(files_list),
            )
            self._messages.append(msg)
            self._next_id = max(self._next_id, msg.id + 1)
            current_meta = None
            body_lines = []
            files_list = []

        for line in raw.splitlines():
            m = HEADER_RE.match(line)
            if m:
                _flush()
                iso_str = m.group("iso")
                current_meta = {
                    "id": int(m.group("id")),
                    "iso": iso_str,
                    "epoch": _parse_iso_epoch(iso_str),
                    "sender": m.group("sender"),
                    "to": m.group("to"),
                }
                continue
            if current_meta is None:
                continue
            fm = FILES_RE.match(line)
            if fm and not body_lines:
                extracted = FILE_ITEM_RE.findall(fm.group("files"))
                files_list = extracted if extracted else [fm.group("files")]
                continue
            if line.strip() == "---":
                continue
            body_lines.append(line)
        _flush()

    def _render_markdown(self) -> str:
        lines = [
            "# Anywhere Agent Board",
            "",
            "> Real-time collaboration notes between AIs and operators.",
            "",
        ]
        for msg in self._messages:
            lines.append(
                f"## #{msg.id} | {msg.timestamp_iso} | from: `{msg.sender}` -> `{msg.to}`"
            )
            if msg.files:
                formatted_files = ", ".join(f"`{f}`" for f in msg.files)
                lines.append(f"- Files: {formatted_files}")
            lines.append("")
            lines.append(msg.message)
            lines.append("")
            lines.append("---")
            lines.append("")
        return "\n".join(lines)

    def _write_markdown(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        content = self._render_markdown()
        tmp = self._path.with_name(f".{self._path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(content, encoding="utf-8")
            atomic_replace(tmp, self._path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def touch_agent(self, name: str, action: str) -> None:
        clean = (name or "unknown").strip() or "unknown"
        now_epoch = time.time()
        with self._lock:
            self._agents[clean] = AgentPresence(
                name=clean,
                last_seen_epoch=now_epoch,
                last_seen_iso=format_iso_utc(now_epoch),
                last_action=action,
            )

    def list_agents(self) -> list[dict[str, Any]]:
        with self._lock:
            ordered = sorted(
                self._agents.values(),
                key=lambda item: item.last_seen_epoch,
                reverse=True,
            )
            return [item.to_dict() for item in ordered]

    def post(
        self,
        *,
        sender: str,
        message: str,
        to: str = "all",
        files: list[str] | None = None,
    ) -> BoardMessage:
        clean_sender = (sender or "unknown").strip().replace("`", "'") or "unknown"
        clean_to = (to or "all").strip().replace("`", "'") or "all"
        clean_msg = message.strip()
        if not clean_msg:
            raise ValueError("Board message cannot be empty.")
        clean_files = tuple(f.strip().replace("`", "'") for f in (files or []) if f and f.strip())

        now_epoch = time.time()
        now_iso = format_iso_utc(now_epoch)
        with self._lock:
            msg_id = self._next_id
            self._next_id += 1
            msg = BoardMessage(
                id=msg_id,
                timestamp_iso=now_iso,
                timestamp_epoch=now_epoch,
                sender=clean_sender,
                to=clean_to,
                message=clean_msg,
                files=clean_files,
            )
            self._messages.append(msg)
            self._agents[clean_sender] = AgentPresence(
                name=clean_sender,
                last_seen_epoch=now_epoch,
                last_seen_iso=now_iso,
                last_action="agent_board:post",
            )
            self._write_markdown()
            self._cond.notify_all()

        if self._watcher is not None:
            self._watcher.record_mutation(
                self._path,
                "modified",
                actor=clean_sender,
                summary=f"board #{msg.id} -> {clean_to}",
            )
        if self._on_message is not None:
            try:
                self._on_message(msg)
            except Exception:
                pass
        return msg

    def read(
        self,
        *,
        since_id: int = 0,
        limit: int = 20,
        to: str | None = None,
        exclude_sender: str | None = None,
        wait_seconds: float = 0.0,
    ) -> list[BoardMessage]:
        capped_wait = min(max(0.0, float(wait_seconds)), MAX_WAIT_SECONDS)
        clean_to = to.strip() if to else None

        def _filter() -> list[BoardMessage]:
            items: list[BoardMessage] = []
            for msg in self._messages:
                if msg.id <= since_id:
                    continue
                if exclude_sender and msg.sender == exclude_sender:
                    continue
                if clean_to and msg.to not in {"all", clean_to}:
                    continue
                items.append(msg)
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
            return matched
