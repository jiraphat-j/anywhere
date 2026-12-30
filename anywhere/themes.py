"""Theme engine for Anywhere v0.3.0 (Prism, Frost, Ember + validated custom JSON themes)."""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .fsutil import atomic_replace, chmod_private

THEME_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
MAX_THEME_FILE_BYTES = 65536
MIN_WCAG_CONTRAST = 4.5

TOKEN_NAMES: tuple[str, ...] = (
    "bg_surface",
    "border_muted",
    "text_primary",
    "text_muted",
    "accent_brand",
    "role_planner",
    "role_worker",
    "role_reviewer",
    "status_ok",
    "status_warn",
    "status_err",
    "steer_urgent",
    "dropdown_selected",
)
BG_TOKENS: frozenset[str] = frozenset({"bg_surface", "dropdown_selected"})
BUNDLED_ORDER: tuple[str, ...] = ("prism", "frost", "ember")
RESERVED_THEME_IDS: frozenset[str] = frozenset(BUNDLED_ORDER) | frozenset({"list", "reset", "reload", "new"})
COLOR_MODES: tuple[str, ...] = ("none", "ansi16", "ansi256", "truecolor")


class ThemeError(ValueError):
    """Raised when a custom theme file or selection is invalid."""


class ThemeCliError(ThemeError):
    """Raised when an explicit CLI `--theme` argument is invalid (exits 2)."""


@dataclass(frozen=True)
class ColorToken:
    hex: str
    ansi256: int
    ansi16: int

    def to_dict(self) -> dict[str, Any]:
        return {"hex": self.hex, "ansi256": self.ansi256, "ansi16": self.ansi16}


@dataclass(frozen=True)
class Theme:
    id: str
    label: str
    bundled: bool
    extends: str | None
    colors: Mapping[str, ColorToken]
    source_path: Path | None = None

    def color(self, token: str) -> ColorToken:
        return self.colors[token]

    def to_custom_json(self) -> dict[str, Any]:
        parent = self.extends if self.extends in BUNDLED_ORDER else (self.id if self.bundled else "prism")
        return {
            "version": 1,
            "extends": parent,
            "colors": {name: self.colors[name].to_dict() for name in TOKEN_NAMES},
        }


def _ct(hex_val: str, c256: int, c16: int) -> ColorToken:
    return ColorToken(hex=hex_val.upper(), ansi256=c256, ansi16=c16)


_PRISM_COLORS: dict[str, ColorToken] = {
    "bg_surface": _ct("#0B0C16", 232, 40),
    "border_muted": _ct("#626B86", 60, 90),
    "text_primary": _ct("#F2EFFF", 255, 97),
    "text_muted": _ct("#A7ACC2", 146, 37),
    "accent_brand": _ct("#B39AFF", 141, 95),
    "role_planner": _ct("#C69AFF", 177, 95),
    "role_worker": _ct("#69E4F4", 81, 96),
    "role_reviewer": _ct("#FFD277", 222, 93),
    "status_ok": _ct("#85E6AD", 121, 92),
    "status_warn": _ct("#FFB55C", 215, 33),
    "status_err": _ct("#FF858F", 210, 91),
    "steer_urgent": _ct("#FF78B6", 211, 95),
    "dropdown_selected": _ct("#332857", 236, 44),
}

_FROST_COLORS: dict[str, ColorToken] = {
    **_PRISM_COLORS,
    "bg_surface": _ct("#06191E", 233, 40),
    "border_muted": _ct("#47767C", 66, 90),
    "accent_brand": _ct("#67E8EF", 87, 96),
    "role_planner": _ct("#A6BCFF", 147, 94),
    "role_worker": _ct("#66EED4", 86, 96),
    "dropdown_selected": _ct("#08474B", 23, 46),
}

_EMBER_COLORS: dict[str, ColorToken] = {
    **_PRISM_COLORS,
    "bg_surface": _ct("#17110D", 233, 40),
    "border_muted": _ct("#866649", 95, 90),
    "accent_brand": _ct("#FFD275", 222, 93),
    "role_planner": _ct("#E9ADFF", 183, 95),
    "role_worker": _ct("#83E4D1", 116, 96),
    "dropdown_selected": _ct("#503319", 58, 43),
}

