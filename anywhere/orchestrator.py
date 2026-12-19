"""Model-agnostic Antigravity-style Plan -> Execute -> Self-Heal -> Review orchestrator."""

from __future__ import annotations

import json
import os
import posixpath
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .fsutil import atomic_replace, chmod_private
from .watcher import format_iso_utc
from .workspace import Workspace

VALID_ROLES: tuple[str, ...] = ("planner", "worker", "reviewer", "general")
VALID_DECISIONS: tuple[str, ...] = ("approve", "continue", "revise", "cancel")
MAX_WAIT_SECONDS = 25.0
DEFAULT_MAX_RETRIES = 2
PLAN_MD_FILENAME = ".anywhere-plan.md"


def _norm_rel_path(raw: str) -> str:
    cleaned = (raw or "").strip().replace("\\", "/")
    if not cleaned:
        return ""
    # Strip leading "./" and trailing "/"
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = posixpath.normpath(cleaned)
    if cleaned in {"", "."}:
        return "."
    return cleaned.strip("/")


def _paths_overlap(path_a: str, path_b: str) -> bool:
    a = _norm_rel_path(path_a)
    b = _norm_rel_path(path_b)
    if not a or not b:
        return False
    if a == "." or b == ".":
        return True
    if a == b:
        return True
    return a.startswith(b + "/") or b.startswith(a + "/")


def _git_output(cwd: Path, args: list[str], *, timeout: float = 5.0) -> str | None:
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
        if res.returncode != 0:
            return None
        return res.stdout
    except Exception:
        return None


