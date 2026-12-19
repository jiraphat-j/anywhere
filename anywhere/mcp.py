"""MCP JSON-RPC 2.0 dispatcher, tool schemas, and live multi-AI update piggybacking."""

from __future__ import annotations

import json
import platform
import re
import sys
import threading
from typing import Any, Callable

from . import __version__
from .board import MarkdownBoard
from .config import VALID_SHELLS, Config, PermissionMode
from .orchestrator import VALID_DECISIONS, PlanOrchestrator
from .queue import OperatorQueue
from .tools.desktop import DesktopController
from .tools.files import edit_file, list_dir, manage_file, read_file, write_file
from .tools.orchestrator_tools import export_artifact, repo_map, run_python, write_binary
from .tools.patch import apply_patch
from .tools.search import glob_files, search_files
from .tools.shell import ProcessManager
from .tools.todo import VALID_TODO_PRIORITIES, VALID_TODO_STATUSES, TodoStore
from .tools.web import web_fetch
from .watcher import WorkspaceWatcher, format_relative_age
from .workspace import Workspace

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2025-06-18", "2025-11-25")

RO_TOOLS = (
    "read_file",
    "list_dir",
    "search_files",
    "glob_files",
    "repo_map",
    "export_artifact",
    "plan_review",
    "workspace_changes",
    "agent_board",
    "operator_queue",
    "todo_list",
    "web_fetch",
)
EDIT_TOOLS = (
    "write_file",
    "write_binary",
    "edit_file",
    "apply_patch",
    "manage_file",
    "plan_submit",
    "plan_decide",
    "worker_claim",
    "worker_step",
)
FULL_TOOLS = ("exec_command", "run_python", "process_io")
DESKTOP_RO_TOOLS = ("screen_capture", "list_windows")
DESKTOP_FULL_TOOLS = ("desktop_action",)

PLANNER_ALLOWED_TOOLS: frozenset[str] = frozenset(RO_TOOLS + ("plan_submit", "plan_decide"))
REVIEWER_ALLOWED_TOOLS: frozenset[str] = frozenset(RO_TOOLS)
_PATCH_PATH_RE = re.compile(r"^\*\*\*\s+(?:Update|Add|Delete)\s+File:\s+(.+?)\s*$", re.MULTILINE)

MODE_ALLOWED_TOOLS: dict[PermissionMode, frozenset[str]] = {
    "ro": frozenset(RO_TOOLS),
    "edit": frozenset(RO_TOOLS + EDIT_TOOLS),
    "full": frozenset(RO_TOOLS + EDIT_TOOLS + FULL_TOOLS),
}

_AGENT_PARAM = {
    "type": "string",
    "description": "Optional agent/chat identifier (e.g. 'gemini-1', 'reviewer') for multi-AI attribution and live updates.",
}


def _schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    props = dict(properties)
    props["agent"] = _AGENT_PARAM
    return {
        "type": "object",
        "properties": props,
        "required": required or [],
        "additionalProperties": False,
    }


