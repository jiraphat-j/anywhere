"""Adaptive cross-platform TUI renderer, slash command registry, and live `/` dropdown editor (Anywhere v0.3.0)."""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

from .themes import BUNDLED_ORDER, Theme, ThemeManager, detect_color_mode

_ANSI_RE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])")
_BIDI_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_UNICODE_PROBE = "╭─╮│╰╯Λ●○◆▶❯✓✗·×…↑↓"


@dataclass(frozen=True)
class Glyphs:
    tl: str
    tr: str
    br: str
    bl: str
    h: str
    v: str
    brand: str
    online: str
    offline: str
    plan: str
    worker: str
    review: str
    prompt: str
    ok: str
    err: str
    warn: str
    dot: str
    mul: str
    ellipsis: str
    nav: str
    spinner: tuple[str, ...]


UNICODE_GLYPHS = Glyphs(
    tl="╭",
    tr="╮",
    br="╯",
    bl="╰",
    h="─",
    v="│",
    brand="Λ",
    online="●",
    offline="○",
    plan="◆",
    worker="▶",
    review="◆",
    prompt="❯",
    ok="✓",
    err="✗",
    warn="!",
    dot="·",
    mul="×",
    ellipsis="…",
    nav="↑↓",
    spinner=("◐", "◓", "◑", "◒"),
)

ASCII_GLYPHS = Glyphs(
    tl="+",
    tr="+",
    br="+",
    bl="+",
    h="-",
    v="|",
    brand="A",
    online="*",
    offline="o",
    plan="#",
    worker=">",
    review="#",
    prompt=">",
    ok="+",
    err="x",
    warn="!",
    dot=".",
    mul="x",
    ellipsis="...",
    nav="Up/Down",
    spinner=("-", "/", "|", "\\"),
)


@dataclass(frozen=True)
class SlashCommandSpec:
    name: str
    args: str = ""
    description: str = ""
    example: str = ""
    requires_args: bool = False

    @property
    def usage(self) -> str:
        return f"{self.name} {self.args}".strip()


SERVER_SLASH_COMMANDS: tuple[SlashCommandSpec, ...] = (
    SlashCommandSpec("/planner", "<agent>", "Designate read-only Planner", "/planner p1", True),
    SlashCommandSpec("/worker", "<agent>", "Designate executing Worker", "/worker w1", True),
    SlashCommandSpec("/role", "<agent> <role>", "Assign an agent role", "/role w1 worker", True),
    SlashCommandSpec("/roles", "", "List active roles", "/roles", False),
    SlashCommandSpec("/plan", "", "Show active plan & review", "/plan", False),
    SlashCommandSpec("/approve", "", "Approve plan awaiting gate", "/approve", False),
    SlashCommandSpec("/planner-edit", "[on|off]", "Toggle Planner edits", "/planner-edit on", False),
    SlashCommandSpec("/steer", "[@agent] <msg>", "Inject urgent instruction", "/steer @w1 pause", True),
    SlashCommandSpec("/queue", "[@agent] <msg>", "Queue follow-up task", "/queue list", False),
    SlashCommandSpec("/pair", "[label]", "Open 5m OAuth pairing PIN", "/pair chatgpt", False),
    SlashCommandSpec("/lock", "", "Close open pairing window", "/lock", False),
    SlashCommandSpec("/mode", "ro|edit|full", "Switch permission mode", "/mode edit", True),
    SlashCommandSpec("/desktop", "[on|off]", "Toggle computer use", "/desktop on", False),
    SlashCommandSpec("/sudo", "[on|off]", "Toggle elevated sudo", "/sudo on", False),
    SlashCommandSpec("/theme", "[id|list|new]", "Preview or switch theme", "/theme frost", False),
    SlashCommandSpec("/workspace", "[path ...]", "Show or switch workspace folder(s)", "/workspace ~/projects/app", False),
    SlashCommandSpec("/cd", "<path>", "Switch workspace folder (alias)", "/cd ../other-repo", True),
    SlashCommandSpec("/clients", "", "List paired OAuth clients", "/clients", False),
    SlashCommandSpec("/revoke", "<id|all>", "Revoke access", "/revoke w1", True),
    SlashCommandSpec("/changes", "[n]", "Show recent file changes", "/changes 15", False),
    SlashCommandSpec("/board", "[n]", "Show board messages", "/board 10", False),
    SlashCommandSpec("/say", "[@agent] <msg>", "Post message to board", "/say hello", True),
    SlashCommandSpec("/status", "", "Print runtime summary", "/status", False),
    SlashCommandSpec("/help", "", "Show command reference", "/help", False),
    SlashCommandSpec("/quit", "", "Stop Anywhere cleanly", "/quit", False),
)

RUN_SLASH_COMMANDS: tuple[SlashCommandSpec, ...] = (
    SlashCommandSpec("/models", "", "Show Planner/Worker profiles", "/models", False),
    SlashCommandSpec("/setup", "", "Configure API providers", "/setup", False),
    SlashCommandSpec("/theme", "[id|list|new]", "Preview or switch theme", "/theme ember", False),
    SlashCommandSpec("/plan", "", "Show active plan & diff", "/plan", False),
    SlashCommandSpec("/approve", "", "Approve pending plan", "/approve", False),
    SlashCommandSpec("/planner-edit", "[on|off]", "Toggle Planner edits", "/planner-edit on", False),
    SlashCommandSpec("/mode", "ro|edit|full", "Switch permission mode", "/mode full", True),
    SlashCommandSpec("/roles", "", "List active roles", "/roles", False),
    SlashCommandSpec("/diff", "", "Show compact git diff", "/diff", False),
    SlashCommandSpec("/clear", "", "Reset chat history", "/clear", False),
    SlashCommandSpec("/status", "", "Print runtime summary", "/status", False),
    SlashCommandSpec("/help", "", "Show command reference", "/help", False),
    SlashCommandSpec("/quit", "", "Exit interactive chat", "/quit", False),
)