class PlanOrchestrator:
    """Thread-safe persistent orchestrator with roles, parallel step locking, retries, and review packets."""

    def __init__(
        self,
        state_path: Path,
        workspace: Workspace,
        *,
        require_approval: bool = False,
        on_event: Callable[[str, str], None] | None = None,
    ) -> None:
        self._state_path = Path(state_path)
        self._workspace = workspace
        self._plan_md_path = workspace.primary_root / PLAN_MD_FILENAME
        self._require_approval = bool(require_approval)
        self._on_event = on_event
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._data: dict[str, Any] = self._load()

    def _blank_plan(self) -> dict[str, Any]:
        return {
            "id": 0,
            "goal": "",
            "summary": "",
            "phase": "idle",  # idle | awaiting_approval | executing | needs_review | completed
            "review_reason": "",
            "decision_note": "",
            "replan_if": [],
            "max_retries": DEFAULT_MAX_RETRIES,
            "steps": [],
            "handback_report": None,
            "created_by": "",
            "created_at": "",
            "updated_at": "",
        }

    def _blank(self) -> dict[str, Any]:
        return {
            "version": 1,
            "rev": 0,
            "roles": {},
            "plan": self._blank_plan(),
        }

    def _load(self) -> dict[str, Any]:
        if not self._state_path.exists():
            return self._blank()
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return self._blank()
        if not isinstance(raw, dict) or raw.get("version") != 1:
            return self._blank()
        raw.setdefault("rev", 0)
        if not isinstance(raw.get("roles"), dict):
            raw["roles"] = {}
        plan = raw.get("plan")
        if not isinstance(plan, dict):
            raw["plan"] = self._blank_plan()
        else:
            for k, v in self._blank_plan().items():
                plan.setdefault(k, v)
        return raw

    def _atomic_write_text(self, path: Path, content: str, *, private: bool = False) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(content, encoding="utf-8", newline="")
            if private:
                chmod_private(tmp)
            atomic_replace(tmp, path)
            if private:
                chmod_private(path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def _save_and_notify(self, *, notify: bool = True, render_md: bool = True) -> None:
        self._data["rev"] = int(self._data.get("rev", 0)) + 1
        self._atomic_write_text(self._state_path, json.dumps(self._data, indent=2), private=True)
        if render_md and self._data["plan"].get("steps"):
            try:
                self._atomic_write_text(self._plan_md_path, self._render_plan_md(), private=False)
            except OSError:
                pass
        if notify:
            self._cond.notify_all()

    def _emit(self, tag: str, message: str) -> None:
        if self._on_event is not None:
            try:
                self._on_event(tag, message)
            except Exception:
                pass

    @property
    def rev(self) -> int:
        with self._lock:
            return int(self._data.get("rev", 0))

    @property
    def phase(self) -> str:
        with self._lock:
            return str(self._data["plan"].get("phase", "idle"))

    @property
    def require_approval(self) -> bool:
        return self._require_approval

    def set_require_approval(self, enabled: bool) -> None:
        with self._lock:
            self._require_approval = bool(enabled)

    # ------------------------------------------------------------------
    # Roles
    # ------------------------------------------------------------------

    @staticmethod
    def validate_role(role: str) -> str:
        clean = (role or "").strip().lower()
        if clean not in VALID_ROLES:
            raise ValueError(f"Unsupported role {role!r}. Expected one of {VALID_ROLES}.")
        return clean

    def get_role(self, agent: str) -> str:
        clean = (agent or "").strip()
        if not clean:
            return "general"
        with self._lock:
            rec = self._data["roles"].get(clean)
            if isinstance(rec, dict) and rec.get("role") in VALID_ROLES:
                return str(rec["role"])
            return "general"

    def set_role(self, agent: str, role: str, *, by: str = "human", note: str = "") -> dict[str, Any]:
        target = (agent or "").strip()
        if not target:
            raise ValueError("Agent name cannot be empty.")
        clean_role = self.validate_role(role)
        now_iso = format_iso_utc(time.time())
        with self._lock:
            rec = {
                "role": clean_role,
                "assigned_by": (by or "human").strip() or "human",
                "note": (note or "").strip(),
                "updated_at": now_iso,
            }
            self._data["roles"][target] = rec
            self._save_and_notify(notify=False, render_md=False)
            out = dict(rec)
            out["agent"] = target
        self._emit("role", f"{target} -> {clean_role} (by {rec['assigned_by']})")
        return out

    def list_roles(self, known_agents: list[str] | None = None) -> dict[str, Any]:
        with self._lock:
            names = sorted(set(self._data["roles"].keys()) | set(known_agents or ()))
            agents: list[dict[str, Any]] = []
            for name in names:
                rec = self._data["roles"].get(name)
                if isinstance(rec, dict):
                    agents.append(
                        {
                            "agent": name,
                            "role": rec.get("role", "general"),
                            "assigned_by": rec.get("assigned_by", "default"),
                            "note": rec.get("note", ""),
                            "updated_at": rec.get("updated_at", ""),
                        }
                    )
                else:
                    agents.append(
                        {
                            "agent": name,
                            "role": "general",
                            "assigned_by": "default",
                            "note": "",
                            "updated_at": "",
                        }
                    )
            return {"agents": agents}

    # ------------------------------------------------------------------
    # Plan Lifecycle
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_steps(
        raw_steps: list[dict[str, Any]],
        *,
        default_max_retries: int,
        existing_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        if not raw_steps:
            raise ValueError("Plan must contain at least one step.")
        used_ids = set(existing_ids or ())
        counter = len(used_ids) + 1
        normalized: list[dict[str, Any]] = []
        for raw in raw_steps:
            if not isinstance(raw, dict):
                raise ValueError("Each step must be an object.")
            title = str(raw.get("title") or "").strip()
            instructions = str(raw.get("instructions") or raw.get("description") or "").strip()
            if not title:
                raise ValueError("Each step requires a non-empty 'title'.")
            if not instructions:
                instructions = title
            raw_id = str(raw.get("id") or "").strip()
            if not raw_id:
                while str(counter) in used_ids:
                    counter += 1
                raw_id = str(counter)
            if raw_id in used_ids:
                raise ValueError(f"Duplicate step id: {raw_id!r}")
            used_ids.add(raw_id)

            raw_files = raw.get("files") or []
            if isinstance(raw_files, str):
                raw_files = [raw_files]
            files = [_norm_rel_path(str(f)) for f in raw_files if _norm_rel_path(str(f))]

            raw_deps = raw.get("depends_on") or []
            if isinstance(raw_deps, str):
                raw_deps = [raw_deps]
            deps = [str(d).strip() for d in raw_deps if str(d).strip()]

            try:
                max_r = max(1, min(6, int(raw.get("max_retries", default_max_retries))))
            except (TypeError, ValueError):
                max_r = default_max_retries

            normalized.append(
                {
                    "id": raw_id,
                    "title": title,
                    "instructions": instructions,
                    "files": files,
                    "verify_cmd": str(raw.get("verify_cmd") or "").strip(),
                    "depends_on": deps,
                    "review_after": bool(raw.get("review_after", False)),
                    "max_retries": max_r,
                    "status": "pending",  # pending | in_progress | done | blocked | skipped
                    "claimed_by": "",
                    "attempts": 0,
                    "summary": "",
                    "verify_output": "",
                    "files_touched": [],
                    "error_history": [],
                    "updated_at": format_iso_utc(time.time()),
                }
            )
        return normalized

    def submit_plan(
        self,
        *,
        goal: str,
        steps: list[dict[str, Any]],
        actor: str,
        summary: str = "",
        replan_if: list[str] | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> dict[str, Any]:
        clean_goal = (goal or "").strip()
        if not clean_goal:
            raise ValueError("Plan 'goal' is required.")
        try:
            default_r = max(1, min(6, int(max_retries)))
        except (TypeError, ValueError):
            default_r = DEFAULT_MAX_RETRIES

        norm_steps = self._normalize_steps(steps, default_max_retries=default_r)
        now_iso = format_iso_utc(time.time())
        initial_phase = "awaiting_approval" if self._require_approval else "executing"
        replan_signs = [str(x).strip() for x in (replan_if or ()) if str(x).strip()]

        with self._lock:
            new_id = int(self._data["plan"].get("id", 0)) + 1
            plan = {
                "id": new_id,
                "goal": clean_goal,
                "summary": (summary or "").strip(),
                "phase": initial_phase,
                "review_reason": "",
                "decision_note": "",
                "replan_if": replan_signs,
                "max_retries": default_r,
                "steps": norm_steps,
                "handback_report": None,
                "created_by": actor,
                "created_at": now_iso,
                "updated_at": now_iso,
            }
            self._data["plan"] = plan
            self._save_and_notify(notify=True, render_md=True)
            out = json.loads(json.dumps(plan))

        self._emit("plan", f"#{new_id} submitted by {actor} ({len(norm_steps)} step(s), phase={initial_phase})")
        return out

    def approve_plan(self, *, by: str = "human") -> dict[str, Any]:
        now_iso = format_iso_utc(time.time())
        with self._lock:
            plan = self._data["plan"]
            if not plan.get("steps"):
                raise ValueError("No active plan to approve.")
            if plan.get("phase") != "awaiting_approval":
                raise ValueError(f"Plan is in phase {plan.get('phase')!r}, not 'awaiting_approval'.")
            plan["phase"] = "executing"
            plan["updated_at"] = now_iso
            self._save_and_notify(notify=True, render_md=True)
            out = json.loads(json.dumps(plan))
        self._emit("plan", f"#{out['id']} approved by {by} -> executing")
        return out

    def get_plan(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._data["plan"]))

    # ------------------------------------------------------------------
    # Worker Claiming & File-Scope Locking
    # ------------------------------------------------------------------

    def _active_locked_paths(self, *, exclude_actor: str) -> list[tuple[str, str, str]]:
        """Return list of `(locked_path, owner, step_id)` held by other workers."""
        locked: list[tuple[str, str, str]] = []
        plan = self._data["plan"]
        if plan.get("phase") != "executing":
            return locked
        for st in plan.get("steps", []):
            if st.get("status") != "in_progress":
                continue
            owner = str(st.get("claimed_by") or "")
            if not owner or owner == exclude_actor:
                continue
            for f in st.get("files", []):
                locked.append((str(f), owner, str(st["id"])))
        return locked

    def check_file_lock(self, rel_path: str, actor: str) -> None:
        """Raise PermissionError if `rel_path` is locked by another worker's active step."""
        norm = _norm_rel_path(rel_path)
        if not norm:
            return
        with self._lock:
            for locked_path, owner, step_id in self._active_locked_paths(exclude_actor=actor):
                if _paths_overlap(norm, locked_path):
                    raise PermissionError(
                        f"File '{norm}' is locked by worker '{owner}' on active step #{step_id}. "
                        "Claim a non-overlapping step or wait for that step to finish."
                    )

    def _find_claimable_step(self, worker: str) -> dict[str, Any] | None:
        plan = self._data["plan"]
        if plan.get("phase") != "executing":
            return None
        steps = plan.get("steps", [])
        status_by_id = {str(st["id"]): str(st.get("status")) for st in steps}
        other_locks = self._active_locked_paths(exclude_actor=worker)

        for st in steps:
            if st.get("status") != "pending":
                continue
            deps = st.get("depends_on") or []
            if any(status_by_id.get(str(d)) not in {"done", "skipped"} for d in deps):
                continue
            step_files = st.get("files") or []
            conflict = False
            for sf in step_files:
                for lp, _, _ in other_locks:
                    if _paths_overlap(str(sf), lp):
                        conflict = True
                        break
                if conflict:
                    break
            if conflict:
                continue
            return st
        return None

    def ready_step_count(self, worker: str) -> int:
        with self._lock:
            plan = self._data["plan"]
            if plan.get("phase") != "executing":
                return 0
            st = self._find_claimable_step(worker)
            if st is None:
                return 0
            steps = plan.get("steps", [])
            status_by_id = {str(s["id"]): str(s.get("status")) for s in steps}
            count = 0
            for s in steps:
                if s.get("status") == "pending" and all(
                    status_by_id.get(str(d)) in {"done", "skipped"} for d in (s.get("depends_on") or [])
                ):
                    count += 1
            return count

    def claim_step(self, worker: str, *, wait_seconds: float = 0.0) -> dict[str, Any] | None:
        clean_worker = (worker or "").strip() or "worker"
        capped_wait = max(0.0, min(MAX_WAIT_SECONDS, float(wait_seconds)))
        deadline = time.monotonic() + capped_wait

        with self._lock:
            while True:
                candidate = self._find_claimable_step(clean_worker)
                if candidate is not None:
                    now_iso = format_iso_utc(time.time())
                    candidate["status"] = "in_progress"
                    candidate["claimed_by"] = clean_worker
                    candidate["updated_at"] = now_iso
                    self._data["plan"]["updated_at"] = now_iso
                    self._save_and_notify(notify=True, render_md=True)
                    plan = self._data["plan"]
                    out = {
                        "plan_id": plan["id"],
                        "goal": plan["goal"],
                        "summary": plan["summary"],
                        "replan_if": list(plan.get("replan_if") or []),
                        "step": json.loads(json.dumps(candidate)),
                        "remaining_retries": max(0, int(candidate["max_retries"]) - int(candidate["attempts"])),
                    }
                    break
                if capped_wait <= 0:
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(timeout=remaining)

        self._emit("step", f"#{out['step']['id']} CLAIMED by {clean_worker}: {out['step']['title']}")
        return out

    # ------------------------------------------------------------------
    # Reporting, Self-Heal Retries & Hand-Back Escalation
    # ------------------------------------------------------------------

    def _find_step(self, step_id: str | None, worker: str) -> dict[str, Any]:
        steps = self._data["plan"].get("steps", [])
        if step_id is not None and str(step_id).strip():
            sid = str(step_id).strip()
            for st in steps:
                if str(st["id"]) == sid:
                    return st
            raise KeyError(f"Step #{sid} not found in current plan.")
        for st in steps:
            if st.get("status") == "in_progress" and st.get("claimed_by") == worker:
                return st
        raise ValueError("Specify 'step_id' (no active in_progress step found for this worker).")

    def report_step(
        self,
        *,
        worker: str,
        action: str,
        step_id: str | None = None,
        summary: str = "",
        error: str = "",
        verify_output: str = "",
        files_touched: list[str] | None = None,
        reason: str = "",
        question: str = "",
        completed: str = "",
        blockers: str = "",
        release: bool = False,
    ) -> dict[str, Any]:
        act = (action or "").strip().lower()
        now_iso = format_iso_utc(time.time())

        with self._lock:
            plan = self._data["plan"]
            if not plan.get("steps"):
                raise ValueError("No active plan.")

            if act == "handback":
                if step_id is not None and str(step_id).strip():
                    st = self._find_step(step_id, worker)
                    st["status"] = "blocked"
                    st["updated_at"] = now_iso
                plan["phase"] = "needs_review"
                plan["review_reason"] = (reason or "Worker escalated back to Planner for a decision").strip()
                plan["handback_report"] = {
                    "by": worker,
                    "step_id": str(step_id or "").strip(),
                    "reason": plan["review_reason"],
                    "completed": (completed or summary).strip(),
                    "blockers": (blockers or error).strip(),
                    "question": (question or "").strip(),
                    "at": now_iso,
                }
                plan["updated_at"] = now_iso
                self._save_and_notify(notify=True, render_md=True)
                self._emit("plan", f"HANDBACK by {worker}: {plan['review_reason'][:80]}")
                return {
                    "action": "handback",
                    "escalated": True,
                    "phase": "needs_review",
                    "review_reason": plan["review_reason"],
                }

            st = self._find_step(step_id, worker)
            sid = str(st["id"])

            if act == "complete":
                st["status"] = "done"
                if not st.get("claimed_by"):
                    st["claimed_by"] = worker
                st["summary"] = (summary or "Completed.").strip()
                st["verify_output"] = (verify_output or "").strip()[:4000]
                if files_touched:
                    st["files_touched"] = [_norm_rel_path(str(p)) for p in files_touched if _norm_rel_path(str(p))]
                st["updated_at"] = now_iso

                all_finished = all(s.get("status") in {"done", "skipped"} for s in plan["steps"])
                escalated = False
                if st.get("review_after"):
                    plan["phase"] = "needs_review"
                    plan["review_reason"] = f"Scheduled review checkpoint after step #{sid} ({st['title']})"
                    escalated = True
                elif all_finished:
                    plan["phase"] = "needs_review"
                    plan["review_reason"] = "All plan steps completed — ready for final Planner review"
                    escalated = True
                plan["updated_at"] = now_iso
                self._save_and_notify(notify=True, render_md=True)
                self._emit("step", f"#{sid} DONE by {worker}" + (" -> needs_review" if escalated else ""))
                return {
                    "action": "complete",
                    "step_id": sid,
                    "status": "done",
                    "escalated": escalated,
                    "phase": plan["phase"],
                    "review_reason": plan.get("review_reason", ""),
                }

            if act == "fail":
                st["attempts"] = int(st.get("attempts", 0)) + 1
                err_txt = (error or summary or "Verification or execution failed").strip()
                st.setdefault("error_history", []).append({"at": now_iso, "by": worker, "error": err_txt[:1500]})
                st["updated_at"] = now_iso
                max_r = int(st.get("max_retries", DEFAULT_MAX_RETRIES))
                if st["attempts"] >= max_r:
                    st["status"] = "blocked"
                    plan["phase"] = "needs_review"
                    plan["review_reason"] = f"Step #{sid} failed {st['attempts']}/{max_r} times — escalating to Planner"
                    plan["handback_report"] = {
                        "by": worker,
                        "step_id": sid,
                        "reason": plan["review_reason"],
                        "completed": (completed or "").strip(),
                        "blockers": err_txt[:1500],
                        "question": (question or "Please inspect the errors and revise/continue the plan.").strip(),
                        "at": now_iso,
                    }
                    plan["updated_at"] = now_iso
                    self._save_and_notify(notify=True, render_md=True)
                    self._emit("step", f"#{sid} BLOCKED ({st['attempts']}/{max_r}) -> needs_review")
                    return {
                        "action": "fail",
                        "step_id": sid,
                        "status": "blocked",
                        "attempts": st["attempts"],
                        "max_retries": max_r,
                        "escalated": True,
                        "phase": "needs_review",
                        "review_reason": plan["review_reason"],
                    }

                if release:
                    st["status"] = "pending"
                    st["claimed_by"] = ""
                else:
                    st["status"] = "in_progress"
                    st["claimed_by"] = worker
                plan["updated_at"] = now_iso
                self._save_and_notify(notify=True, render_md=True)
                self._emit("step", f"#{sid} RETRY {st['attempts']}/{max_r} by {worker}")
                return {
                    "action": "fail",
                    "step_id": sid,
                    "status": st["status"],
                    "attempts": st["attempts"],
                    "max_retries": max_r,
                    "escalated": False,
                    "phase": plan["phase"],
                    "message": f"Retry allowed ({st['attempts']}/{max_r}). Fix the issue and retry before escalating.",
                }

            raise ValueError(f"Unsupported worker_step action: {action!r}. Expected 'complete', 'fail', or 'handback'.")

    # ------------------------------------------------------------------
    # Planner Review, Wait & Decision
    # ------------------------------------------------------------------

    def wait_for_review(self, *, wait_seconds: float = 0.0) -> dict[str, Any]:
        capped_wait = max(0.0, min(MAX_WAIT_SECONDS, float(wait_seconds)))
        deadline = time.monotonic() + capped_wait
        with self._lock:
            start_rev = int(self._data.get("rev", 0))
            while True:
                phase = str(self._data["plan"].get("phase", "idle"))
                if phase in {"needs_review", "completed", "awaiting_approval"} or capped_wait <= 0:
                    break
                if int(self._data.get("rev", 0)) > start_rev:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)
            return json.loads(json.dumps(self._data["plan"]))

    def decide_plan(
        self,
        *,
        decision: str,
        actor: str,
        note: str = "",
        steps: list[dict[str, Any]] | None = None,
        reset_blocked: bool = True,
        replace_all: bool = False,
        replan_if: list[str] | None = None,
    ) -> dict[str, Any]:
        dec = (decision or "").strip().lower()
        if dec not in VALID_DECISIONS:
            raise ValueError(f"Invalid decision {decision!r}. Expected one of {VALID_DECISIONS}.")
        now_iso = format_iso_utc(time.time())

        with self._lock:
            plan = self._data["plan"]
            if not plan.get("steps") and dec != "cancel":
                raise ValueError("No active plan. Use `plan_submit` first.")

            plan["decision_note"] = (note or "").strip()
            if dec == "approve":
                plan["phase"] = "completed"
                plan["review_reason"] = ""
                plan["handback_report"] = None
            elif dec == "cancel":
                plan["phase"] = "idle"
                plan["review_reason"] = "Cancelled"
                for st in plan.get("steps", []):
                    if st.get("status") == "in_progress":
                        st["status"] = "pending"
                        st["claimed_by"] = ""
            elif dec == "continue":
                if reset_blocked:
                    for st in plan.get("steps", []):
                        if st.get("status") == "blocked":
                            st["status"] = "pending"
                            st["claimed_by"] = ""
                            st["attempts"] = 0
                if steps:
                    existing_ids = {str(s["id"]) for s in plan["steps"]}
                    added = self._normalize_steps(
                        steps,
                        default_max_retries=int(plan.get("max_retries", DEFAULT_MAX_RETRIES)),
                        existing_ids=existing_ids,
                    )
                    plan["steps"].extend(added)
                if replan_if is not None:
                    plan["replan_if"] = [str(x).strip() for x in replan_if if str(x).strip()]
                plan["review_reason"] = ""
                plan["handback_report"] = None
                plan["phase"] = "awaiting_approval" if self._require_approval else "executing"
            elif dec == "revise":
                if not steps:
                    raise ValueError("'steps' is required when decision='revise'.")
                kept = [] if replace_all else [s for s in plan["steps"] if s.get("status") == "done"]
                existing_ids = {str(s["id"]) for s in kept}
                new_steps = self._normalize_steps(
                    steps,
                    default_max_retries=int(plan.get("max_retries", DEFAULT_MAX_RETRIES)),
                    existing_ids=existing_ids,
                )
                plan["steps"] = kept + new_steps
                if replan_if is not None:
                    plan["replan_if"] = [str(x).strip() for x in replan_if if str(x).strip()]
                plan["review_reason"] = ""
                plan["handback_report"] = None
                plan["phase"] = "awaiting_approval" if self._require_approval else "executing"

            plan["updated_at"] = now_iso
            self._save_and_notify(notify=True, render_md=True)
            out = json.loads(json.dumps(plan))

        self._emit("plan", f"#{out['id']} decision={dec} by {actor} -> phase={out['phase']}")
        return out

    def build_review_packet(self, workspace: Workspace, *, max_diff_chars: int = 8000) -> str:
        """Build a compact, token-efficient digest for Planner review."""
        with self._lock:
            plan = json.loads(json.dumps(self._data["plan"]))

        phase = plan.get("phase", "idle")
        if not plan.get("steps"):
            return "[plan_review | phase=idle | no active plan]"

        lines = [
            f"[plan_review | plan=#{plan['id']} | phase={phase}]",
            f"Goal    : {plan['goal']}",
        ]
        if plan.get("summary"):
            lines.append(f"Summary : {plan['summary']}")
        if plan.get("review_reason"):
            lines.append(f"Trigger : {plan['review_reason']}")
        if plan.get("decision_note"):
            lines.append(f"Note    : {plan['decision_note']}")

        hb = plan.get("handback_report")
        if isinstance(hb, dict):
            lines.append("")
            lines.append(f"Hand-back ({hb.get('by', '?')} @ {hb.get('at', '')}): {hb.get('reason', '')}")
            if hb.get("blockers"):
                lines.append(f"  Blockers : {hb['blockers']}")
            if hb.get("question"):
                lines.append(f"  Question : {hb['question']}")

        lines.append("")
        lines.append("Steps:")
        active_locks: list[str] = []
        for st in plan["steps"]:
            owner = f" [{st['claimed_by']}]" if st.get("claimed_by") else ""
            att = f" attempts={st['attempts']}/{st['max_retries']}" if st.get("attempts") else ""
            deps = f" deps={','.join(st['depends_on'])}" if st.get("depends_on") else ""
            lines.append(f"- #{st['id']} [{st['status'].upper()}]{owner}{att}{deps}: {st['title']}")
            if st.get("summary"):
                lines.append(f"    summary: {st['summary'][:240]}")
            if st.get("verify_output"):
                lines.append(f"    verify : {st['verify_output'].replace(chr(10), ' ')[:200]}")
            if st.get("error_history"):
                last_err = st["error_history"][-1].get("error", "")
                lines.append(f"    last_err: {last_err.replace(chr(10), ' ')[:220]}")
            if st.get("status") == "in_progress" and st.get("files"):
                active_locks.append(f"{st['claimed_by']}: {', '.join(st['files'])}")

        if active_locks:
            lines.append("")
            lines.append("Active File Locks: " + " | ".join(active_locks))

        root = workspace.primary_root
        git_status = _git_output(root, ["status", "--short"])
        if git_status is not None:
            lines.append("")
            lines.append("Git Status:")
            lines.append(git_status.strip() or "(clean)")
            diff_stat = _git_output(root, ["diff", "--stat"])
            if diff_stat and diff_stat.strip():
                lines.append("")
                lines.append("Git Diff Stat:")
                lines.append(diff_stat.strip())
            if max_diff_chars > 0:
                diff_full = _git_output(root, ["diff", "--no-color"])
                if diff_full and diff_full.strip():
                    cap = max(500, int(max_diff_chars))
                    trimmed = diff_full.strip()
                    if len(trimmed) > cap:
                        trimmed = trimmed[:cap] + f"\n... [diff truncated at {cap} chars]"
                    lines.append("")
                    lines.append("Git Diff:")
                    lines.append(trimmed)

        return "\n".join(lines)

    def _render_plan_md(self) -> str:
        plan = self._data["plan"]
        lines = [
            f"# Orchestrator Plan #{plan['id']} — {plan['goal']}",
            "",
            f"- **Phase:** `{plan['phase']}`",
            f"- **Created by:** `{plan.get('created_by', '')}` | **Updated:** `{plan.get('updated_at', '')}`",
        ]
        if plan.get("summary"):
            lines.append(f"- **Summary:** {plan['summary']}")
        if plan.get("review_reason"):
            lines.append(f"- **Review trigger:** {plan['review_reason']}")
        if plan.get("replan_if"):
            lines.append(f"- **Re-plan if:** {'; '.join(plan['replan_if'])}")
        lines.extend(["", "## Steps", ""])
        for st in plan.get("steps", []):
            box = "x" if st["status"] == "done" else " "
            owner = f" (`{st['claimed_by']}`)" if st.get("claimed_by") else ""
            files = f" | files: {', '.join(f'`{f}`' for f in st['files'])}" if st.get("files") else ""
            lines.append(f"- [{box}] **#{st['id']} [{st['status'].upper()}]** {st['title']}{owner}{files}")
            if st.get("summary"):
                lines.append(f"  - Result: {st['summary']}")
            if st.get("error_history"):
                lines.append(f"  - Last error: {st['error_history'][-1]['error'][:200]}")
        lines.append("")
        return "\n".join(lines)