BUNDLED_THEMES: dict[str, Theme] = {
    "prism": Theme(id="prism", label="Prism", bundled=True, extends=None, colors=_PRISM_COLORS),
    "frost": Theme(id="frost", label="Frost", bundled=True, extends=None, colors=_FROST_COLORS),
    "ember": Theme(id="ember", label="Ember", bundled=True, extends=None, colors=_EMBER_COLORS),
}


def hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    s = hex_color.lstrip("#")
    if len(s) != 6:
        raise ThemeError(f"Invalid hex color: {hex_color!r}")
    return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)


def _srgb_channel_linear(val: int) -> float:
    c = val / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def relative_luminance(hex_color: str) -> float:
    r, g, b = hex_to_rgb(hex_color)
    return 0.2126 * _srgb_channel_linear(r) + 0.7152 * _srgb_channel_linear(g) + 0.0722 * _srgb_channel_linear(b)


def wcag_contrast(hex_a: str, hex_b: str) -> float:
    la = relative_luminance(hex_a)
    lb = relative_luminance(hex_b)
    lighter = max(la, lb)
    darker = min(la, lb)
    return (lighter + 0.05) / (darker + 0.05)


_CUBE_LEVELS = (0, 95, 135, 175, 215, 255)


def nearest_xterm256(hex_color: str) -> int:
    """Return nearest xterm index (16..255) by squared RGB distance (lowest index wins)."""
    tr, tg, tb = hex_to_rgb(hex_color)
    best_idx = 16
    best_dist = 10**9
    for idx in range(16, 232):
        v = idx - 16
        r = _CUBE_LEVELS[v // 36]
        g = _CUBE_LEVELS[(v % 36) // 6]
        b = _CUBE_LEVELS[v % 6]
        dist = (tr - r) ** 2 + (tg - g) ** 2 + (tb - b) ** 2
        if dist < best_dist:
            best_dist = dist
            best_idx = idx
    for i in range(24):
        idx = 232 + i
        g = 8 + 10 * i
        dist = (tr - g) ** 2 + (tg - g) ** 2 + (tb - g) ** 2
        if dist < best_dist:
            best_dist = dist
            best_idx = idx
    return best_idx


def validate_theme_contrast(colors: Mapping[str, ColorToken], *, source: str = "theme") -> None:
    checks = (
        ("text_primary", "bg_surface"),
        ("text_muted", "bg_surface"),
        ("text_primary", "dropdown_selected"),
    )
    for fg_name, bg_name in checks:
        ratio = wcag_contrast(colors[fg_name].hex, colors[bg_name].hex)
        if ratio < MIN_WCAG_CONTRAST:
            raise ThemeError(
                f"{source}: WCAG contrast {fg_name} ({colors[fg_name].hex}) vs "
                f"{bg_name} ({colors[bg_name].hex}) is {ratio:.2f}:1 (< {MIN_WCAG_CONTRAST:.1f}:1)."
            )


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _parse_json_no_duplicates(raw_text: str, *, source: str) -> Any:
    def _pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise ThemeError(f"{source}: duplicate JSON key {k!r}.")
            out[k] = v
        return out

    try:
        return json.loads(raw_text, object_pairs_hook=_pairs_hook)
    except json.JSONDecodeError as exc:
        raise ThemeError(f"{source}: invalid JSON ({exc.msg}).") from exc


def load_custom_theme_file(path: Path) -> Theme:
    """Strictly parse and validate a custom theme JSON file under `~/.anywhere/themes/<id>.json`."""
    p = Path(path)
    theme_id = p.stem
    if not THEME_ID_RE.fullmatch(theme_id):
        raise ThemeError(f"{p.name}: invalid theme ID {theme_id!r} (expected [a-z][a-z0-9_-]{{0,31}}).")
    if theme_id in RESERVED_THEME_IDS:
        raise ThemeError(f"{p.name}: theme ID {theme_id!r} is reserved.")
    if p.is_symlink():
        raise ThemeError(f"{p.name}: symlinks are rejected for custom themes.")
    try:
        size = p.stat().st_size
    except OSError as exc:
        raise ThemeError(f"{p.name}: cannot stat file ({exc}).") from exc
    if size > MAX_THEME_FILE_BYTES:
        raise ThemeError(f"{p.name}: theme file exceeds {MAX_THEME_FILE_BYTES} bytes.")

    raw_text = p.read_text(encoding="utf-8")
    data = _parse_json_no_duplicates(raw_text, source=p.name)
    if not isinstance(data, dict):
        raise ThemeError(f"{p.name}: top-level JSON value must be an object.")

    allowed_top = {"version", "extends", "colors"}
    unknown_top = set(data.keys()) - allowed_top
    if unknown_top:
        raise ThemeError(f"{p.name}: unknown field(s): {', '.join(sorted(unknown_top))}.")

    version = data.get("version")
    if not _is_strict_int(version) or version != 1:
        raise ThemeError(f"{p.name}: 'version' must be integer 1.")

    parent_id = data.get("extends")
    if not isinstance(parent_id, str) or parent_id not in BUNDLED_THEMES:
        raise ThemeError(
            f"{p.name}: 'extends' must be a bundled theme ({', '.join(BUNDLED_ORDER)}); no parent chains allowed."
        )

    raw_colors = data.get("colors")
    if not isinstance(raw_colors, dict):
        raise ThemeError(f"{p.name}: 'colors' must be an object.")

    merged = dict(BUNDLED_THEMES[parent_id].colors)
    for token_name, spec in raw_colors.items():
        if token_name not in merged:
            raise ThemeError(f"{p.name}: unknown color token {token_name!r}.")
        parent_tok = merged[token_name]
        is_bg = token_name in BG_TOKENS

        if isinstance(spec, str):
            if not HEX_COLOR_RE.fullmatch(spec):
                raise ThemeError(f"{p.name}: colors.{token_name} must be #RRGGBB.")
            hex_u = spec.upper()
            c256 = parent_tok.ansi256 if hex_u == parent_tok.hex else nearest_xterm256(hex_u)
            merged[token_name] = ColorToken(hex=hex_u, ansi256=c256, ansi16=parent_tok.ansi16)
            continue

        if isinstance(spec, dict):
            unknown_sub = set(spec.keys()) - {"hex", "ansi256", "ansi16"}
            if unknown_sub:
                raise ThemeError(f"{p.name}: colors.{token_name} has unknown field(s): {', '.join(sorted(unknown_sub))}.")
            hex_raw = spec.get("hex")
            if not isinstance(hex_raw, str) or not HEX_COLOR_RE.fullmatch(hex_raw):
                raise ThemeError(f"{p.name}: colors.{token_name}.hex must be #RRGGBB.")
            hex_u = hex_raw.upper()

            if "ansi256" in spec:
                c256 = spec["ansi256"]
                if not _is_strict_int(c256) or not (0 <= c256 <= 255):
                    raise ThemeError(f"{p.name}: colors.{token_name}.ansi256 must be integer 0..255.")
            else:
                c256 = parent_tok.ansi256 if hex_u == parent_tok.hex else nearest_xterm256(hex_u)

            if "ansi16" in spec:
                c16 = spec["ansi16"]
                valid_16 = (
                    _is_strict_int(c16)
                    and (
                        (40 <= c16 <= 47 or 100 <= c16 <= 107)
                        if is_bg
                        else (30 <= c16 <= 37 or 90 <= c16 <= 97)
                    )
                )
                if not valid_16:
                    kind = "background (40..47 or 100..107)" if is_bg else "foreground (30..37 or 90..97)"
                    raise ThemeError(f"{p.name}: colors.{token_name}.ansi16 must be {kind}.")
            else:
                c16 = parent_tok.ansi16

            merged[token_name] = ColorToken(hex=hex_u, ansi256=c256, ansi16=c16)
            continue

        raise ThemeError(f"{p.name}: colors.{token_name} must be a #RRGGBB string or object.")

    validate_theme_contrast(merged, source=p.name)
    label = theme_id.replace("-", " ").replace("_", " ").title()
    return Theme(id=theme_id, label=label, bundled=False, extends=parent_id, colors=merged, source_path=p)


def detect_color_mode(
    env: Mapping[str, str] | None = None,
    *,
    is_tty: bool = True,
    platform_name: str | None = None,
    vt_enabled: bool | None = None,
) -> str:
    """Adaptively detect terminal color capability (`none`, `ansi16`, `ansi256`, `truecolor`)."""
    source = os.environ if env is None else env
    if source.get("NO_COLOR", "") != "":
        return "none"
    if not is_tty:
        return "none"
    term = (source.get("TERM") or "").strip().lower()
    if term == "dumb":
        return "none"
    colorterm = (source.get("COLORTERM") or "").strip().lower()
    if colorterm in {"truecolor", "24bit"}:
        return "truecolor"
    if "256color" in term:
        return "ansi256"

    plat = os.name if platform_name is None else platform_name
    if plat == "nt":
        if source.get("WT_SESSION") or (source.get("TERM_PROGRAM") or "").strip().lower() in {
            "vscode",
            "wezterm",
            "alacritty",
            "hyper",
            "mintty",
        }:
            return "truecolor"
        if vt_enabled is True:
            return "truecolor"
        if vt_enabled is False:
            return "none"
        if term == "":
            return "truecolor"
        return "ansi16"

    if term == "":
        return "none"
    return "ansi16"


def _fg_seq(tok: ColorToken, mode: str) -> str:
    if mode == "truecolor":
        r, g, b = hex_to_rgb(tok.hex)
        return f"38;2;{r};{g};{b}"
    if mode == "ansi256":
        return f"38;5;{tok.ansi256}"
    if mode == "ansi16":
        return str(tok.ansi16)
    return ""


def _bg_seq(tok: ColorToken, mode: str) -> str:
    if mode == "truecolor":
        r, g, b = hex_to_rgb(tok.hex)
        return f"48;2;{r};{g};{b}"
    if mode == "ansi256":
        return f"48;5;{tok.ansi256}"
    if mode == "ansi16":
        return str(tok.ansi16)
    return ""


class ThemeManager:
    """Manages bundled/custom themes, launch precedence, live preview/rollback, and SGR rendering."""

    def __init__(
        self,
        *,
        home_dir: Path | None = None,
        color_mode: str = "truecolor",
    ) -> None:
        base_home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home()
        self._anywhere_dir = base_home / ".anywhere"
        self.appearance_path = self._anywhere_dir / "appearance.json"
        self.themes_dir = self._anywhere_dir / "themes"
        self._color_mode = color_mode if color_mode in COLOR_MODES else "none"
        self._lock = threading.RLock()
        self._active: Theme = BUNDLED_THEMES["prism"]
        self._saved_id: str = "prism"
        self._warnings: list[str] = []

    @property
    def active(self) -> Theme:
        with self._lock:
            return self._active

    @property
    def saved_id(self) -> str:
        with self._lock:
            return self._saved_id

    @property
    def color_mode(self) -> str:
        with self._lock:
            return self._color_mode

    def set_color_mode(self, mode: str) -> None:
        with self._lock:
            self._color_mode = mode if mode in COLOR_MODES else "none"

    def pop_warnings(self) -> list[str]:
        with self._lock:
            out = list(self._warnings)
            self._warnings.clear()
            return out

    def load_custom_themes(self, *, record_warnings: bool = False) -> dict[str, Theme]:
        found: dict[str, Theme] = {}
        if not self.themes_dir.exists() or not self.themes_dir.is_dir():
            return found
        for fp in sorted(self.themes_dir.glob("*.json")):
            try:
                th = load_custom_theme_file(fp)
                found[th.id] = th
            except ThemeError as exc:
                if record_warnings:
                    self._warnings.append(f"Skipping custom theme: {exc}")
        return found

    def available_themes(self, *, record_warnings: bool = False) -> list[Theme]:
        custom = self.load_custom_themes(record_warnings=record_warnings)
        ordered = [BUNDLED_THEMES[k] for k in BUNDLED_ORDER]
        for k in sorted(custom.keys()):
            ordered.append(custom[k])
        return ordered

    def get_theme(self, theme_id: str) -> Theme:
        clean = (theme_id or "").strip().lower()
        if clean in BUNDLED_THEMES:
            return BUNDLED_THEMES[clean]
        if not THEME_ID_RE.fullmatch(clean):
            raise ThemeError(f"Invalid theme ID: {theme_id!r}.")
        fp = self.themes_dir / f"{clean}.json"
        if not fp.exists():
            valid = ", ".join(t.id for t in self.available_themes())
            raise ThemeError(f"Unknown theme {theme_id!r}. Valid choices: {valid}.")
        return load_custom_theme_file(fp)

    def _read_saved_id(self) -> str | None:
        if not self.appearance_path.exists():
            return None
        try:
            raw = _parse_json_no_duplicates(self.appearance_path.read_text(encoding="utf-8"), source=self.appearance_path.name)
        except (OSError, ThemeError) as exc:
            self._warnings.append(f"Invalid appearance.json ({exc}); falling back.")
            return None
        if not isinstance(raw, dict) or raw.get("version") != 1 or not isinstance(raw.get("theme"), str):
            self._warnings.append("Invalid appearance.json schema; falling back.")
            return None
        return raw["theme"].strip().lower()

    def _write_saved_id(self, theme_id: str) -> None:
        self.appearance_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.appearance_path.with_name(
            f".{self.appearance_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            tmp.write_text(json.dumps({"version": 1, "theme": theme_id}), encoding="utf-8")
            chmod_private(tmp)
            atomic_replace(tmp, self.appearance_path)
            chmod_private(self.appearance_path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def resolve_launch_theme(
        self,
        *,
        cli_theme: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> Theme:
        """Resolve theme once at startup: CLI flag > ANYWHERE_THEME > appearance.json > prism."""
        source = os.environ if env is None else env
        with self._lock:
            saved_raw = self._read_saved_id()
            if saved_raw:
                try:
                    _ = self.get_theme(saved_raw)
                    self._saved_id = saved_raw
                except ThemeError as exc:
                    self._warnings.append(f"Saved theme invalid ({exc}); falling back.")
                    self._saved_id = "prism"

            if cli_theme is not None and cli_theme.strip():
                try:
                    chosen = self.get_theme(cli_theme)
                except ThemeError as exc:
                    valid = ", ".join(t.id for t in self.available_themes())
                    raise ThemeCliError(f"Invalid --theme {cli_theme!r}: {exc} (valid: {valid})") from exc
                self._active = chosen
                return chosen

            env_raw = (source.get("ANYWHERE_THEME") or "").strip()
            if env_raw:
                try:
                    chosen = self.get_theme(env_raw)
                    self._active = chosen
                    return chosen
                except ThemeError as exc:
                    self._warnings.append(f"Invalid ANYWHERE_THEME={env_raw!r} ({exc}); falling back.")

            try:
                chosen = self.get_theme(self._saved_id)
            except ThemeError:
                chosen = BUNDLED_THEMES["prism"]
                self._saved_id = "prism"
            self._active = chosen
            return chosen

    def preview(self, theme_id: str) -> Theme:
        with self._lock:
            th = self.get_theme(theme_id)
            self._active = th
            return th

    def restore(self, theme: Theme) -> None:
        with self._lock:
            self._active = theme

    def apply(self, theme_id: str, *, persist: bool = True, env: Mapping[str, str] | None = None) -> tuple[Theme, str | None]:
        source = os.environ if env is None else env
        with self._lock:
            prev_active = self._active
            prev_saved = self._saved_id
            chosen = self.get_theme(theme_id)
            self._active = chosen
            warning: str | None = None
            if persist:
                try:
                    self._write_saved_id(chosen.id)
                    self._saved_id = chosen.id
                except OSError as exc:
                    self._active = prev_active
                    self._saved_id = prev_saved
                    raise ThemeError(f"Failed saving theme to {self.appearance_path}: {exc}") from exc
                env_override = (source.get("ANYWHERE_THEME") or "").strip()
                if env_override and env_override.lower() != chosen.id:
                    warning = f"Note: ANYWHERE_THEME={env_override!r} will override saved theme next launch."
            return chosen, warning

    def reset(self, *, env: Mapping[str, str] | None = None) -> tuple[Theme, str | None]:
        return self.apply("prism", persist=True, env=env)

    def reload(self) -> Theme:
        with self._lock:
            reloaded = self.get_theme(self._active.id)
            self._active = reloaded
            return reloaded

    def create_custom(self, new_id: str) -> Path:
        clean = (new_id or "").strip().lower()
        if not THEME_ID_RE.fullmatch(clean):
            raise ThemeError(f"Invalid theme ID {new_id!r} (use [a-z][a-z0-9_-]{{0,31}}).")
        if clean in RESERVED_THEME_IDS:
            raise ThemeError(f"Theme ID {clean!r} is reserved.")
        self.themes_dir.mkdir(parents=True, exist_ok=True)
        dest = self.themes_dir / f"{clean}.json"
        if dest.exists():
            raise ThemeError(f"Custom theme already exists: {dest} (refusing to overwrite).")
        with self._lock:
            payload = self._active.to_custom_json()
        tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            atomic_replace(tmp, dest)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        return dest

    def list_themes(self) -> list[dict[str, Any]]:
        with self._lock:
            items: list[dict[str, Any]] = []
            for th in self.available_themes():
                items.append(
                    {
                        "id": th.id,
                        "label": th.label,
                        "bundled": th.bundled,
                        "extends": th.extends,
                        "active": th.id == self._active.id,
                        "saved": th.id == self._saved_id,
                    }
                )
            return items

    # ------------------------------------------------------------------
    # SGR Styling Helpers (Single Centralized Resolver)
    # ------------------------------------------------------------------

    def fg(self, token: str, text: str, *, bold: bool = False) -> str:
        if not text:
            return ""
        with self._lock:
            mode = self._color_mode
            if mode == "none":
                return text
            tok = self._active.color(token)
        parts: list[str] = []
        if bold:
            parts.append("1")
        parts.append(_fg_seq(tok, mode))
        return f"\x1b[{';'.join(p for p in parts if p)}m{text}\x1b[0m"

    def bold(self, text: str) -> str:
        if not text:
            return ""
        with self._lock:
            if self._color_mode == "none":
                return text
        return f"\x1b[1m{text}\x1b[0m"

    def selected_row(self, text: str, *, bold: bool = True) -> str:
        if not text:
            return ""
        with self._lock:
            mode = self._color_mode
            if mode == "none":
                return text
            bg_tok = self._active.color("dropdown_selected")
            fg_tok = self._active.color("text_primary")
        if mode == "ansi16":
            fg_code = "30" if bg_tok.ansi16 in {46, 43} else "97"
            bg_code = str(bg_tok.ansi16)
            parts = (["1"] if bold else []) + [fg_code, bg_code]
            return f"\x1b[{';'.join(parts)}m{text}\x1b[0m"
        parts = (["1"] if bold else []) + [_fg_seq(fg_tok, mode), _bg_seq(bg_tok, mode)]
        return f"\x1b[{';'.join(p for p in parts if p)}m{text}\x1b[0m"

    def surface_line(self, styled_text: str) -> str:
        if not styled_text:
            return ""
        with self._lock:
            mode = self._color_mode
            if mode not in {"truecolor", "ansi256"}:
                return styled_text
            bg_code = _bg_seq(self._active.color("bg_surface"), mode)
        bg = f"\x1b[{bg_code}m"
        return f"{bg}{styled_text.replace(chr(27) + '[0m', chr(27) + '[0m' + bg)}\x1b[0m"