def sanitize_text(text: str) -> str:
    """Strip ANSI/OSC escapes, CR, bidi overrides, and expand tabs cleanly."""
    if not text:
        return ""
    cleaned = _ANSI_RE.sub("", text)
    cleaned = _BIDI_RE.sub("", cleaned)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "").replace("\t", "  ")
    return "".join(ch if (ch == "\n" or ord(ch) >= 32) else "" for ch in cleaned)


def sanitize_url(raw_url: str) -> str:
    """Strip credentials, query string, and fragment from displayed URLs."""
    if not raw_url:
        return ""
    try:
        sp = urlsplit(raw_url.strip())
    except ValueError:
        return raw_url.strip()
    if not sp.scheme or not sp.hostname:
        return raw_url.strip()
    host = sp.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{sp.port}" if sp.port else host
    return urlunsplit((sp.scheme, netloc, sp.path, "", ""))


def char_width(ch: str) -> int:
    cat = unicodedata.category(ch)
    if cat in {"Mn", "Me", "Cf"}:
        return 0
    if ord(ch) < 32 or ord(ch) == 127:
        return 0
    eaw = unicodedata.east_asian_width(ch)
    return 2 if eaw in {"W", "F"} else 1


def _split_clusters(text: str) -> list[str]:
    """Group base codepoints with following combining marks so Thai/accented glyphs stay intact."""
    clusters: list[str] = []
    for ch in text:
        cat = unicodedata.category(ch)
        if clusters and cat in {"Mn", "Me", "Cf"}:
            clusters[-1] += ch
        else:
            clusters.append(ch)
    return clusters


def display_width(text: str) -> int:
    plain = _ANSI_RE.sub("", text)
    return sum(char_width(ch) for ch in plain)


def pad_cells(text: str, width: int) -> str:
    target = max(0, int(width))
    cur = display_width(text)
    if cur >= target:
        return text
    return text + (" " * (target - cur))


def elide_end(text: str, max_width: int, ellipsis: str = "…") -> str:
    clean = sanitize_text(text).replace("\n", " ")
    cap = max(0, int(max_width))
    if cap == 0:
        return ""
    if display_width(clean) <= cap:
        return clean
    ell_w = display_width(ellipsis)
    if cap <= ell_w:
        return ellipsis[:cap]
    budget = cap - ell_w
    out: list[str] = []
    used = 0
    for cl in _split_clusters(clean):
        w = sum(char_width(c) for c in cl)
        if used + w > budget:
            break
        out.append(cl)
        used += w
    return "".join(out) + ellipsis


def elide_middle(text: str, max_width: int, ellipsis: str = "…") -> str:
    clean = sanitize_text(text).replace("\n", " ")
    cap = max(0, int(max_width))
    if cap == 0:
        return ""
    if display_width(clean) <= cap:
        return clean
    ell_w = display_width(ellipsis)
    if cap <= ell_w + 2:
        return elide_end(clean, cap, ellipsis)
    budget = cap - ell_w
    # Preserve basename when path-like
    sep = "/" if "/" in clean else ("\\" if "\\" in clean else "")
    clusters = _split_clusters(clean)
    if sep:
        tail_idx = max(clean.rfind("/"), clean.rfind("\\"))
        tail_str = clean[tail_idx:]
        tail_w = display_width(tail_str)
        if tail_w < budget - 3:
            head_budget = budget - tail_w
            head_parts: list[str] = []
            hw = 0
            for cl in clusters:
                cw = sum(char_width(c) for c in cl)
                if hw + cw > head_budget:
                    break
                head_parts.append(cl)
                hw += cw
            return "".join(head_parts) + ellipsis + tail_str

    left_b = budget // 2
    right_b = budget - left_b
    left_parts: list[str] = []
    lw = 0
    for cl in clusters:
        cw = sum(char_width(c) for c in cl)
        if lw + cw > left_b:
            break
        left_parts.append(cl)
        lw += cw
    right_parts: list[str] = []
    rw = 0
    for cl in reversed(clusters):
        cw = sum(char_width(c) for c in cl)
        if rw + cw > right_b:
            break
        right_parts.append(cl)
        rw += cw
    right_parts.reverse()
    return "".join(left_parts) + ellipsis + "".join(right_parts)


def detect_ascii_mode(
    *,
    force_ascii: bool = False,
    env: Mapping[str, str] | None = None,
    stream: Any = None,
) -> bool:
    """Select ASCII glyphs automatically when locale/encoding on a VM cannot render box-drawing chars."""
    source = os.environ if env is None else env
    if force_ascii or (source.get("ANYWHERE_ASCII", "").strip().lower() in {"1", "true", "yes", "on"}):
        return True
    target_stream = sys.stdout if stream is None else stream
    enc = getattr(target_stream, "encoding", None) or ""
    if not enc:
        return True
    try:
        _UNICODE_PROBE.encode(enc)
    except (UnicodeEncodeError, LookupError):
        return True
    return False


def match_slash_commands(
    buf: str,
    commands: Sequence[SlashCommandSpec],
    *,
    theme_ids: Sequence[str] | None = None,
    limit: int = 6,
) -> tuple[list[SlashCommandSpec], SlashCommandSpec | None, bool]:
    """Return `(dropdown_matches, usage_hint_spec, is_argument_mode)` for current input buffer."""
    if not buf.startswith("/"):
        return [], None, False

    if " " in buf:
        head, _, rest = buf.partition(" ")
        head_low = head.lower()
        exact = next((c for c in commands if c.name.lower() == head_low), None)
        if exact is None:
            return [], None, True
        if exact.name == "/theme" and theme_ids:
            q = rest.strip().lower()
            sub_opts = [*theme_ids, "list", "reset", "reload", "new"]
            matched_subs = [s for s in sub_opts if s.lower().startswith(q)]
            # Keep bundled IDs first, then custom alphabetically
            if matched_subs and q != "" or (exact.name == "/theme" and rest == ""):
                sub_specs = [
                    SlashCommandSpec(f"/theme {s}", "", "Bundled preset" if s in BUNDLED_ORDER else ("Theme action" if s in {"list", "reset", "reload", "new"} else "Custom theme"), f"/theme {s}", False)
                    for s in matched_subs
                ]
                if sub_specs:
                    return sub_specs[:limit], exact, True
        return [], exact, True

    q = buf.lower()
    exact_matches = [c for c in commands if c.name.lower() == q]
    prefix_matches = [c for c in commands if c.name.lower().startswith(q) and c.name.lower() != q]
    all_matches = exact_matches + prefix_matches
    return all_matches[: max(1, int(limit))], None, False


