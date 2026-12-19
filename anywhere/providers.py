"""Model-agnostic API provider presets, secret-safe profile store, and 5-step `anywhere setup` wizard."""

from __future__ import annotations

import getpass
import json
import os
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from .fsutil import atomic_replace, chmod_private
from .themes import ThemeManager
from .tui import Renderer, detect_ascii_mode


@dataclass(frozen=True)
class ProviderPreset:
    id: str
    label: str
    protocol: str  # "openai" | "anthropic"
    base_url: str
    default_env: str
    needs_key: bool
    hint: str


PROVIDER_PRESETS: dict[str, ProviderPreset] = {
    "openai": ProviderPreset("openai", "OpenAI", "openai", "https://api.openai.com/v1", "OPENAI_API_KEY", True, "key"),
    "gemini": ProviderPreset("gemini", "Gemini", "openai", "https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY", True, "key"),
    "anthropic": ProviderPreset("anthropic", "Anthropic", "anthropic", "https://api.anthropic.com/v1", "ANTHROPIC_API_KEY", True, "key"),
    "openrouter": ProviderPreset("openrouter", "OpenRouter", "openai", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", True, "key"),
    "ollama": ProviderPreset("ollama", "Ollama", "openai", "http://localhost:11434/v1", "", False, "local"),
    "lmstudio": ProviderPreset("lmstudio", "LM Studio", "openai", "http://localhost:1234/v1", "", False, "local"),
    "deepseek": ProviderPreset("deepseek", "DeepSeek", "openai", "https://api.deepseek.com/v1", "DEEPSEEK_API_KEY", True, "key"),
    "groq": ProviderPreset("groq", "Groq", "openai", "https://api.groq.com/openai/v1", "GROQ_API_KEY", True, "key"),
    "custom": ProviderPreset("custom", "Custom", "openai", "", "OPENAI_API_KEY", True, "enter endpoint"),
}
PRESET_ORDER: tuple[str, ...] = ("openai", "gemini", "anthropic", "openrouter", "ollama", "lmstudio", "deepseek", "groq", "custom")

MASKED_KEY = "********"
_SESSION_KEYS: dict[str, str] = {}
_SESSION_LOCK = threading.Lock()


def mask_key_status(status: str) -> str:
    if status in {"configured", "session-only"}:
        return f"{MASKED_KEY} {status}"
    return status


class ProviderStore:
    """Stores named provider profiles outside repos (`~/.anywhere/providers.json`) with ZERO plaintext keys on disk."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path).expanduser().resolve() if path is not None else (Path.home() / ".anywhere" / "providers.json")
        self._lock = threading.RLock()

    def _blank(self) -> dict[str, Any]:
        return {
            "version": 1,
            "default_planner": None,
            "default_worker": None,
            "profiles": {},
        }

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return self._blank()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return self._blank()
        if not isinstance(raw, dict) or raw.get("version") != 1:
            return self._blank()
        if not isinstance(raw.get("profiles"), dict):
            raw["profiles"] = {}
        raw.setdefault("default_planner", None)
        raw.setdefault("default_worker", None)
        return raw

    def _save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            chmod_private(tmp)
            atomic_replace(tmp, self.path)
            chmod_private(self.path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    @staticmethod
    def set_session_key(profile_name: str, api_key: str) -> None:
        clean = (api_key or "").strip()
        with _SESSION_LOCK:
            if clean:
                _SESSION_KEYS[profile_name] = clean
            else:
                _SESSION_KEYS.pop(profile_name, None)

    @staticmethod
    def get_session_key(profile_name: str) -> str | None:
        with _SESSION_LOCK:
            return _SESSION_KEYS.get(profile_name)

    def key_status(self, profile: Mapping[str, Any], *, env: Mapping[str, str] | None = None) -> str:
        source = os.environ if env is None else env
        name = str(profile.get("name") or "")
        env_name = str(profile.get("api_key_env") or "").strip()
        provider = str(profile.get("provider") or "custom").lower()
        preset = PROVIDER_PRESETS.get(provider)
        if env_name and source.get(env_name, "").strip():
            return "configured"
        if name and self.get_session_key(name):
            return "session-only"
        if preset is not None and not preset.needs_key:
            return "optional"
        return "missing"

    def resolve_api_key(self, profile: Mapping[str, Any], *, env: Mapping[str, str] | None = None) -> str | None:
        source = os.environ if env is None else env
        env_name = str(profile.get("api_key_env") or "").strip()
        if env_name:
            val = source.get(env_name, "").strip()
            if val:
                return val
        name = str(profile.get("name") or "")
        if name:
            return self.get_session_key(name)
        return None

    def _build_profile_record(
        self,
        name: str,
        *,
        provider: str,
        model: str,
        base_url: str | None = None,
        protocol: str | None = None,
        api_key_env: str | None = None,
        workers: int = 1,
    ) -> dict[str, Any]:
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("Profile name cannot be empty.")
        prov = (provider or "custom").strip().lower()
        if prov not in PROVIDER_PRESETS:
            raise ValueError(f"Unknown provider {provider!r}. Expected one of: {', '.join(PRESET_ORDER)}")
        preset = PROVIDER_PRESETS[prov]
        clean_model = (model or "").strip()
        if not clean_model:
            raise ValueError(f"Model name is required for profile {clean_name!r}.")
        eff_base = (base_url.strip() if base_url is not None and base_url.strip() else preset.base_url).rstrip("/")
        if not eff_base:
            raise ValueError(f"base_url is required for provider {prov!r}.")
        eff_proto = (protocol.strip().lower() if protocol and protocol.strip() else preset.protocol)
        if eff_proto not in {"openai", "anthropic"}:
            raise ValueError(f"Unsupported protocol {eff_proto!r}. Expected 'openai' or 'anthropic'.")
        eff_env = preset.default_env if api_key_env is None else api_key_env.strip()
        eff_workers = max(1, min(16, int(workers)))
        return {
            "name": clean_name,
            "provider": prov,
            "protocol": eff_proto,
            "base_url": eff_base,
            "model": clean_model,
            "api_key_env": eff_env,
            "workers": eff_workers,
        }

    def save_profile(
        self,
        name: str,
        *,
        provider: str,
        model: str,
        base_url: str | None = None,
        protocol: str | None = None,
        api_key_env: str | None = None,
        session_api_key: str | None = None,
        set_default_for: str | None = None,
        workers: int = 1,
    ) -> dict[str, Any]:
        rec = self._build_profile_record(
            name,
            provider=provider,
            model=model,
            base_url=base_url,
            protocol=protocol,
            api_key_env=api_key_env,
            workers=workers,
        )
        with self._lock:
            data = self._load()
            data["profiles"][rec["name"]] = rec
            if set_default_for in {"planner", "both"}:
                data["default_planner"] = rec["name"]
            if set_default_for in {"worker", "both"}:
                data["default_worker"] = rec["name"]
            self._save(data)
        if session_api_key:
            self.set_session_key(rec["name"], session_api_key)
        return dict(rec)

    def commit_profiles(
        self,
        profiles: list[dict[str, Any]],
        *,
        default_planner: str | None = None,
        default_worker: str | None = None,
        session_keys: Mapping[str, str] | None = None,
    ) -> None:
        """Atomically save multiple profiles together (used by 5-step setup wizard)."""
        with self._lock:
            data = self._load()
            for item in profiles:
                rec = self._build_profile_record(
                    item["name"],
                    provider=item["provider"],
                    model=item["model"],
                    base_url=item.get("base_url"),
                    protocol=item.get("protocol"),
                    api_key_env=item.get("api_key_env"),
                    workers=int(item.get("workers", 1)),
                )
                data["profiles"][rec["name"]] = rec
            if default_planner is not None:
                data["default_planner"] = default_planner
            if default_worker is not None:
                data["default_worker"] = default_worker
            self._save(data)
        if session_keys:
            for k, v in session_keys.items():
                self.set_session_key(k, v)

    def get_profile(self, name_or_role: str | None) -> dict[str, Any] | None:
        if not name_or_role:
            return None
        key = name_or_role.strip()
        with self._lock:
            data = self._load()
            profiles = data["profiles"]
            if key in profiles:
                return dict(profiles[key])
            if key.lower() == "planner" and data.get("default_planner") in profiles:
                return dict(profiles[data["default_planner"]])
            if key.lower() == "worker" and data.get("default_worker") in profiles:
                return dict(profiles[data["default_worker"]])
            return None

    def get_defaults(self) -> tuple[str | None, str | None]:
        with self._lock:
            data = self._load()
            return data.get("default_planner"), data.get("default_worker")

    def list_profiles(self, *, env: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
        with self._lock:
            data = self._load()
            dp = data.get("default_planner")
            dw = data.get("default_worker")
            out: list[dict[str, Any]] = []
            for name in sorted(data["profiles"].keys()):
                rec = dict(data["profiles"][name])
                rec["key_status"] = self.key_status(rec, env=env)
                rec["key_display"] = mask_key_status(rec["key_status"])
                rec["is_default_planner"] = name == dp
                rec["is_default_worker"] = name == dw
                out.append(rec)
            return out

    def delete_profile(self, name: str) -> bool:
        clean = (name or "").strip()
        with self._lock:
            data = self._load()
            if clean not in data["profiles"]:
                return False
            data["profiles"].pop(clean, None)
            if data.get("default_planner") == clean:
                data["default_planner"] = None
            if data.get("default_worker") == clean:
                data["default_worker"] = None
            self._save(data)
            return True


def _prompt_preset(
    step_title: str,
    renderer: Renderer,
    store: ProviderStore,
    input_fn: Callable[[str], str],
    print_fn: Callable[[str], None],
) -> ProviderPreset:
    print_fn("")
    print_fn(renderer.themes.fg("accent_brand", f"{renderer.g.brand} Anywhere   {step_title}", bold=True))
    for i, pid in enumerate(PRESET_ORDER, start=1):
        p = PROVIDER_PRESETS[pid]
        if p.needs_key and p.default_env:
            has = bool(os.environ.get(p.default_env, "").strip())
            status = f"key {MASKED_KEY} configured" if has else "key missing"
            tok = "status_ok" if has else "text_muted"
        else:
            status = p.hint
            tok = "text_muted"
        print_fn(f"  {i}. {renderer.themes.fg('text_primary', f'{p.label:<12}')} {renderer.themes.fg(tok, status)}")
    while True:
        raw = input_fn("Select provider [1-9] (or 'q' to cancel): ").strip().lower()
        if raw in {"q", "cancel"}:
            raise KeyboardInterrupt
        if raw.isdigit() and 1 <= int(raw) <= len(PRESET_ORDER):
            return PROVIDER_PRESETS[PRESET_ORDER[int(raw) - 1]]
        if raw in PROVIDER_PRESETS:
            return PROVIDER_PRESETS[raw]
        print_fn("Invalid choice. Enter 1-9 or a provider name.")


def _collect_profile_step(
    step_label: str,
    preset: ProviderPreset,
    *,
    default_name: str,
    is_worker: bool,
    input_fn: Callable[[str], str],
    getpass_fn: Callable[[str], str],
    print_fn: Callable[[str], None],
) -> tuple[dict[str, Any], str | None]:
    print_fn("")
    print_fn(f"{step_label}  (Provider: {preset.label})")
    proto = preset.protocol
    base_url = preset.base_url
    if preset.id == "custom":
        raw_proto = input_fn("  Protocol [openai/anthropic] (default openai): ").strip().lower() or "openai"
        if raw_proto not in {"openai", "anthropic"}:
            raise ValueError("Protocol must be 'openai' or 'anthropic'.")
        proto = raw_proto
        base_url = input_fn("  Base URL (e.g. https://api.example.com/v1): ").strip().rstrip("/")
        if not base_url:
            raise ValueError("Base URL is required for custom provider.")

    prof_name = input_fn(f"  Profile alias (default {default_name}): ").strip() or default_name
    model = ""
    while not model:
        model = input_fn("  Model ID: ").strip()
        if model.lower() == "q":
            raise KeyboardInterrupt

    env_name = preset.default_env
    session_key: str | None = None
    if preset.needs_key:
        entered_env = input_fn(f"  API key env var (default {env_name or 'OPENAI_API_KEY'}): ").strip()
        env_name = entered_env or env_name or "OPENAI_API_KEY"
        if not os.environ.get(env_name, "").strip():
            ans = input_fn(f"  {env_name} is not set. Enter session-only key now? [y/N]: ").strip().lower()
            if ans == "y":
                try:
                    entered_key = getpass_fn("  API key (hidden, session-only, never saved to disk): ").strip()
                except Exception as exc:
                    raise RuntimeError(f"Secret entry unavailable: {exc}") from exc
                if entered_key:
                    session_key = entered_key
    else:
        env_name = ""

    workers = 1
    if is_worker:
        raw_w = input_fn("  Parallel workers [1-16] (default 1): ").strip() or "1"
        workers = max(1, min(16, int(raw_w)))

    return (
        {
            "name": prof_name,
            "provider": preset.id,
            "protocol": proto,
            "base_url": base_url,
            "model": model,
            "api_key_env": env_name,
            "workers": workers,
        },
        session_key,
    )


def run_setup_wizard(
    store: ProviderStore,
    theme_manager: ThemeManager,
    *,
    force_ascii: bool = False,
    input_fn: Callable[[str], str] = input,
    getpass_fn: Callable[[str], str] = getpass.getpass,
    print_fn: Callable[[str], None] = print,
) -> int:
    """5-step interactive setup wizard matching Anywhere v0.3.0 spec.md Section 08."""
    renderer = Renderer(theme_manager, ascii_mode=detect_ascii_mode(force_ascii=force_ascii))
    session_keys: dict[str, str] = {}
    try:
        p_preset = _prompt_preset("setup 1/5   Planner provider", renderer, store, input_fn, print_fn)
        p_prof, p_skey = _collect_profile_step(
            "2/5   Planner profile",
            p_preset,
            default_name="reasoning",
            is_worker=False,
            input_fn=input_fn,
            getpass_fn=getpass_fn,
            print_fn=print_fn,
        )
        if p_skey:
            session_keys[p_prof["name"]] = p_skey

        print_fn("")
        reuse = input_fn(f"3/5   Worker provider — reuse {p_preset.label}? [Y/n]: ").strip().lower()
        w_preset = p_preset if reuse in {"", "y", "yes"} else _prompt_preset("setup 3/5   Worker provider", renderer, store, input_fn, print_fn)
        w_prof, w_skey = _collect_profile_step(
            "4/5   Worker profile",
            w_preset,
            default_name="fast",
            is_worker=True,
            input_fn=input_fn,
            getpass_fn=getpass_fn,
            print_fn=print_fn,
        )
        if w_skey:
            session_keys[w_prof["name"]] = w_skey

        # Step 5/5 Review + staged theme selection
        staged_theme = theme_manager.active.id
        avail_ids = [t.id for t in theme_manager.available_themes()]
        print_fn("")
        print_fn(renderer.themes.fg("accent_brand", "5/5   Review", bold=True))
        p_key_txt = mask_key_status("configured" if (p_prof["api_key_env"] and os.environ.get(p_prof["api_key_env"], "").strip()) else ("session-only" if p_prof["name"] in session_keys else ("optional" if not p_preset.needs_key else "missing")))
        w_key_txt = mask_key_status("configured" if (w_prof["api_key_env"] and os.environ.get(w_prof["api_key_env"], "").strip()) else ("session-only" if w_prof["name"] in session_keys else ("optional" if not w_preset.needs_key else "missing")))
        print_fn(f"      Planner   {p_preset.label} / {p_prof['model']}   read-only   {p_key_txt}")
        print_fn(f"      Worker    {w_preset.label} / {w_prof['model']}   x {w_prof['workers']}       {w_key_txt}")
        print_fn(f"      Theme     {staged_theme}  (choices: {', '.join(avail_ids)})")
        pick_t = input_fn(f"      Change theme [{staged_theme}]: ").strip().lower()
        if pick_t:
            if pick_t in avail_ids:
                staged_theme = pick_t
            else:
                print_fn(f"      Keeping {staged_theme} (unknown theme {pick_t!r}).")

        confirm = input_fn("Save profiles & theme? [Y/n]: ").strip().lower()
        if confirm not in {"", "y", "yes"}:
            print_fn("Cancelled. Existing settings left intact.")
            return 0

        store.commit_profiles(
            [p_prof, w_prof],
            default_planner=p_prof["name"],
            default_worker=w_prof["name"],
            session_keys=session_keys,
        )
        _, warn = theme_manager.apply(staged_theme, persist=True)
        print_fn(renderer.themes.fg("status_ok", f"{renderer.g.ok} Saved profiles to {store.path}"))
        if warn:
            print_fn(renderer.themes.fg("status_warn", warn))
        print_fn("Next: run `anywhere run` (interactive Planner+Worker chat) or `anywhere worker`.")
        return 0
    except KeyboardInterrupt:
        print_fn("\nCancelled. Existing settings left intact.")
        return 1
    except Exception as exc:
        print_fn(f"Setup error: {exc}")
        return 2