TOOL_SPECS: dict[str, dict[str, Any]] = {
    "read_file": {
        "name": "read_file",
        "description": (
            "Read a file in the workspace. Supports text files (with line numbers), images (PNG/JPG/WebP/GIF/BMP), "
            "audio (WAV/MP3/OGG), PDFs, Office docs (.docx/.xlsx/.pptx), and archives (.zip/.tar.*), "
            "plus live metadata (modified timestamp, relative age, last actor, sha256, and workspace rev)."
        ),
        "inputSchema": _schema(
            {
                "path": {"type": "string", "description": "Workspace-relative (or approved absolute) file path."},
                "start_line": {"type": "integer", "minimum": 1, "description": "1-based start line (default 1)."},
                "end_line": {"type": "integer", "minimum": 1, "description": "1-based inclusive end line."},
                "max_bytes": {"type": "integer", "minimum": 512, "maximum": 262144, "description": "Maximum bytes to return (default 65536)."},
            },
            required=["path"],
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    "list_dir": {
        "name": "list_dir",
        "description": "List files and directories with sizes, latest modified timestamps, and last actor.",
        "inputSchema": _schema(
            {
                "path": {"type": "string", "description": "Directory path (default '.')."},
                "recursive": {"type": "boolean", "description": "Recursively list files (default false)."},
                "max_entries": {"type": "integer", "minimum": 1, "maximum": 1000, "description": "Max entries to return (default 200)."},
            }
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    "search_files": {
        "name": "search_files",
        "description": "Search code and text files in the workspace (ripgrep when present, Python fallback), including file modified timestamps.",
        "inputSchema": _schema(
            {
                "query": {"type": "string", "description": "Literal substring or regex pattern to search for."},
                "path": {"type": "string", "description": "Subdirectory or file to search (default '.')."},
                "glob": {"type": "string", "description": "Optional filename/path glob filter (e.g. '*.py')."},
                "regex": {"type": "boolean", "description": "Treat query as regex (default false)."},
                "case_sensitive": {"type": "boolean", "description": "Case-sensitive search (default false)."},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 500, "description": "Maximum matches (default 100)."},
            },
            required=["query"],
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    "workspace_changes": {
        "name": "workspace_changes",
        "description": (
            "See real-time file creations, edits, and deletions across the workspace (including external/shell changes), "
            "with exact timestamps, sha256, and actor. Supports wait_seconds (up to 15s) to wait for another AI's edit."
        ),
        "inputSchema": _schema(
            {
                "since_rev": {"type": "integer", "minimum": 0, "description": "Only return changes with rev > since_rev."},
                "since_seconds": {"type": "number", "minimum": 0, "description": "Only return changes from the last N seconds."},
                "path_glob": {"type": "string", "description": "Optional glob filter (e.g. '*.py' or '*.txt')."},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 15, "description": "Long-poll wait up to 15s for a new change."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "description": "Max events to return (default 50)."},
            }
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    "agent_board": {
        "name": "agent_board",
        "description": (
            "Shared real-time Markdown collaboration board (.anywhere-board.md) so multiple AIs can exchange notes, "
            "bug findings, and handoffs, or list active AIs. Supports wait_seconds (up to 15s) to wait for replies."
        ),
        "inputSchema": _schema(
            {
                "action": {
                    "type": "string",
                    "enum": ["read", "post", "list_agents"],
                    "description": "Board action: 'post', 'read', or 'list_agents'.",
                },
                "message": {"type": "string", "description": "Message text (required for action='post')."},
                "to": {"type": "string", "description": "Recipient agent name or 'all' (default 'all')."},
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional related file paths referenced by this message.",
                },
                "since_id": {"type": "integer", "minimum": 0, "description": "Only return messages with id > since_id."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Max messages to return (default 20)."},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 15, "description": "Long-poll wait up to 15s when reading."},
            },
            required=["action"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    },
    "write_file": {
        "name": "write_file",
        "description": "Create or overwrite a file in the workspace. Pass expected_sha256 to guard against concurrent AI overwrites.",
        "inputSchema": _schema(
            {
                "path": {"type": "string", "description": "File path inside the workspace."},
                "content": {"type": "string", "description": "Full text content to write."},
                "expected_sha256": {"type": "string", "description": "Optional prior sha256 (full or 12-char prefix) for conflict safety."},
                "create_dirs": {"type": "boolean", "description": "Create missing parent directories (default true)."},
            },
            required=["path", "content"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    },
    "edit_file": {
        "name": "edit_file",
        "description": "Apply a targeted exact text replacement inside a workspace file and return a unified diff with new timestamp.",
        "inputSchema": _schema(
            {
                "path": {"type": "string", "description": "Existing workspace file path."},
                "old_text": {"type": "string", "description": "Exact existing text to replace."},
                "new_text": {"type": "string", "description": "Replacement text."},
                "replace_all": {"type": "boolean", "description": "Replace all occurrences (default false)."},
                "expected_sha256": {"type": "string", "description": "Optional prior sha256 (full or 12-char prefix) for conflict safety."},
            },
            required=["path", "old_text", "new_text"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    },
    "manage_file": {
        "name": "manage_file",
        "description": "Move/rename or delete a file or directory inside the workspace.",
        "inputSchema": _schema(
            {
                "action": {"type": "string", "enum": ["move", "delete"], "description": "Operation to perform."},
                "path": {"type": "string", "description": "Source path inside workspace."},
                "destination": {"type": "string", "description": "Destination path (required for action='move')."},
            },
            required=["action", "path"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    },
    "exec_command": {
        "name": "exec_command",
        "description": (
            "Run code, tests, builds, PowerShell, or Linux/bash commands inside the VM/container workspace. "
            "Pass optional 'shell' to select PowerShell, Linux bash/WSL, or cmd."
        ),
        "inputSchema": _schema(
            {
                "command": {"type": "string", "description": "Shell command to execute."},
                "cwd": {"type": "string", "description": "Working directory inside workspace (default '.')."},
                "shell": {
                    "type": "string",
                    "enum": list(VALID_SHELLS),
                    "description": "Optional shell override ('auto', 'powershell', 'pwsh', 'bash', 'zsh', 'wsl', 'cmd', 'sh').",
                },
                "sudo": {
                    "type": "boolean",
                    "description": "Run the command as root via sudo on Linux/macOS (requires operator opt-in via --allow-sudo or /sudo on; omit 'sudo' inside command).",
                },
                "timeout_seconds": {"type": "number", "minimum": 1, "maximum": 300, "description": "Timeout in seconds for foreground runs (default 60)."},
                "background": {"type": "boolean", "description": "Start as a background interactive session (default false)."},
                "env": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Extra environment variables."},
            },
            required=["command"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    },
    "process_io": {
        "name": "process_io",
        "description": "Inspect output, send stdin, check status, or kill a background session started by exec_command.",
        "inputSchema": _schema(
            {
                "session_id": {"type": "string", "description": "Session ID returned by exec_command(background=true)."},
                "action": {"type": "string", "enum": ["read", "write", "status", "kill"], "description": "Action to perform (default 'read')."},
                "input_text": {"type": "string", "description": "Text to send to stdin when action='write'."},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 15, "description": "Wait up to N seconds for new output (default 2)."},
            },
            required=["session_id"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    },
    "glob_files": {
        "name": "glob_files",
        "description": "Find files matching a glob pattern (e.g. '**/*.py' or 'src/**/*.ts'), sorted newest-modified first.",
        "inputSchema": _schema(
            {
                "pattern": {"type": "string", "description": "Glob pattern to match (e.g. '**/*.py', '*.json')."},
                "path": {"type": "string", "description": "Subdirectory to search under (default '.')."},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 500, "description": "Maximum files to return (default 100)."},
            },
            required=["pattern"],
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    "apply_patch": {
        "name": "apply_patch",
        "description": (
            "Apply an OpenCode/Codex-style multi-file patch ('*** Begin Patch' ... '*** Add File:' / "
            "'*** Update File:' / '*** Delete File:' / '*** Move to:' with @@ hunks) atomically across workspace files."
        ),
        "inputSchema": _schema(
            {
                "patch_text": {"type": "string", "description": "Full structured patch text."},
            },
            required=["patch_text"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    },
    "todo_list": {
        "name": "todo_list",
        "description": "Read or update the persistent task checklist for multi-step AI coding plans.",
        "inputSchema": _schema(
            {
                "action": {"type": "string", "enum": ["read", "write"], "description": "Action: 'read' or 'write'."},
                "todos": {
                    "type": "array",
                    "description": "Full updated checklist when action='write'.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "content": {"type": "string"},
                            "status": {"type": "string", "enum": list(VALID_TODO_STATUSES)},
                            "priority": {"type": "string", "enum": list(VALID_TODO_PRIORITIES)},
                            "owner": {"type": "string"},
                        },
                        "required": ["content"],
                    },
                },
            },
            required=["action"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    },
    "web_fetch": {
        "name": "web_fetch",
        "description": "Fetch a public http/https documentation or reference URL and return readable text or raw body (blocks localhost/private IPs).",
        "inputSchema": _schema(
            {
                "url": {"type": "string", "description": "Public http:// or https:// URL to fetch."},
                "timeout_seconds": {"type": "number", "minimum": 1, "maximum": 30, "description": "Request timeout in seconds (default 15)."},
                "max_chars": {"type": "integer", "minimum": 512, "maximum": 100000, "description": "Maximum characters to return (default 24000)."},
                "raw": {"type": "boolean", "description": "Return raw body without HTML-to-text extraction (default false)."},
            },
            required=["url"],
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    "operator_queue": {
        "name": "operator_queue",
        "description": (
            "Read, pull, or acknowledge real-time operator steering instructions and queued follow-up tasks. "
            "Supports wait_seconds (up to 15s) on action='next' to wait for new human tasks."
        ),
        "inputSchema": _schema(
            {
                "action": {
                    "type": "string",
                    "enum": ["peek", "next", "ack"],
                    "description": "Action: 'peek' (list active items), 'next' (claim next queued task), or 'ack' (mark item done).",
                },
                "id": {"type": "integer", "minimum": 1, "description": "Item ID to acknowledge when action='ack'."},
                "note": {"type": "string", "description": "Optional completion/ack note when action='ack'."},
                "include_done": {"type": "boolean", "description": "Include done/cancelled items when action='peek' (default false)."},
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 15, "description": "Long-poll wait up to 15s for action='next'."},
            },
            required=["action"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    },
    "screen_capture": {
        "name": "screen_capture",
        "description": (
            "Capture a screenshot of the host desktop (or a region / focused window) and return the PNG image "
            "with exact image-to-screen coordinate dimensions. Requires --computer-use."
        ),
        "inputSchema": _schema(
            {
                "region": {
                    "type": "object",
                    "properties": {
                        "x": {"type": "integer"},
                        "y": {"type": "integer"},
                        "width": {"type": "integer", "minimum": 1},
                        "height": {"type": "integer", "minimum": 1},
                    },
                    "required": ["x", "y", "width", "height"],
                    "description": "Optional screen region {x, y, width, height} to crop.",
                },
                "window_title": {"type": "string", "description": "Optional window title substring to focus & capture."},
                "max_width": {"type": "integer", "minimum": 256, "maximum": 3840, "description": "Max PNG width in pixels (default 1280)."},
            }
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    "list_windows": {
        "name": "list_windows",
        "description": "List visible desktop windows with positions and sizes, or focus a window by title. Requires --computer-use.",
        "inputSchema": _schema(
            {
                "focus": {"type": "string", "description": "Optional window title substring to bring to the foreground."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Max windows to return (default 40)."},
            }
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    "desktop_action": {
        "name": "desktop_action",
        "description": (
            "Perform GUI mouse/keyboard actions (click, double_click, right_click, move, drag, scroll, type_text, hotkey, wait) "
            "on the host desktop. Coordinates default to the last screen_capture image pixels. Requires --computer-use in full mode."
        ),
        "inputSchema": _schema(
            {
                "action": {
                    "type": "string",
                    "enum": ["click", "double_click", "right_click", "move", "drag", "scroll", "type_text", "hotkey", "wait"],
                    "description": "GUI action to perform.",
                },
                "x": {"type": "number", "description": "Target X coordinate."},
                "y": {"type": "number", "description": "Target Y coordinate."},
                "to_x": {"type": "number", "description": "Drag destination X coordinate."},
                "to_y": {"type": "number", "description": "Drag destination Y coordinate."},
                "button": {"type": "string", "enum": ["left", "right", "middle"], "description": "Mouse button (default 'left')."},
                "text": {"type": "string", "description": "Text to type for action='type_text'."},
                "keys": {"type": "string", "description": "Hotkey combo (e.g. 'ctrl+s', 'alt+tab', 'enter') for action='hotkey'."},
                "delta": {"type": "integer", "description": "Scroll wheel clicks (positive=up, negative=down) for action='scroll'."},
                "seconds": {"type": "number", "minimum": 0.05, "maximum": 15, "description": "Sleep duration for action='wait' (default 0.5)."},
                "coord_space": {"type": "string", "enum": ["image", "screen"], "description": "Coordinate space: 'image' (default) or 'screen'."},
                "screenshot_after": {"type": "boolean", "description": "Capture and attach a fresh screenshot after acting (default false)."},
                "max_width": {"type": "integer", "minimum": 256, "maximum": 3840, "description": "Max screenshot width when screenshot_after=true (default 1280)."},
            },
            required=["action"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    },
    # --- v0.2.0 Orchestrator & Token-Efficient Helpers ---
    "repo_map": {
        "name": "repo_map",
        "description": "Compact 1-call workspace overview (git branch/status/recent commits, file tree with sizes, and top-level symbols) to save Planner tokens.",
        "inputSchema": _schema(
            {
                "path": {"type": "string", "description": "Subdirectory root (default '.')."},
                "max_files": {"type": "integer", "minimum": 10, "maximum": 500},
                "include_symbols": {"type": "boolean"},
                "max_chars": {"type": "integer", "minimum": 1000, "maximum": 40000},
                "agent": _AGENT_PARAM,
            }
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    "write_binary": {
        "name": "write_binary",
        "description": "Decode base64 bytes and atomically write a binary file inside the workspace with optional SHA-256 verification.",
        "inputSchema": _schema(
            {
                "path": {"type": "string"},
                "content_base64": {"type": "string"},
                "expected_sha256": {"type": "string"},
                "overwrite": {"type": "boolean"},
                "create_dirs": {"type": "boolean"},
                "agent": _AGENT_PARAM,
            },
            required=["path", "content_base64"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    },
    "export_artifact": {
        "name": "export_artifact",
        "description": "Export a workspace image natively as MCP image content, or any file as chunked base64 with SHA-256.",
        "inputSchema": _schema(
            {
                "path": {"type": "string"},
                "offset": {"type": "integer", "minimum": 0},
                "max_bytes": {"type": "integer", "minimum": 1024, "maximum": 2097152},
                "as_image": {"type": "boolean"},
                "agent": _AGENT_PARAM,
            },
            required=["path"],
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    "run_python": {
        "name": "run_python",
        "description": "Execute inline or saved Python 3 code with exit code, timing, output capping, and automatic JSON stdout parsing.",
        "inputSchema": _schema(
            {
                "code": {"type": "string"},
                "cwd": {"type": "string"},
                "save_as": {"type": "string"},
                "args": {"type": "array", "items": {"type": "string"}},
                "timeout_seconds": {"type": "number", "minimum": 1, "maximum": 300},
                "env": {"type": "object", "additionalProperties": {"type": "string"}},
                "agent": _AGENT_PARAM,
            },
            required=["code"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    },
    "plan_submit": {
        "name": "plan_submit",
        "description": "Submit a structured multi-step execution plan for Worker agents (dependency-aware parallel steps, file locks, verify commands, replan_if triggers).",
        "inputSchema": _schema(
            {
                "goal": {"type": "string"},
                "summary": {"type": "string"},
                "steps": {
                    "type": "array",
                    "description": "Ordered step objects: [{id?, title, instructions, files?, verify_cmd?, depends_on?, review_after?, max_retries?}].",
                    "items": {"type": "object"},
                },
                "replan_if": {"type": "array", "items": {"type": "string"}},
                "max_retries": {"type": "integer", "minimum": 1, "maximum": 6},
                "agent": _AGENT_PARAM,
            },
            required=["goal", "steps"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    },
    "plan_review": {
        "name": "plan_review",
        "description": "Wait for Worker completion/escalation (optional `wait_seconds`) and return a compact review packet (step status, errors, hand-back report, trimmed git diff).",
        "inputSchema": _schema(
            {
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 25},
                "max_diff_chars": {"type": "integer", "minimum": 0, "maximum": 32000},
                "agent": _AGENT_PARAM,
            }
        ),
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True},
    },
    "plan_decide": {
        "name": "plan_decide",
        "description": "Planner decision after review: `approve` (complete), `continue` (reset blocked / append steps), `revise` (replace remaining steps), or `cancel`.",
        "inputSchema": _schema(
            {
                "decision": {"type": "string", "enum": list(VALID_DECISIONS)},
                "note": {"type": "string"},
                "steps": {"type": "array", "items": {"type": "object"}},
                "reset_blocked": {"type": "boolean"},
                "replace_all": {"type": "boolean"},
                "replan_if": {"type": "array", "items": {"type": "string"}},
                "agent": _AGENT_PARAM,
            },
            required=["decision"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    },
    "worker_claim": {
        "name": "worker_claim",
        "description": "Claim the next ready, dependency-satisfied, non-conflicting step from the active Planner plan (supports `wait_seconds` long-polling).",
        "inputSchema": _schema(
            {
                "wait_seconds": {"type": "number", "minimum": 0, "maximum": 25},
                "agent": _AGENT_PARAM,
            }
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    },
    "worker_step": {
        "name": "worker_step",
        "description": "Report step outcome to the Orchestrator: `complete` (done), `fail` (self-heal retry up to max_retries, then escalate), or `handback` (immediate Planner escalation).",
        "inputSchema": _schema(
            {
                "action": {"type": "string", "enum": ["complete", "fail", "handback"]},
                "step_id": {"type": "string"},
                "summary": {"type": "string"},
                "verify_output": {"type": "string"},
                "files_touched": {"type": "array", "items": {"type": "string"}},
                "error": {"type": "string"},
                "reason": {"type": "string"},
                "question": {"type": "string"},
                "completed": {"type": "string"},
                "blockers": {"type": "string"},
                "release": {"type": "boolean"},
                "agent": _AGENT_PARAM,
            },
            required=["action"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    },
}


class McpRuntime:
    """Executes MCP JSON-RPC 2.0 requests and manages per-actor live update cursors."""

    def __init__(
        self,
        *,
        config: Config,
        workspace: Workspace,
        watcher: WorkspaceWatcher,
        board: MarkdownBoard,
        processes: ProcessManager,
        queue: OperatorQueue | None = None,
        orchestrator: PlanOrchestrator | None = None,
        desktop: DesktopController | None = None,
        on_activity: Callable[[str, str, str, bool], None] | None = None,
    ) -> None:
        self._config = config
        self._workspace = workspace
        self._watcher = watcher
        self._board = board
        self._processes = processes
        self._queue = queue or OperatorQueue(config.state_dir / "queue.json")
        self._orchestrator = orchestrator or PlanOrchestrator(
            config.state_dir / "plan.json",
            workspace,
            require_approval=config.require_approval,
        )
        self._desktop = desktop or DesktopController()
        self._on_activity = on_activity
        self._cursor_lock = threading.Lock()
        self._cursors: dict[str, tuple[int, int]] = {}
        self._board_rel = workspace.rel_path(board.path)
        self._todos = TodoStore(config.state_dir / "todos.json")

    def on_workspace_switched(self) -> None:
        """Refresh cached board relative path and clear per-actor live update cursors."""
        self._board_rel = self._workspace.rel_path(self._board.path)
        with self._cursor_lock:
            self._cursors.clear()

    def _allowed_tools(self, actor: str | None = None) -> frozenset[str]:
        base = set(MODE_ALLOWED_TOOLS[self._config.mode])
        if self._config.computer_use:
            base.update(DESKTOP_RO_TOOLS)
            if self._config.mode == "full":
                base.update(DESKTOP_FULL_TOOLS)
        if actor:
            role = self._orchestrator.get_role(actor)
            if role == "planner" and not self._config.planner_edit:
                base &= set(PLANNER_ALLOWED_TOOLS) | set(DESKTOP_RO_TOOLS)
            elif role == "reviewer":
                base &= set(REVIEWER_ALLOWED_TOOLS) | set(DESKTOP_RO_TOOLS)
        return frozenset(base)

    def tool_definitions(self, actor: str | None = None) -> list[dict[str, Any]]:
        allowed = self._allowed_tools(actor=actor)
        order = RO_TOOLS + EDIT_TOOLS + FULL_TOOLS + DESKTOP_RO_TOOLS + DESKTOP_FULL_TOOLS
        return [TOOL_SPECS[name] for name in order if name in allowed]

    def _build_instructions(self, actor: str = "") -> str:
        role = self._orchestrator.get_role(actor) if actor else "general"
        desktop_note = (
            "Desktop computer-use tools (`screen_capture`, `list_windows`, `desktop_action`) are ENABLED; "
            "always capture a screenshot first and use returned image pixel coordinates. "
            if self._config.computer_use
            else ""
        )
        sudo_note = (
            "Elevated sudo is ENABLED on this host: pass `sudo: true` on `exec_command` to install system packages or run root commands (do NOT prefix `sudo` inside `command`). "
            if self._config.allow_sudo
            else ""
        )
        role_note = ""
        if role == "planner":
            role_note = (
                "ROLE=PLANNER (token-saving mode): Inspect efficiently with `repo_map`, `read_file`, `search_files`, and `plan_review`. "
                "Delegate implementation via `plan_submit(goal=..., steps=[...], replan_if=[...])` so Workers edit and run tests; "
                "use `plan_review(wait_seconds=20)` and `plan_decide(decision='approve'|'continue'|'revise'|'cancel')` to guide execution. "
            )
        elif role == "worker":
            role_note = (
                "ROLE=WORKER: Loop with `worker_claim(wait_seconds=20)` -> execute & verify the step -> "
                "`worker_step(action='complete'|'fail'|'handback', ...)`. Self-heal up to max_retries before escalating; "
                "hand back immediately if a `replan_if` trigger occurs or a design decision is needed. "
            )
        elif role == "reviewer":
            role_note = "ROLE=REVIEWER (read-only): Inspect diffs and artifacts with `plan_review`, `repo_map`, `read_file`, and `agent_board`. "

        return (
            f"Connected to Anywhere ({__version__}) at workspace '{self._workspace.primary_root.name}' "
            f"(permission mode: {self._config.mode}, role: {role}). "
            f"Host OS: {platform.system()} | Default shell: {self._processes.default_shell_name} "
            f"| Available shells: {', '.join(self._processes.available_shells)} | Python: {sys.executable}. "
            f"{role_note}"
            "Use repo_map, read_file (supports text, images, audio, PDFs, Office docs, and archives), "
            "write_file, write_binary, export_artifact, edit_file, apply_patch, manage_file, glob_files, todo_list, web_fetch, run_python, and exec_command "
            "(with optional `shell` like 'powershell', 'pwsh', 'bash', 'zsh', 'wsl', or 'cmd') "
            "to explore, plan, write, edit, delete, and run code. "
            f"{desktop_note}{sudo_note}"
            "Every read_file and list_dir response includes live file metadata (modified ISO timestamp, age, sha256, and last actor). "
            f"Use `agent_board` (stored at `{self._board_rel}`) and `workspace_changes` to coordinate with other AIs working on the same workspace. "
            "If a tool response contains [LIVE OPERATOR STEER], apply the human's steering instruction immediately before continuing. "
            "If [OPERATOR QUEUE] shows pending follow-up tasks, call operator_queue(action='next') to claim the next task and operator_queue(action='ack', id=...) when finished. "
            "Pass your consistent `agent` name (e.g. 'planner-1', 'worker-1') on calls so roles, file locks, and live updates stay cleanly attributed."
        )

    def handle_jsonrpc(self, payload: Any, *, auth_actor: str) -> tuple[int, dict[str, Any] | None]:
        if (
            not isinstance(payload, dict)
            or payload.get("jsonrpc") != "2.0"
            or not isinstance(payload.get("method"), str)
        ):
            return 400, {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid request"},
            }

        if "id" not in payload:
            return 202, None

        req_id = payload["id"]
        if isinstance(req_id, bool) or not isinstance(req_id, (str, int)):
            return 400, {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid id"},
            }

        method = payload["method"]
        params = payload.get("params") or {}
        if not isinstance(params, dict):
            return 200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params"},
            }

        if method == "initialize":
            requested = params.get("protocolVersion")
            proto = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else "2025-11-25"
            return 200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "anywhere", "version": __version__},
                    "instructions": self._build_instructions(auth_actor),
                },
            }

        if method == "ping":
            return 200, {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return 200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": self.tool_definitions(actor=auth_actor)},
            }

        if method != "tools/call":
            return 200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }

        tool_name = params.get("name")
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(tool_name, str) or not isinstance(args, dict):
            return 200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid tool call parameters"},
            }

        if tool_name not in TOOL_SPECS:
            return 200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": f"Unknown tool: {tool_name}"},
            }

        raw_agent = args.get("agent")
        actor = raw_agent.strip() if isinstance(raw_agent, str) and raw_agent.strip() else auth_actor
        actor_role = self._orchestrator.get_role(actor)
        allowed = self._allowed_tools(actor=actor)
        if tool_name not in allowed:
            mode_allowed = self._allowed_tools(actor=None)
            if tool_name in mode_allowed and actor_role == "planner" and not self._config.planner_edit:
                msg = (
                    f"Tool '{tool_name}' is restricted for role='planner' to save Planner quota. "
                    "Delegate edits/commands via `plan_submit` / `plan_decide` (or operator can run `/planner-edit on`)."
                )
            elif tool_name in mode_allowed and actor_role == "reviewer":
                msg = f"Tool '{tool_name}' is disabled for read-only role='reviewer'."
            elif tool_name in DESKTOP_RO_TOOLS + DESKTOP_FULL_TOOLS and not self._config.computer_use:
                msg = f"Tool '{tool_name}' requires --computer-use (or `/desktop on`)."
            else:
                msg = f"Tool '{tool_name}' is disabled in '{self._config.mode}' mode."
            return 200, {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32602,
                    "message": msg,
                },
            }

        self._board.touch_agent(actor, tool_name)

        is_error = False
        extra_content: list[dict[str, Any]] = []
        try:
            dispatched = self._dispatch_tool(tool_name, args, actor)
            if isinstance(dispatched, dict):
                text = str(dispatched.get("text", ""))
                raw_extra = dispatched.get("extra_content")
                if isinstance(raw_extra, list):
                    extra_content = list(raw_extra)
            else:
                text = dispatched
        except Exception as exc:
            is_error = True
            text = f"Error ({type(exc).__name__}): {exc}"

        footer = self._collect_live_updates(actor=actor, current_tool=tool_name)
        if footer:
            text = f"{text}\n\n{footer}"

        orch_footer = self._collect_orchestrator_sync(actor=actor, actor_role=actor_role, current_tool=tool_name)
        if orch_footer:
            text = f"{text}\n\n{orch_footer}"

        steer_banner, queue_footer = self._collect_operator_signals(
            actor=actor, current_tool=tool_name
        )
        if queue_footer:
            text = f"{text}\n\n{queue_footer}"
        if steer_banner:
            text = f"{steer_banner}\n\n{text}"

        if self._on_activity is not None:
            summary = self._summarize_call(tool_name, args)
            try:
                self._on_activity(actor, tool_name, summary, is_error)
            except Exception:
                pass

        content_blocks: list[dict[str, Any]] = [{"type": "text", "text": text}, *extra_content]
        return 200, {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "isError": is_error,
                "content": content_blocks,
            },
        }

    def _summarize_call(self, tool_name: str, args: dict[str, Any]) -> str:
        if "path" in args:
            return str(args["path"])
        if "command" in args:
            cmd = str(args["command"]).strip().replace("\n", " ")
            prefix = "SUDO: " if args.get("sudo") else ""
            preview = cmd[:60] + ("..." if len(cmd) > 60 else "")
            return f"{prefix}{preview}"
        if "query" in args:
            return repr(args["query"])
        if "action" in args:
            return str(args["action"])
        return ""

    def _collect_live_updates(self, *, actor: str, current_tool: str) -> str:
        with self._cursor_lock:
            prev_rev, prev_msg_id = self._cursors.get(actor, (0, 0))
            latest_rev = self._watcher.rev
            latest_msg_id = self._board.latest_id
            self._cursors[actor] = (latest_rev, latest_msg_id)

        if current_tool in {"workspace_changes", "agent_board"}:
            return ""
        if latest_rev <= prev_rev and latest_msg_id <= prev_msg_id:
            return ""

        lines: list[str] = []
        if latest_rev > prev_rev:
            _, events = self._watcher.get_changes(since_rev=prev_rev, limit=30)
            filtered = [
                ev
                for ev in events
                if ev.actor not in {actor, f"{actor}:exec"}
                and not (ev.rel_path == self._board_rel and ev.summary.startswith("board #"))
            ]
            for ev in filtered[-8:]:
                age = format_relative_age(ev.timestamp_epoch)
                detail = f": {ev.summary}" if ev.summary else ""
                lines.append(
                    f"- {ev.event.upper()} `{ev.rel_path}` ({ev.timestamp_iso}, {age}, by {ev.actor}){detail}"
                )

        if latest_msg_id > prev_msg_id:
            msgs = self._board.read(
                since_id=prev_msg_id,
                to=actor,
                exclude_sender=actor,
                limit=5,
            )
            for msg in msgs:
                age = format_relative_age(msg.timestamp_epoch)
                preview = msg.message.replace("\n", " ")
                if len(preview) > 160:
                    preview = preview[:157] + "..."
                files_note = f" [files: {', '.join(msg.files)}]" if msg.files else ""
                lines.append(
                    f"- MSG #{msg.id} from `{msg.sender}` -> `{msg.to}` ({age}){files_note}: {preview}"
                )

        if not lines:
            return ""
        header = (
            f"---\n[Live updates since your last action (rev {prev_rev} -> {latest_rev}, "
            f"board #{prev_msg_id} -> #{latest_msg_id})]"
        )
        return "\n".join([header, *lines])

    def _collect_operator_signals(self, *, actor: str, current_tool: str) -> tuple[str, str]:
        steers = self._queue.deliver_steers(actor)
        steer_banner = ""
        if steers:
            steer_lines = ["=== [LIVE OPERATOR STEER — APPLY IMMEDIATELY] ==="]
            for st in steers:
                age = format_relative_age(st.created_epoch)
                steer_lines.append(
                    f"- STEER #{st.id} from `{st.sender}` -> `{st.to}` ({age}): {st.message}"
                )
                steer_lines.append(
                    f'  (Acknowledge with `operator_queue(action="ack", id={st.id})` once applied.)'
                )
            steer_lines.append("=================================================")
            steer_banner = "\n".join(steer_lines)

        queue_footer = ""
        if current_tool != "operator_queue":
            pending_q = self._queue.pending_queue_for(actor)
            if pending_q:
                q_lines = [
                    f"---\n[OPERATOR QUEUE: {len(pending_q)} pending follow-up(s)]"
                ]
                for item in pending_q[:5]:
                    age = format_relative_age(item.created_epoch)
                    preview = item.message.replace("\n", " ")
                    if len(preview) > 140:
                        preview = preview[:137] + "..."
                    q_lines.append(
                        f"- QUEUE #{item.id} from `{item.sender}` -> `{item.to}` ({age}): {preview}"
                    )
                if len(pending_q) > 5:
                    q_lines.append(f"  (... and {len(pending_q) - 5} more queued item(s))")
                q_lines.append(
                    'Call `operator_queue(action="next")` when ready to take the next queued input.'
                )
                queue_footer = "\n".join(q_lines)

        return steer_banner, queue_footer

    def _collect_orchestrator_sync(self, *, actor: str, actor_role: str, current_tool: str) -> str:
        if current_tool in {"plan_review", "plan_submit", "plan_decide", "worker_claim", "worker_step"}:
            return ""
        phase = self._orchestrator.phase
        if actor_role == "planner" and phase == "needs_review":
            return "---\n[Orchestrator: plan is NEEDS_REVIEW — call `plan_review()` to inspect summary & diff.]"
        if actor_role == "worker" and phase == "executing":
            ready = self._orchestrator.ready_step_count(actor)
            if ready > 0:
                return f"---\n[Orchestrator: {ready} ready plan step(s) — call `worker_claim()` to pick up work.]"
        return ""

    def _check_mutation_lock(self, raw_path: str, actor: str) -> None:
        if not raw_path:
            return
        try:
            target = self._workspace.resolve(raw_path, must_exist=False, allow_dir=True)
            rel = self._workspace.rel_path(target)
        except Exception:
            return
        self._orchestrator.check_file_lock(rel, actor)

    def _dispatch_tool(self, name: str, args: dict[str, Any], actor: str) -> str | dict[str, Any]:
        if name == "read_file":
            return read_file(
                self._workspace,
                self._watcher,
                path=str(args["path"]),
                start_line=int(args.get("start_line", 1)),
                end_line=int(args["end_line"]) if args.get("end_line") is not None else None,
                max_bytes=int(args.get("max_bytes", 65536)),
            )

        if name == "list_dir":
            return list_dir(
                self._workspace,
                self._watcher,
                path=str(args.get("path", ".")),
                recursive=bool(args.get("recursive", False)),
                max_entries=int(args.get("max_entries", 200)),
            )["text"]

        if name == "search_files":
            return search_files(
                self._workspace,
                self._watcher,
                query=str(args["query"]),
                path=str(args.get("path", ".")),
                glob=str(args["glob"]) if args.get("glob") is not None else None,
                regex=bool(args.get("regex", False)),
                case_sensitive=bool(args.get("case_sensitive", False)),
                max_results=int(args.get("max_results", 100)),
            )["text"]

        if name == "write_file":
            self._check_mutation_lock(str(args["path"]), actor)
            return write_file(
                self._workspace,
                self._watcher,
                path=str(args["path"]),
                content=str(args["content"]),
                actor=actor,
                expected_sha256=(
                    str(args["expected_sha256"]) if args.get("expected_sha256") is not None else None
                ),
                create_dirs=bool(args.get("create_dirs", True)),
            )["text"]

        if name == "edit_file":
            self._check_mutation_lock(str(args["path"]), actor)
            return edit_file(
                self._workspace,
                self._watcher,
                path=str(args["path"]),
                old_text=str(args["old_text"]),
                new_text=str(args["new_text"]),
                actor=actor,
                replace_all=bool(args.get("replace_all", False)),
                expected_sha256=(
                    str(args["expected_sha256"]) if args.get("expected_sha256") is not None else None
                ),
            )["text"]

        if name == "manage_file":
            self._check_mutation_lock(str(args["path"]), actor)
            if args.get("destination") is not None:
                self._check_mutation_lock(str(args["destination"]), actor)
            return manage_file(
                self._workspace,
                self._watcher,
                action=str(args["action"]),
                path=str(args["path"]),
                actor=actor,
                destination=str(args["destination"]) if args.get("destination") is not None else None,
            )["text"]

        if name == "exec_command":
            return self._processes.exec_command(
                command=str(args["command"]),
                cwd=str(args.get("cwd", ".")),
                timeout_seconds=float(args.get("timeout_seconds", 60.0)),
                background=bool(args.get("background", False)),
                env=args.get("env") if isinstance(args.get("env"), dict) else None,
                actor=actor,
                shell=str(args["shell"]) if args.get("shell") is not None else None,
                sudo=bool(args.get("sudo", False)),
                allow_sudo=bool(self._config.allow_sudo),
            )["text"]

        if name == "process_io":
            return self._processes.process_io(
                session_id=str(args["session_id"]),
                action=str(args.get("action", "read")),
                input_text=str(args["input_text"]) if args.get("input_text") is not None else None,
                wait_seconds=float(args.get("wait_seconds", 2.0)),
            )["text"]

        if name == "workspace_changes":
            since_rev = int(args["since_rev"]) if args.get("since_rev") is not None else None
            since_seconds = (
                float(args["since_seconds"]) if args.get("since_seconds") is not None else None
            )
            path_glob = str(args["path_glob"]) if args.get("path_glob") is not None else None
            wait_seconds = float(args.get("wait_seconds", 0.0))
            limit = max(1, min(200, int(args.get("limit", 50))))
            rev, events = self._watcher.get_changes(
                since_rev=since_rev,
                since_seconds=since_seconds,
                path_glob=path_glob,
                wait_seconds=wait_seconds,
                limit=limit,
            )
            if not events:
                return f"[workspace_changes | current_rev: {rev} | 0 matching changes]"
            lines = [f"[workspace_changes | current_rev: {rev} | {len(events)} event(s)]"]
            for ev in events:
                age = format_relative_age(ev.timestamp_epoch)
                short_sha = ev.sha256[:12] if ev.sha256 else "-"
                detail = f" | {ev.summary}" if ev.summary else ""
                lines.append(
                    f"- rev {ev.rev} | {ev.event.upper()} `{ev.rel_path}` | "
                    f"{ev.timestamp_iso} ({age}) | by: {ev.actor} | sha256: {short_sha}{detail}"
                )
            return "\n".join(lines)

        if name == "agent_board":
            action = str(args.get("action", "read"))
            if action == "list_agents":
                agents = self._board.list_agents()
                if not agents:
                    return "[agent_board | no active agents recorded yet]"
                lines = [f"[agent_board | {len(agents)} known agent(s)]"]
                for item in agents:
                    lines.append(
                        f"- `{item['agent']}` | last seen: {item['last_seen']} ({item['age']}) | last_action: {item['last_action']}"
                    )
                return "\n".join(lines)

            if action == "post":
                raw_files = args.get("files")
                files_list = [str(f) for f in raw_files] if isinstance(raw_files, list) else None
                msg = self._board.post(
                    sender=actor,
                    message=str(args.get("message", "")),
                    to=str(args.get("to", "all")),
                    files=files_list,
                )
                return (
                    f"Posted message #{msg.id} to `{msg.to}` at {msg.timestamp_iso} "
                    f"(saved in `{self._board_rel}`)."
                )

            if action == "read":
                since_id = int(args.get("since_id", 0))
                limit = max(1, min(100, int(args.get("limit", 20))))
                wait_seconds = float(args.get("wait_seconds", 0.0))
                to_filter = str(args["to"]) if args.get("to") is not None else None
                msgs = self._board.read(
                    since_id=since_id,
                    limit=limit,
                    to=to_filter,
                    wait_seconds=wait_seconds,
                )
                if not msgs:
                    return f"[agent_board ({self._board_rel}) | latest_id: {self._board.latest_id} | 0 matching messages]"
                lines = [
                    f"[agent_board ({self._board_rel}) | latest_id: {self._board.latest_id} | showing {len(msgs)} message(s)]"
                ]
                for msg in msgs:
                    age = format_relative_age(msg.timestamp_epoch)
                    files_note = f" | files: {', '.join(msg.files)}" if msg.files else ""
                    lines.append(
                        f"\n## #{msg.id} | {msg.timestamp_iso} ({age}) | `{msg.sender}` -> `{msg.to}`{files_note}\n{msg.message}"
                    )
                return "\n".join(lines)

            raise ValueError(f"Unsupported agent_board action: {action!r}")

        if name == "glob_files":
            return glob_files(
                self._workspace,
                self._watcher,
                pattern=str(args["pattern"]),
                path=str(args.get("path", ".")),
                max_results=int(args.get("max_results", 100)),
            )["text"]

        if name == "apply_patch":
            for m in _PATCH_PATH_RE.finditer(str(args["patch_text"])):
                self._check_mutation_lock(m.group(1), actor)
            return apply_patch(
                self._workspace,
                self._watcher,
                patch_text=str(args["patch_text"]),
                actor=actor,
            )["text"]

        if name == "repo_map":
            return repo_map(
                self._workspace,
                path=str(args.get("path", ".")),
                max_files=int(args.get("max_files", 120)),
                include_symbols=bool(args.get("include_symbols", True)),
                max_chars=int(args.get("max_chars", 12000)),
            )["text"]

        if name == "write_binary":
            self._check_mutation_lock(str(args["path"]), actor)
            return write_binary(
                self._workspace,
                self._watcher,
                path=str(args["path"]),
                content_base64=str(args["content_base64"]),
                actor=actor,
                expected_sha256=(
                    str(args["expected_sha256"]) if args.get("expected_sha256") is not None else None
                ),
                overwrite=bool(args.get("overwrite", True)),
                create_dirs=bool(args.get("create_dirs", True)),
            )["text"]

        if name == "export_artifact":
            return export_artifact(
                self._workspace,
                path=str(args["path"]),
                offset=int(args.get("offset", 0)),
                max_bytes=int(args.get("max_bytes", 196608)),
                as_image=bool(args.get("as_image", True)),
            )

        if name == "run_python":
            if args.get("save_as"):
                self._check_mutation_lock(str(args["save_as"]), actor)
            return run_python(
                self._workspace,
                self._watcher,
                code=str(args["code"]),
                actor=actor,
                cwd=str(args["cwd"]) if args.get("cwd") is not None else None,
                save_as=str(args["save_as"]) if args.get("save_as") is not None else None,
                args=[str(a) for a in args["args"]] if isinstance(args.get("args"), list) else None,
                timeout_seconds=float(args.get("timeout_seconds", 60.0)),
                env=args.get("env") if isinstance(args.get("env"), dict) else None,
            )["text"]

        if name == "plan_submit":
            raw_steps = args.get("steps")
            if not isinstance(raw_steps, list):
                raise ValueError("'steps' must be a list of step objects.")
            plan = self._orchestrator.submit_plan(
                goal=str(args["goal"]),
                summary=str(args.get("summary") or ""),
                steps=raw_steps,
                replan_if=args.get("replan_if") if isinstance(args.get("replan_if"), list) else None,
                max_retries=int(args.get("max_retries", 2)),
                actor=actor,
            )
            return (
                f"Submitted Plan #{plan['id']} ({len(plan['steps'])} step(s), phase={plan['phase']}): {plan['goal']}.\n"
                + (
                    "Waiting for human `/approve` before Workers can start."
                    if plan["phase"] == "awaiting_approval"
                    else "Workers can now claim ready steps via `worker_claim()`. Call `plan_review(wait_seconds=20)` when ready to inspect progress."
                )
            )

        if name == "plan_review":
            wait_seconds = float(args.get("wait_seconds", 0.0))
            if wait_seconds > 0:
                self._orchestrator.wait_for_review(wait_seconds=wait_seconds)
            return self._orchestrator.build_review_packet(
                self._workspace,
                max_diff_chars=int(args.get("max_diff_chars", 8000)),
            )

        if name == "plan_decide":
            plan = self._orchestrator.decide_plan(
                decision=str(args["decision"]),
                actor=actor,
                note=str(args.get("note") or ""),
                steps=args.get("steps") if isinstance(args.get("steps"), list) else None,
                reset_blocked=bool(args.get("reset_blocked", True)),
                replace_all=bool(args.get("replace_all", False)),
                replan_if=args.get("replan_if") if isinstance(args.get("replan_if"), list) else None,
            )
            return f"Plan #{plan['id']} decision `{args['decision']}` applied -> phase={plan['phase']}."

        if name == "worker_claim":
            claimed = self._orchestrator.claim_step(actor, wait_seconds=float(args.get("wait_seconds", 0.0)))
            if claimed is None:
                return f"[worker_claim | no ready step available | phase={self._orchestrator.phase}]"
            st = claimed["step"]
            files_txt = ", ".join(st.get("files") or []) or "(unspecified)"
            replan_txt = "; ".join(claimed.get("replan_if") or []) or "none"
            return (
                f"[worker_claim | plan=#{claimed['plan_id']} | step=#{st['id']} | retries_left={claimed['remaining_retries']}]\n"
                f"Goal         : {claimed['goal']}\n"
                f"Title        : {st['title']}\n"
                f"Instructions : {st['instructions']}\n"
                f"Files (lock) : {files_txt}\n"
                f"Verify cmd   : {st.get('verify_cmd') or '(run relevant verification)'}\n"
                f"Re-plan if   : {replan_txt}\n"
                f"Report with `worker_step(action='complete'|'fail'|'handback', step_id='{st['id']}', ...)`."
            )

        if name == "worker_step":
            res = self._orchestrator.report_step(
                worker=actor,
                action=str(args["action"]),
                step_id=str(args["step_id"]) if args.get("step_id") is not None else None,
                summary=str(args.get("summary") or ""),
                error=str(args.get("error") or ""),
                verify_output=str(args.get("verify_output") or ""),
                files_touched=args.get("files_touched") if isinstance(args.get("files_touched"), list) else None,
                reason=str(args.get("reason") or ""),
                question=str(args.get("question") or ""),
                completed=str(args.get("completed") or ""),
                blockers=str(args.get("blockers") or ""),
                release=bool(args.get("release", False)),
            )
            return json.dumps(res, indent=2)

        if name == "todo_list":
            action = str(args.get("action", "read"))
            if action == "read":
                return TodoStore.format_list(self._todos.read())
            if action == "write":
                raw_todos = args.get("todos")
                if not isinstance(raw_todos, list):
                    raise ValueError("'todos' list is required when action='write'.")
                updated = self._todos.write(raw_todos, actor=actor)
                return TodoStore.format_list(updated)
            raise ValueError(f"Unsupported todo_list action: {action!r}. Expected 'read' or 'write'.")

        if name == "web_fetch":
            return web_fetch(
                url=str(args["url"]),
                timeout_seconds=float(args.get("timeout_seconds", 15.0)),
                max_chars=int(args.get("max_chars", 24000)),
                raw=bool(args.get("raw", False)),
            )["text"]

        if name == "screen_capture":
            raw_region = args.get("region")
            region = (
                {
                    "x": int(raw_region["x"]),
                    "y": int(raw_region["y"]),
                    "width": int(raw_region["width"]),
                    "height": int(raw_region["height"]),
                }
                if isinstance(raw_region, dict)
                else None
            )
            return self._desktop.screen_capture(
                region=region,
                window_title=str(args["window_title"]) if args.get("window_title") is not None else None,
                max_width=int(args.get("max_width", 1280)),
            )

        if name == "list_windows":
            return self._desktop.list_windows(
                focus=str(args["focus"]) if args.get("focus") is not None else None,
                limit=int(args.get("limit", 40)),
            )["text"]

        if name == "desktop_action":
            return self._desktop.desktop_action(
                action=str(args["action"]),
                x=float(args["x"]) if args.get("x") is not None else None,
                y=float(args["y"]) if args.get("y") is not None else None,
                to_x=float(args["to_x"]) if args.get("to_x") is not None else None,
                to_y=float(args["to_y"]) if args.get("to_y") is not None else None,
                button=str(args.get("button", "left")),
                text=str(args["text"]) if args.get("text") is not None else None,
                keys=str(args["keys"]) if args.get("keys") is not None else None,
                delta=int(args.get("delta", 0)),
                seconds=float(args.get("seconds", 0.5)),
                coord_space=str(args.get("coord_space", "image")),
                screenshot_after=bool(args.get("screenshot_after", False)),
                max_width=int(args.get("max_width", 1280)),
            )

        if name == "operator_queue":
            action = str(args.get("action", "peek")).strip().lower()
            if action == "peek":
                include_done = bool(args.get("include_done", False))
                items = self._queue.list_items(include_done=include_done, actor=actor)
                if not items:
                    return "[operator_queue | 0 items]"
                lines = [f"[operator_queue | {len(items)} item(s)]"]
                for item in items:
                    age = format_relative_age(item.created_epoch)
                    claim_note = f" | claimed_by={item.claimed_by}" if item.claimed_by else ""
                    note_txt = f" | note={item.note}" if item.note else ""
                    lines.append(
                        f"- #{item.id} [{item.kind.upper()}] status={item.status} | "
                        f"`{item.sender}` -> `{item.to}` ({age}){claim_note}{note_txt}: {item.message}"
                    )
                return "\n".join(lines)

            if action == "next":
                wait_seconds = float(args.get("wait_seconds", 0.0))
                item = self._queue.claim_next(actor, wait_seconds=wait_seconds)
                if item is None:
                    return "[operator_queue | no pending queued items]"
                age = format_relative_age(item.created_epoch)
                return (
                    f"[operator_queue | CLAIMED #{item.id} | from `{item.sender}` -> `{item.to}` | {age}]\n"
                    f"{item.message}\n\n"
                    f'(When finished, acknowledge with `operator_queue(action="ack", id={item.id}, note="...")`.)'
                )

            if action == "ack":
                raw_id = args.get("id")
                if raw_id is None or isinstance(raw_id, bool):
                    raise ValueError("'id' is required when action='ack'.")
                item_id = int(raw_id)
                note = str(args.get("note") or "")
                item = self._queue.ack(item_id, actor=actor, note=note)
                return (
                    f"Acknowledged #{item.id} ({item.kind}) as done"
                    + (f" ({item.note})" if item.note else "")
                    + "."
                )

            raise ValueError(
                f"Unsupported operator_queue action: {action!r}. Expected 'peek', 'next', or 'ack'."
            )

        raise ValueError(f"Unhandled tool: {name}")