class Renderer:
    """Centralized adaptive renderer using semantic tokens from ThemeManager."""

    def __init__(
        self,
        theme_manager: ThemeManager,
        *,
        ascii_mode: bool = False,
        width_override: int | None = None,
    ) -> None:
        self.themes = theme_manager
        self.ascii_mode = bool(ascii_mode)
        self.g = ASCII_GLYPHS if self.ascii_mode else UNICODE_GLYPHS
        self._width_override = width_override

    def width(self) -> int:
        if self._width_override is not None:
            return max(16, min(120, int(self._width_override)))
        cols = shutil.get_terminal_size((80, 24)).columns
        return max(16, min(120, cols - 1))

    def _fit_text(self, text: str, max_w: int) -> str:
        s = elide_end(text, max_w, self.g.ellipsis)
        if self.ascii_mode:
            s = s.encode("ascii", errors="replace").decode("ascii")
        return s

    def _box_line(self, content_styled: str, plain_len: int, w: int) -> str:
        inner = max(0, w - 4)
        pad = " " * max(0, inner - plain_len)
        edge = self.themes.fg("border_muted", self.g.v)
        return f"{edge} {content_styled}{pad} {edge}"

    def _hrule(self, w: int, title: str = "") -> str:
        if not title:
            return self.themes.fg("border_muted", self.g.h * max(1, w))
        t_clean = self._fit_text(title, max(1, w - 4))
        rem = max(0, w - display_width(t_clean) - 3)
        return self.themes.fg("border_muted", f"{self.g.h} ") + self.themes.fg("text_primary", t_clean, bold=True) + self.themes.fg("border_muted", f" {self.g.h * rem}")

    def render_startup_card(
        self,
        *,
        version: str,
        workspace: str,
        mode: str,
        mcp_url: str = "",
        mcp_online: bool = True,
        tunnel: str = "off",
        planner_label: str = "unassigned",
        worker_label: str = "none",
        extra_notice: str = "",
    ) -> list[str]:
        w = self.width()
        g = self.g
        safe_url = sanitize_url(mcp_url) if mcp_url else "(local stdio)"
        status_tok = "status_ok" if mcp_online else "text_muted"
        status_glyph = g.online if mcp_online else g.offline
        status_txt = f"{status_glyph} MCP {'online' if mcp_online else 'offline'}"

        if w < 40:
            lines = [
                self.themes.fg("accent_brand", f"{g.brand} Anywhere v{version}", bold=True) + " " + self.themes.fg(status_tok, status_glyph),
                self._fit_text(f"{elide_middle(workspace, w - 10, g.ellipsis)} · {mode}", w),
            ]
            if extra_notice:
                lines.append(self.themes.fg("status_warn", self._fit_text(extra_notice, w)))
            return lines

        if w < 60:
            pairs = [
                ("Workspace", elide_middle(workspace, w - 13, g.ellipsis)),
                ("Mode", mode),
                ("Planner", planner_label),
                ("Worker", worker_label),
                ("MCP", elide_middle(safe_url, w - 13, g.ellipsis)),
                ("Tunnel", tunnel),
            ]
            lines = [
                self.themes.fg("accent_brand", f"{g.brand} Anywhere v{version}", bold=True) + "  " + self.themes.fg(status_tok, status_txt),
            ]
            for k, v in pairs:
                row = f"{k:<10} {v}"
                lines.append(self._fit_text(row, w))
            if extra_notice:
                lines.append(self.themes.fg("status_warn", self._fit_text(extra_notice, w)))
            return lines

        top = self.themes.surface_line(self.themes.fg("border_muted", g.tl + (g.h * max(0, w - 2)) + g.tr))
        bot = self.themes.surface_line(self.themes.fg("border_muted", g.bl + (g.h * max(0, w - 2)) + g.br))
        inner = w - 4
        lines = [top]

        if w < 80:
            left_hdr = self.themes.fg("accent_brand", f"{g.brand} Anywhere", bold=True) + " " + self.themes.fg("text_primary", f"v{version}")
            hdr_plain = f"{g.brand} Anywhere v{version}"
            lines.append(self.themes.surface_line(self._box_line(left_hdr, display_width(hdr_plain), w)))
            lines.append(self.themes.surface_line(self._box_line(self.themes.fg(status_tok, status_txt), display_width(status_txt), w)))
            for k, v, tok in (
                ("Workspace", elide_middle(workspace, inner - 11, g.ellipsis), "text_primary"),
                ("Mode", mode, "status_warn" if mode == "full" else "text_primary"),
                ("Planner", planner_label, "text_primary"),
                ("Worker", worker_label, "text_primary"),
                ("MCP", elide_middle(safe_url, inner - 11, g.ellipsis), "text_primary"),
                ("Tunnel", tunnel, "text_primary"),
            ):
                k_fit = pad_cells(k, 11)
                v_fit = self._fit_text(v, max(1, inner - 11))
                styled = self.themes.fg("text_muted", k_fit) + self.themes.fg(tok, v_fit)
                lines.append(self.themes.surface_line(self._box_line(styled, display_width(k_fit) + display_width(v_fit), w)))
        else:
            right_col = int(w * 0.64) - 2  # relative to inner content area
            left_w = max(20, right_col - 2)
            right_w = max(14, inner - right_col)

            def _two_col(lk: str, lv: str, ltok: str, rk: str, rv: str, rtok: str, *, hdr: bool = False) -> str:
                if hdr:
                    l_plain = f"{g.brand} Anywhere  v{version}"
                    l_st = self.themes.fg("accent_brand", f"{g.brand} Anywhere", bold=True) + "  " + self.themes.fg("text_primary", f"v{version}")
                    l_pad = max(0, right_col - display_width(l_plain))
                    r_plain = status_txt
                    r_st = self.themes.fg(status_tok, status_txt)
                    return self.themes.surface_line(
                        self._box_line(l_st + (" " * l_pad) + r_st, display_width(l_plain) + l_pad + display_width(r_plain), w)
                    )

                l_val = elide_middle(lv, max(1, left_w - 11), g.ellipsis) if lk in {"Workspace", "MCP"} else self._fit_text(lv, max(1, left_w - 11))
                l_k_pad = pad_cells(lk, 11)
                l_plain_len = display_width(l_k_pad) + display_width(l_val)
                l_st = self.themes.fg(ltok, l_k_pad) + self.themes.fg("text_primary", l_val)
                mid_pad = " " * max(2, right_col - l_plain_len)

                r_k_pad = pad_cells(rk, 8)
                r_val = self._fit_text(rv, max(1, right_w - 8))
                r_st = self.themes.fg("text_muted", r_k_pad) + self.themes.fg(rtok, r_val)
                total_plain = l_plain_len + len(mid_pad) + display_width(r_k_pad) + display_width(r_val)
                return self.themes.surface_line(self._box_line(l_st + mid_pad + r_st, total_plain, w))

            lines.append(_two_col("", "", "", "", "", "", hdr=True))
            lines.append(_two_col("Workspace", workspace, "accent_brand", "Mode", mode, "text_primary"))
            lines.append(_two_col("Planner", planner_label, "role_planner", "Worker", worker_label, "role_worker"))
            lines.append(_two_col("MCP", safe_url, "accent_brand", "Tunnel", tunnel, "text_primary"))

        if extra_notice:
            note_fit = self._fit_text(extra_notice, inner)
            lines.append(self.themes.surface_line(self._box_line(self.themes.fg("status_warn", note_fit), display_width(note_fit), w)))
        lines.append(bot)
        return lines

    def render_phase_header(self, role: str, detail: str = "") -> str:
        r = role.lower()
        g = self.g
        if r == "planner":
            tok, icon, label = "role_planner", g.plan, "PLANNER"
        elif r == "worker":
            tok, icon, label = "role_worker", g.worker, "WORKER"
        elif r == "review":
            tok, icon, label = "role_reviewer", g.review, "REVIEW"
        else:
            tok, icon, label = "accent_brand", g.online, role.upper()
        det = f"  {self._fit_text(detail, max(10, self.width() - len(label) - 5))}" if detail else ""
        return self.themes.fg(tok, f"{icon} {label}", bold=True) + self.themes.fg("text_muted", det)

    def render_plan_card(self, plan_id: str | int, goal: str, steps: Sequence[Mapping[str, Any]]) -> list[str]:
        w = self.width()
        g = self.g
        indent = "  " if w >= 60 else ""
        card_w = max(20, w - len(indent))

        if w < 60:
            lines = [self.themes.fg("role_planner", self._fit_text(f"P-{plan_id}  {goal}", card_w), bold=True)]
            for st in steps:
                sid = str(st.get("id", "?")).zfill(2) if str(st.get("id", "")).isdigit() else str(st.get("id", "?"))
                status = f"[{st.get('status', 'pending')}]"
                lines.append(self._fit_text(f"  {sid} {status} {st.get('title', '')}", card_w))
            return lines

        inner = card_w - 4
        hdr_title = self._fit_text(f" P-{plan_id}  {goal} ", max(6, card_w - 6))
        dash_rem = max(0, card_w - 3 - display_width(hdr_title))
        top = indent + self.themes.surface_line(
            self.themes.fg("border_muted", g.tl + g.h)
            + self.themes.fg("text_primary", hdr_title, bold=True)
            + self.themes.fg("border_muted", (g.h * dash_rem) + g.tr)
        )
        bot = indent + self.themes.surface_line(
            self.themes.fg("border_muted", g.bl + (g.h * max(0, card_w - 2)) + g.br)
        )
        lines = [top]
        for st in steps:
            raw_id = str(st.get("id", "?"))
            sid = raw_id.zfill(2) if raw_id.isdigit() else raw_id
            raw_status = str(st.get("status", "pending"))
            status_badge = pad_cells(f"[{raw_status}]", 13)
            st_tok = {
                "done": "status_ok",
                "in_progress": "role_worker",
                "blocked": "status_err",
                "pending": "text_muted",
                "skipped": "text_muted",
            }.get(raw_status, "text_muted")
            meta_parts: list[str] = []
            if st.get("claimed_by"):
                meta_parts.append(str(st["claimed_by"]))
            if st.get("attempts"):
                meta_parts.append(f"retry {st['attempts']}/{st.get('max_retries', 2)}")
            meta = f"  {f' {g.dot} '.join(meta_parts)}" if meta_parts else ""
            title_budget = max(8, inner - 4 - 15 - display_width(meta))
            title_fit = self._fit_text(str(st.get("title", "")), title_budget)
            plain_len = display_width(f"{sid}  ") + display_width(status_badge) + 2 + display_width(title_fit) + display_width(meta)
            styled = (
                self.themes.fg("text_muted", f"{sid}  ")
                + self.themes.fg(st_tok, status_badge)
                + "  "
                + self.themes.fg("text_primary", title_fit)
                + self.themes.fg("text_muted", meta)
            )
            pad = " " * max(0, inner - plain_len)
            edge = self.themes.fg("border_muted", g.v)
            lines.append(indent + self.themes.surface_line(f"{edge} {styled}{pad} {edge}"))
        lines.append(bot)
        return lines

    def render_tool_row(
        self,
        tool_name: str,
        target: str = "",
        *,
        ok: bool = True,
        detail: str = "",
        error_lines: Sequence[str] | None = None,
        expanded: bool = False,
    ) -> list[str]:
        g = self.g
        w = self.width()
        icon = self.themes.fg("status_ok", g.ok) if ok else self.themes.fg("status_err", g.err)
        name_part = self.themes.fg("text_primary", tool_name)
        tgt_clean = elide_middle(target, max(10, w // 2), g.ellipsis) if target else ""
        det_clean = f"  {self._fit_text(detail, 28)}" if detail else ""
        line = f"  {icon} {name_part}"
        if tgt_clean:
            line += " " + self.themes.fg("text_muted", tgt_clean)
        if det_clean:
            line += self.themes.fg("status_ok" if ok else "status_err", det_clean)
        rows = [line]
        if error_lines:
            clean_errs = [self._fit_text(sanitize_text(e), max(12, w - 6)) for e in error_lines if e.strip()]
            show_cap = 12 if expanded else 2
            shown = clean_errs[:show_cap] if expanded else clean_errs[-show_cap:]
            for ln in shown:
                rows.append("    " + self.themes.fg("text_muted", ln))
            omitted = len(clean_errs) - len(shown)
            if omitted > 0:
                rows.append("    " + self.themes.fg("text_muted", f"{g.ellipsis} {omitted} lines hidden {g.dot} Ctrl+O expand"))
        return rows

    def render_urgent_banner(self, message: str) -> str:
        g = self.g
        return self.themes.fg("steer_urgent", self._fit_text(f"{g.warn} URGENT  {sanitize_text(message)}", self.width()), bold=True)

    def render_dropdown(
        self,
        matches: Sequence[SlashCommandSpec],
        selected_idx: int,
        *,
        scroll_offset: int = 0,
        max_visible: int = 6,
    ) -> list[str]:
        w = self.width()
        g = self.g
        if not matches:
            return [self.themes.fg("text_muted", "  No matching command")]

        total = len(matches)
        vis = max(1, min(max_visible, total))
        if w < 40:
            sel = max(0, min(total - 1, selected_idx))
            item = matches[sel]
            txt = self._fit_text(f"{g.prompt} {item.name} ({sel + 1}/{total})", w)
            return [self.themes.selected_row(pad_cells(txt, w), bold=True)]

        start = max(0, min(scroll_offset, max(0, total - vis)))
        window = matches[start : start + vis]
        cmd_col = max(10, max(display_width(m.name) for m in window) + 2)
        show_desc = w >= 80
        arg_col = 18 if show_desc else max(0, w - cmd_col - 4)

        rows: list[str] = []
        for offset_i, item in enumerate(window):
            idx = start + offset_i
            is_sel = idx == selected_idx
            ptr = g.prompt if is_sel else " "
            cmd_txt = pad_cells(item.name, cmd_col)
            args_txt = elide_end(item.args, arg_col, g.ellipsis)
            args_pad = pad_cells(args_txt, arg_col) if show_desc else args_txt

            if show_desc:
                desc_budget = max(0, w - 2 - cmd_col - arg_col - 2)
                desc_txt = elide_end(item.description, desc_budget, g.ellipsis)
                raw_line = f"{ptr} {cmd_txt}{args_pad}  {desc_txt}"
                if is_sel:
                    rows.append(self.themes.selected_row(pad_cells(raw_line, w), bold=True))
                else:
                    rows.append(
                        f"{ptr} "
                        + self.themes.fg("text_primary", cmd_txt)
                        + self.themes.fg("text_muted", args_pad)
                        + "  "
                        + self.themes.fg("text_muted", desc_txt)
                    )
            else:
                raw_line = f"{ptr} {cmd_txt}{args_pad}"
                if is_sel:
                    rows.append(self.themes.selected_row(pad_cells(raw_line, w), bold=True))
                else:
                    rows.append(f"{ptr} " + self.themes.fg("text_primary", cmd_txt) + self.themes.fg("text_muted", args_pad))

        pos_note = f"  ({selected_idx + 1}/{total})" if total > vis else ""
        if w >= 60:
            footer = f"  {g.nav} navigate {g.dot} Tab complete {g.dot} Enter submit {g.dot} Esc close{pos_note}"
        else:
            footer = f"  {g.nav} {g.dot} Tab {g.dot} Esc{pos_note}"
        rows.append(self.themes.fg("text_muted", self._fit_text(footer, w)))
        return rows

    def render_usage_hint(self, spec: SlashCommandSpec) -> str:
        w = self.width()
        hint = f"  Usage  {spec.usage}"
        if spec.example and w >= 60:
            hint += f"    Example  {spec.example}"
        return self.themes.fg("text_muted", self._fit_text(hint, w))

    def render_theme_picker(
        self,
        themes: Sequence[Theme],
        selected_idx: int,
        *,
        active_id: str,
        saved_id: str,
    ) -> list[str]:
        w = self.width()
        g = self.g
        total = len(themes)
        if total == 0:
            return ["No themes available."]
        sel = max(0, min(total - 1, selected_idx))
        preview_w = max(12, w - 32) if w >= 80 else (max(12, w - 2) if w >= 40 else w)

        def _pv_row(segs: Sequence[tuple[str, str, bool]]) -> str:
            out: list[str] = []
            used = 0
            for tok, raw_s, is_bold in segs:
                rem = preview_w - used
                if rem <= 0:
                    break
                fit = self._fit_text(raw_s, rem)
                if not fit:
                    continue
                out.append(self.themes.fg(tok, fit, bold=is_bold))
                used += display_width(fit)
            pad = " " * max(0, preview_w - used)
            return self.themes.surface_line("".join(out) + pad)

        preview_lines = [
            _pv_row((("accent_brand", f" {g.brand} Anywhere", True), ("text_muted", f" {g.dot} {self.themes.active.label}", False))),
            _pv_row((("role_planner", f" {g.plan} PLANNER", True), ("text_muted", "   Investigate scope", False))),
            _pv_row((("role_worker", f" {g.worker} WORKER", True), ("text_muted", "    Run checks", False))),
            _pv_row((("status_ok", f" {g.ok} 8 passed", False), ("status_warn", f"  {g.warn} retry 1/2", False))),
        ]

        if w < 40:
            th = themes[sel]
            tag = " *" if th.id == saved_id else ""
            return [
                self.themes.selected_row(pad_cells(f"{g.prompt} {th.label}{tag} ({sel + 1}/{total})", w), bold=True),
                *preview_lines,
                self.themes.fg("text_muted", self._fit_text(f"{g.nav} {g.dot} Enter {g.dot} Esc", w)),
            ]

        rows: list[str] = []
        if w >= 80:
            rows.append(self.themes.fg("text_muted", f"  {pad_cells('Theme', 30)}Preview"))
            max_rows = max(len(themes), len(preview_lines))
            for i in range(max_rows):
                left = ""
                if i < len(themes):
                    th = themes[i]
                    marks = []
                    if th.id == active_id:
                        marks.append("active")
                    if th.id == saved_id:
                        marks.append("saved")
                    if th.id == "prism":
                        marks.append("default")
                    mark_str = f"  {' · '.join(marks)}" if marks else ""
                    ptr = g.prompt if i == sel else " "
                    raw_l = pad_cells(f"{ptr} {th.label}{mark_str}", 30)
                    left = self.themes.selected_row(raw_l, bold=True) if i == sel else (f"{ptr} " + self.themes.fg("text_primary", th.label) + self.themes.fg("text_muted", mark_str) + (" " * max(0, 30 - display_width(raw_l))))
                else:
                    left = " " * 30
                right = preview_lines[i] if i < len(preview_lines) else ""
                rows.append(f"{left}  {right}")
        else:
            rows.append(self.themes.fg("text_muted", "  Theme"))
            for i, th in enumerate(themes):
                ptr = g.prompt if i == sel else " "
                mark = " (saved)" if th.id == saved_id else ""
                raw_l = f"{ptr} {th.label}{mark}"
                rows.append(self.themes.selected_row(pad_cells(raw_l, w), bold=True) if i == sel else self.themes.fg("text_primary", raw_l))
            rows.append(self.themes.fg("text_muted", "  Preview"))
            rows.extend(f"  {p}" for p in preview_lines)

        rows.append(self.themes.fg("text_muted", self._fit_text(f"  {g.nav} preview {g.dot} Enter apply {g.dot} Esc cancel", w)))
        return rows


def _enable_windows_vt() -> tuple[bool, int | None]:
    if os.name != "nt":
        return True, None
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-11)
        orig_mode = ctypes.c_uint32()
        if handle and kernel32.GetConsoleMode(handle, ctypes.byref(orig_mode)):
            new_mode = orig_mode.value | 0x0004
            if kernel32.SetConsoleMode(handle, new_mode):
                return True, int(orig_mode.value)
        return False, None
    except Exception:
        return False, None


def _restore_windows_vt(orig_mode: int | None) -> None:
    if os.name != "nt" or orig_mode is None:
        return
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-11)
        if handle:
            kernel32.SetConsoleMode(handle, orig_mode)
    except Exception:
        pass


class _KeyReader:
    """Cross-platform raw key reader (Windows msvcrt + POSIX termios/cbreak)."""

    def __init__(self) -> None:
        self._orig_termios: Any = None
        self._orig_vt_mode: int | None = None
        self._fd: int | None = None

    def __enter__(self) -> _KeyReader:
        if os.name == "nt":
            _, self._orig_vt_mode = _enable_windows_vt()
            return self
        import termios
        import tty

        self._fd = sys.stdin.fileno()
        self._orig_termios = termios.tcgetattr(self._fd)
        tty.setcbreak(self._fd)
        return self

    def __exit__(self, *_: object) -> None:
        if os.name == "nt":
            _restore_windows_vt(self._orig_vt_mode)
            return
        if self._fd is not None and self._orig_termios is not None:
            import termios

            try:
                termios.tcsetattr(self._fd, termios.TCSADRAIN, self._orig_termios)
            except Exception:
                pass

    def read_key(self) -> str:
        if os.name == "nt":
            import msvcrt

            ch = msvcrt.getwch()
            if ch in {"\x00", "\xe0"}:
                ext = msvcrt.getwch()
                return {"H": "UP", "P": "DOWN", "K": "LEFT", "M": "RIGHT"}.get(ext, "")
            if ch == "\r":
                return "ENTER"
            if ch == "\x08":
                return "BACKSPACE"
            if ch == "\t":
                return "TAB"
            if ch == "\x1b":
                return "ESC"
            if ch == "\x03":
                return "CTRL_C"
            if ch == "\x04":
                return "CTRL_D"
            if ch == "\x0f":
                return "CTRL_O"
            return ch

        import select

        assert self._fd is not None
        raw = os.read(self._fd, 1)
        if not raw:
            return "CTRL_D"
        b = raw
        if b == b"\x1b":
            rlist, _, _ = select.select([self._fd], [], [], 0.04)
            if not rlist:
                return "ESC"
            seq = os.read(self._fd, 1)
            if seq == b"[":
                rlist2, _, _ = select.select([self._fd], [], [], 0.04)
                if rlist2:
                    code = os.read(self._fd, 1)
                    return {b"A": "UP", b"B": "DOWN", b"C": "RIGHT", b"D": "LEFT"}.get(code, "")
            return "ESC"
        if b in {b"\r", b"\n"}:
            return "ENTER"
        if b in {b"\x7f", b"\x08"}:
            return "BACKSPACE"
        if b == b"\t":
            return "TAB"
        if b == b"\x03":
            return "CTRL_C"
        if b == b"\x04":
            return "CTRL_D"
        if b == b"\x0f":
            return "CTRL_O"
        # Accumulate multi-byte UTF-8 sequence cleanly
        first = b[0]
        need = 0
        if (first & 0xE0) == 0xC0:
            need = 1
        elif (first & 0xF0) == 0xE0:
            need = 2
        elif (first & 0xF8) == 0xF0:
            need = 3
        if need:
            b += os.read(self._fd, need)
        return b.decode("utf-8", errors="replace")


class TuiConsole:
    """Thread-safe adaptive console with live `/` dropdown, background log interleaving, and theme picker."""

    def __init__(
        self,
        *,
        theme_manager: ThemeManager,
        commands: Sequence[SlashCommandSpec],
        force_ascii: bool = False,
        on_toggle_detail: Callable[[], str | None] | None = None,
    ) -> None:
        self.themes = theme_manager
        self.commands = tuple(commands)
        self.is_tty = bool(sys.stdin.isatty() and sys.stdout.isatty())
        term = (os.environ.get("TERM") or "").strip().lower()
        self.rich_tty = self.is_tty and term != "dumb"
        ok_vt: bool | None = None
        if os.name == "nt" and self.rich_tty:
            ok_vt, _ = _enable_windows_vt()
            if not ok_vt:
                has_vt_env = bool(
                    os.environ.get("WT_SESSION")
                    or (os.environ.get("COLORTERM") or "").strip()
                    or "xterm" in (os.environ.get("TERM") or "").lower()
                )
                if not has_vt_env:
                    self.rich_tty = False
        self.themes.set_color_mode(detect_color_mode(is_tty=self.rich_tty, vt_enabled=ok_vt))
        self.ascii_mode = detect_ascii_mode(force_ascii=force_ascii, stream=sys.stdout)
        self.renderer = Renderer(self.themes, ascii_mode=self.ascii_mode)
        self._on_toggle_detail = on_toggle_detail
        self._lock = threading.Lock()
        self._history: list[str] = []
        self._active_lines: list[str] = []
        self._active_active = False
        self._active_cursor_col = 0
        self._prompt_label = f"{self.renderer.g.prompt} "

    def _clear_owned_locked(self) -> None:
        n = len(self._active_lines)
        if not self._active_active or n == 0 or not self.rich_tty:
            return
        # Move from input row (row 0 of owned block) to end and clear owned lines
        out = "\r\x1b[J"
        sys.stdout.write(out)
        sys.stdout.flush()

    def _paint_owned_locked(self, lines: list[str], cursor_col: int) -> None:
        self._active_lines = lines
        self._active_cursor_col = cursor_col
        if not lines:
            return
        sys.stdout.write("\r" + "\r\n".join(lines))
        extra_below = len(lines) - 1
        if extra_below > 0:
            sys.stdout.write(f"\x1b[{extra_below}A")
        sys.stdout.write(f"\r\x1b[{cursor_col + 1}G" if cursor_col >= 0 else "\r")
        sys.stdout.flush()

    def write_line(self, line: str) -> None:
        with self._lock:
            if self._active_active and self.rich_tty:
                self._clear_owned_locked()
                sys.stdout.write(line + "\n")
                self._paint_owned_locked(self._active_lines, self._active_cursor_col)
            else:
                print(line, flush=True)

    def write_lines(self, lines: Sequence[str]) -> None:
        if not lines:
            return
        with self._lock:
            if self._active_active and self.rich_tty:
                self._clear_owned_locked()
                sys.stdout.write("\n".join(lines) + "\n")
                self._paint_owned_locked(self._active_lines, self._active_cursor_col)
            else:
                print("\n".join(lines), flush=True)

    def _build_editor_lines(
        self,
        buf: str,
        sel_idx: int,
        dropdown_suppressed: bool,
        inline_err: str,
    ) -> tuple[list[str], int, list[SlashCommandSpec], SlashCommandSpec | None]:
        w = self.renderer.width()
        p_raw = f"{self.renderer.g.prompt} "
        prompt_styled = self.themes.fg("accent_brand", p_raw, bold=True)
        vis_buf = buf
        # Clip long input horizontally from the left to keep caret visible
        budget = max(8, w - display_width(p_raw) - 1)
        if display_width(vis_buf) > budget:
            while vis_buf and display_width(vis_buf) > budget - 1:
                vis_buf = vis_buf[1:]
            vis_buf = self.renderer.g.ellipsis + vis_buf
        lines = [prompt_styled + self.themes.fg("text_primary", vis_buf)]
        cursor_col = display_width(p_raw) + display_width(vis_buf)

        matches: list[SlashCommandSpec] = []
        usage_hint: SlashCommandSpec | None = None
        if not dropdown_suppressed and buf.startswith("/"):
            theme_ids = [t.id for t in self.themes.available_themes()]
            matches, usage_hint, is_arg = match_slash_commands(buf, self.commands, theme_ids=theme_ids, limit=6)
            if matches:
                safe_sel = max(0, min(len(matches) - 1, sel_idx))
                lines.extend(self.renderer.render_dropdown(matches, safe_sel))
            elif usage_hint is not None:
                lines.append(self.renderer.render_usage_hint(usage_hint))
            elif not is_arg:
                lines.extend(self.renderer.render_dropdown([], 0))

        if inline_err:
            lines.append(self.themes.fg("status_err", f"  {self.renderer.g.err} {sanitize_text(inline_err)}"))

        return lines, cursor_col, matches, usage_hint

    def read_line(self) -> str | None:
        """Read a single command/prompt with live `/` dropdown on capable TTYs; None on EOF."""
        if not self.rich_tty or self.renderer.width() < 20:
            try:
                return input()
            except (EOFError, KeyboardInterrupt):
                return None

        buf = ""
        sel_idx = 0
        hist_idx: int | None = None
        draft_backup = ""
        suppressed = False
        inline_err = ""

        with _KeyReader() as kr:
            with self._lock:
                self._active_active = True
                lines, cur_col, matches, _ = self._build_editor_lines(buf, sel_idx, suppressed, inline_err)
                self._paint_owned_locked(lines, cur_col)
            try:
                while True:
                    key = kr.read_key()
                    inline_err = ""
                    if not key:
                        continue

                    if key == "CTRL_D":
                        if not buf:
                            return None
                        continue

                    if key == "CTRL_C":
                        if buf:
                            buf = ""
                            sel_idx = 0
                            suppressed = False
                        else:
                            return None
                    elif key == "CTRL_O":
                        if self._on_toggle_detail is not None:
                            detail = self._on_toggle_detail()
                            if detail:
                                self.write_line(detail)
                        continue
                    elif key == "ESC":
                        if buf.startswith("/") and not suppressed:
                            suppressed = True
                        else:
                            suppressed = True
                    elif key == "UP":
                        if matches and not suppressed:
                            sel_idx = (sel_idx - 1) % len(matches)
                        elif self._history:
                            if hist_idx is None:
                                draft_backup = buf
                                hist_idx = len(self._history) - 1
                            elif hist_idx > 0:
                                hist_idx -= 1
                            buf = self._history[hist_idx]
                            sel_idx = 0
                            suppressed = True
                    elif key == "DOWN":
                        if matches and not suppressed:
                            sel_idx = (sel_idx + 1) % len(matches)
                        elif hist_idx is not None:
                            if hist_idx < len(self._history) - 1:
                                hist_idx += 1
                                buf = self._history[hist_idx]
                            else:
                                hist_idx = None
                                buf = draft_backup
                            sel_idx = 0
                    elif key == "TAB":
                        if matches and not suppressed:
                            chosen = matches[max(0, min(len(matches) - 1, sel_idx))]
                            buf = chosen.name + (" " if chosen.requires_args or chosen.args else "")
                            sel_idx = 0
                            suppressed = False
                    elif key == "BACKSPACE":
                        if buf:
                            clusters = _split_clusters(buf)
                            buf = "".join(clusters[:-1])
                            sel_idx = 0
                            suppressed = False
                    elif key == "ENTER":
                        if matches and not suppressed and buf.startswith("/") and " " not in buf:
                            chosen = matches[max(0, min(len(matches) - 1, sel_idx))]
                            if chosen.name.lower() != buf.lower():
                                if chosen.requires_args:
                                    buf = chosen.name + " "
                                    sel_idx = 0
                                    suppressed = False
                                    with self._lock:
                                        self._clear_owned_locked()
                                        lines, cur_col, matches, _ = self._build_editor_lines(buf, sel_idx, suppressed, inline_err)
                                        self._paint_owned_locked(lines, cur_col)
                                    continue
                                buf = chosen.name
                        submitted = buf
                        with self._lock:
                            self._clear_owned_locked()
                            self._active_active = False
                            self._active_lines = []
                            p_echo = self.themes.fg("accent_brand", f"{self.renderer.g.prompt} ", bold=True)
                            sys.stdout.write(p_echo + self.themes.fg("text_primary", submitted) + "\n")
                            sys.stdout.flush()
                        if submitted.strip() and (not self._history or self._history[-1] != submitted):
                            self._history.append(submitted)
                        return submitted
                    else:
                        if key in {"LEFT", "RIGHT"}:
                            continue
                        cleaned = sanitize_text(key).replace("\n", " ")
                        if cleaned:
                            buf += cleaned
                            sel_idx = 0
                            suppressed = False

                    with self._lock:
                        self._clear_owned_locked()
                        lines, cur_col, matches, _ = self._build_editor_lines(buf, sel_idx, suppressed, inline_err)
                        self._paint_owned_locked(lines, cur_col)
            finally:
                with self._lock:
                    if self._active_active:
                        self._clear_owned_locked()
                    self._active_active = False
                    self._active_lines = []

    def pick_theme(self) -> tuple[Theme | None, str | None]:
        """Interactive live `/theme` picker: Up/Down previews immediately, Enter saves, Esc cancels."""
        themes = self.themes.available_themes()
        if not themes or not self.rich_tty:
            return None, None
        orig = self.themes.active
        idx = next((i for i, t in enumerate(themes) if t.id == orig.id), 0)

        with _KeyReader() as kr:
            with self._lock:
                self._active_active = True
                lines = self.renderer.render_theme_picker(
                    themes, idx, active_id=self.themes.active.id, saved_id=self.themes.saved_id
                )
                self._paint_owned_locked(lines, 0)
            try:
                while True:
                    key = kr.read_key()
                    if key == "UP":
                        idx = (idx - 1) % len(themes)
                        self.themes.preview(themes[idx].id)
                    elif key == "DOWN":
                        idx = (idx + 1) % len(themes)
                        self.themes.preview(themes[idx].id)
                    elif key in {"ESC", "CTRL_C", "CTRL_D"}:
                        self.themes.restore(orig)
                        return None, None
                    elif key == "ENTER":
                        chosen, warn = self.themes.apply(themes[idx].id, persist=True)
                        return chosen, warn
                    with self._lock:
                        self._clear_owned_locked()
                        lines = self.renderer.render_theme_picker(
                            themes, idx, active_id=self.themes.active.id, saved_id=self.themes.saved_id
                        )
                        self._paint_owned_locked(lines, 0)
            finally:
                with self._lock:
                    self._clear_owned_locked()
                    self._active_active = False
                    self._active_lines = []
