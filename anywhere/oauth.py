"""Multi-client Gemini App OAuth 2.0 + PKCE + human pairing PIN store."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .fsutil import atomic_replace, chmod_private

PAIRING_TTL_SECONDS = 300
AUTH_CODE_TTL_SECONDS = 90
ACCESS_TOKEN_TTL_SECONDS = 900
REFRESH_TOKEN_TTL_SECONDS = 30 * 86400
MAX_PIN_TRIES = 5
CONFIRMATION_TTL_SECONDS = 120

PIN_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
GOOGLE_CALLBACK_HOSTS = frozenset(
    {
        "oauth-redirect.googleusercontent.com",
        "oauth-redirect-sandbox.googleusercontent.com",
        "oauth-redirect-test.googleusercontent.com",
        "vertexaisearch.cloud.google.com",
    }
)
CALLBACK_PATH_RE = re.compile(r"^/(a|r)/[A-Za-z0-9._~/-]+$")
SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,256}$")
PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
STATE_RE = re.compile(r"^[ -~]{1,4096}$")
PIN_INPUT_RE = re.compile(r"^[A-Za-z2-9\s-]{1,48}$")
PIN_CLEAN_RE = re.compile(r"^[23456789A-HJ-NP-Z]{12}$")
SUPPORTED_AUTH_METHODS = ("client_secret_post", "client_secret_basic", "none")


class OAuthError(Exception):
    """Raised when an OAuth request violates protocol or security policy."""


def _opaque() -> str:
    return secrets.token_urlsafe(32)


def _sha256_b64(value: str) -> str:
    digest = hashlib.sha256(value.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _safe_equal(a: str, b: str) -> bool:
    if not isinstance(a, str) or not isinstance(b, str):
        return False
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def generate_grouped_pin() -> str:
    raw = "".join(PIN_ALPHABET[secrets.randbelow(len(PIN_ALPHABET))] for _ in range(12))
    return f"{raw[:4]}-{raw[4:8]}-{raw[8:12]}"


def normalize_pin(raw_pin: str) -> str | None:
    if not isinstance(raw_pin, str) or not PIN_INPUT_RE.match(raw_pin):
        return None
    cleaned = re.sub(r"[\s-]", "", raw_pin.upper())
    if not PIN_CLEAN_RE.match(cleaned):
        return None
    return cleaned


def is_valid_google_callback(uri: str) -> bool:
    """Validate Google OAuth redirect URIs used by Gemini Custom Apps."""
    if not isinstance(uri, str) or len(uri) > 512:
        return False
    try:
        parsed = urlparse(uri)
    except ValueError:
        return False
    if (
        parsed.scheme != "https"
        or parsed.hostname not in GOOGLE_CALLBACK_HOSTS
        or parsed.port is not None
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        return False
    if parsed.hostname == "vertexaisearch.cloud.google.com":
        return parsed.path == "/oauth-redirect" or parsed.path.startswith("/oauth-redirect/")
    return bool(CALLBACK_PATH_RE.match(parsed.path))


class OAuthStore:
    """Persistent multi-client OAuth 2.0 store with hashed credentials and PKCE."""

    def __init__(
        self,
        db_path: Path,
        issuer: str,
        accept_redirect: Callable[[str], bool] = is_valid_google_callback,
    ) -> None:
        parsed = urlparse(issuer)
        if parsed.scheme not in {"https", "http"} or not parsed.netloc:
            raise ValueError(f"Invalid OAuth issuer: {issuer!r}")
        self._db_path = Path(db_path)
        self._issuer = issuer.rstrip("/")
        self._resource = f"{self._issuer}/mcp"
        self._accept_redirect = accept_redirect
        self._form_key = secrets.token_bytes(32)
        self._lock = threading.RLock()

    @property
    def issuer(self) -> str:
        return self._issuer

    @property
    def resource(self) -> str:
        return self._resource

    @property
    def metadata_url(self) -> str:
        return f"{self._issuer}/.well-known/oauth-protected-resource/mcp"

    def _blank(self) -> dict[str, Any]:
        return {
            "version": 1,
            "issuer": self._issuer,
            "pending_pair": None,
            "clients": {},
        }

    def _load(self) -> dict[str, Any]:
        if not self._db_path.exists():
            return self._blank()
        try:
            data = json.loads(self._db_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise OAuthError("OAuth store corrupted") from exc
        if data.get("version") != 1 or data.get("issuer") != self._issuer:
            # If the ephemeral tunnel URL changed (e.g. new trycloudflare.com hostname), reset cleanly.
            return self._blank()
        data.setdefault("pending_pair", None)
        data.setdefault("clients", {})
        return data

    def _save(self, data: dict[str, Any]) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._db_path.with_name(
            f".{self._db_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            chmod_private(tmp)
            atomic_replace(tmp, self._db_path)
            chmod_private(self._db_path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def make_confirmation(self, params: dict[str, str], fields: tuple[str, ...]) -> str:
        expires = str(int((time.time() + CONFIRMATION_TTL_SECONDS) * 1000))
        payload = json.dumps([expires, *(params.get(k, "") for k in fields)], separators=(",", ":"))
        sig = base64.urlsafe_b64encode(
            hmac.new(self._form_key, payload.encode("utf-8"), hashlib.sha256).digest()
        ).rstrip(b"=").decode("ascii")
        return f"{expires}.{sig}"

    def verify_confirmation(
        self, token: str, params: dict[str, str], fields: tuple[str, ...]
    ) -> bool:
        if not isinstance(token, str):
            return False
        m = re.match(r"^(\d{13})\.([A-Za-z0-9_-]{43})$", token)
        if not m:
            return False
        expires_ms, sig = m.group(1), m.group(2)
        if time.time() * 1000 >= int(expires_ms):
            return False
        payload = json.dumps(
            [expires_ms, *(params.get(k, "") for k in fields)], separators=(",", ":")
        )
        expected = base64.urlsafe_b64encode(
            hmac.new(self._form_key, payload.encode("utf-8"), hashlib.sha256).digest()
        ).rstrip(b"=").decode("ascii")
        return _safe_equal(sig, expected)

    def _prune_unpaired_clients(self, data: dict[str, Any], keep_client_id: str | None = None) -> None:
        clients = data.get("clients", {})
        stale = [
            cid
            for cid, c in clients.items()
            if not c.get("paired") and cid != keep_client_id
        ]
        for cid in stale:
            clients.pop(cid, None)

    def arm(self, *, label: str | None = None, manual: bool = False) -> dict[str, Any]:
        """Open a 5-minute pairing window for a new Gemini client without touching existing ones."""
        with self._lock:
            data = self._load()
            self._prune_unpaired_clients(data)
            pin = generate_grouped_pin()
            normalized = normalize_pin(pin)
            assert normalized is not None
            existing_count = sum(1 for c in data["clients"].values() if c.get("paired"))
            resolved_label = (label or "").strip() or f"gemini-{existing_count + 1}"
            now = time.time()
            pair_entry: dict[str, Any] = {
                "pin_hash": _sha256_b64(normalized),
                "until": now + PAIRING_TTL_SECONDS,
                "tries": 0,
                "label": resolved_label,
                "client_id": None,
            }
            if manual:
                client_id = _opaque()
                client_secret = _opaque()
                data["clients"][client_id] = {
                    "id": client_id,
                    "label": resolved_label,
                    "secret_hash": _sha256_b64(client_secret),
                    "auth_method": "client_secret_basic",
                    "manual": True,
                    "redirects": [],
                    "paired": False,
                    "created_at": now,
                    "code": None,
                    "tokens": None,
                }
                pair_entry["client_id"] = client_id
                data["pending_pair"] = pair_entry
                self._save(data)
                return {
                    "pin": pin,
                    "label": resolved_label,
                    "expires_in": PAIRING_TTL_SECONDS,
                    "client_id": client_id,
                    "client_secret": client_secret,
                }

            data["pending_pair"] = pair_entry
            self._save(data)
            return {
                "pin": pin,
                "label": resolved_label,
                "expires_in": PAIRING_TTL_SECONDS,
            }

    def is_pairing_active(self) -> bool:
        """Return True if a pairing window is currently open and not locked."""
        with self._lock:
            data = self._load()
            pair = data.get("pending_pair")
            if not isinstance(pair, dict):
                return False
            return (
                time.time() < float(pair.get("until", 0))
                and int(pair.get("tries", 0)) < MAX_PIN_TRIES
            )

    def disarm(self) -> bool:
        """Close any active pairing window immediately and prune unpaired clients."""
        with self._lock:
            data = self._load()
            if data.get("pending_pair") is None:
                return False
            data["pending_pair"] = None
            self._prune_unpaired_clients(data)
            self._save(data)
            return True

    def register(self, *, redirects: list[str], auth_method: str) -> dict[str, Any]:
        """Dynamic Client Registration during an active pairing window."""
        with self._lock:
            data = self._load()
            pair = data.get("pending_pair")
            now = time.time()
            if (
                not pair
                or now >= pair.get("until", 0)
                or pair.get("client_id") is not None
                or not isinstance(redirects, list)
                or not (1 <= len(redirects) <= 10)
                or len(set(redirects)) != len(redirects)
                or not all(isinstance(r, str) and self._accept_redirect(r) for r in redirects)
                or auth_method not in SUPPORTED_AUTH_METHODS
            ):
                raise OAuthError("request denied")

            client_id = _opaque()
            client_secret = "" if auth_method == "none" else _opaque()
            data["clients"][client_id] = {
                "id": client_id,
                "label": pair.get("label") or f"client-{len(data['clients']) + 1}",
                "secret_hash": _sha256_b64(client_secret),
                "auth_method": auth_method,
                "manual": False,
                "redirects": list(redirects),
                "paired": False,
                "created_at": now,
                "code": None,
                "tokens": None,
            }
            pair["client_id"] = client_id
            self._save(data)
            return {
                "client_id": client_id,
                "client_secret": client_secret,
                "auth_method": auth_method,
            }

    def inspect_authorization(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str,
        state: str,
        resource: str | None,
    ) -> dict[str, bool]:
        with self._lock:
            data = self._load()
            pair = data.get("pending_pair")
            now = time.time()
            client = data["clients"].get(client_id) if isinstance(client_id, str) else None
            redirects = (client or {}).get("redirects", [])
            callback_ok = bool(
                client
                and (
                    redirect_uri in redirects
                    or (
                        client.get("manual")
                        and len(redirects) == 0
                        and self._accept_redirect(redirect_uri)
                    )
                )
            )
            effective_resource = resource or self._resource
            return {
                "windowActive": bool(
                    pair and now < pair.get("until", 0) and pair.get("tries", 0) < MAX_PIN_TRIES
                ),
                "clientMatches": bool(client and pair and pair.get("client_id") == client_id),
                "callbackMatches": callback_ok,
                "pkceShape": bool(
                    code_challenge_method == "S256" and SAFE_TOKEN_RE.match(code_challenge or "")
                ),
                "resourceMatches": effective_resource == self._resource,
                "stateValid": bool(STATE_RE.match(state or "")),
            }

    def authorize(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str,
        state: str,
        resource: str | None,
        pin: str,
    ) -> str:
        """Validate human pairing PIN and PKCE request, returning a short-lived auth code."""
        with self._lock:
            data = self._load()
            pair = data.get("pending_pair")
            now = time.time()
            effective_resource = resource or self._resource
            if (
                not pair
                or now >= pair.get("until", 0)
                or pair.get("tries", 0) >= MAX_PIN_TRIES
                or pair.get("client_id") != client_id
                or code_challenge_method != "S256"
                or not SAFE_TOKEN_RE.match(code_challenge or "")
                or effective_resource != self._resource
                or not STATE_RE.match(state or "")
            ):
                raise OAuthError("request denied")

            client = data["clients"].get(client_id)
            if not client:
                raise OAuthError("request denied")

            redirects = client.get("redirects", [])
            allowed = redirect_uri in redirects or (
                client.get("manual")
                and len(redirects) == 0
                and self._accept_redirect(redirect_uri)
            )
            if not allowed:
                raise OAuthError("request denied")

            normalized_pin = normalize_pin(pin)
            pin_hash = _sha256_b64(normalized_pin) if normalized_pin else ""
            if not normalized_pin or not _safe_equal(pair["pin_hash"], pin_hash):
                pair["tries"] = int(pair.get("tries", 0)) + 1
                self._save(data)
                raise OAuthError("invalid pairing code")

            if client.get("manual") and len(redirects) == 0:
                client["redirects"] = [redirect_uri]

            code = _opaque()
            client["code"] = {
                "hash": _sha256_b64(code),
                "challenge": code_challenge,
                "redirect": redirect_uri,
                "until": now + AUTH_CODE_TTL_SECONDS,
            }
            client["paired"] = True
            data["pending_pair"] = None
            self._save(data)
            return code

    def _authenticate_client(
        self,
        client: dict[str, Any] | None,
        client_secret: str,
        auth_method: str | None,
    ) -> bool:
        if not client:
            return False
        expected_method = client.get("auth_method")
        if auth_method is not None and auth_method != expected_method:
            if not (
                client.get("manual")
                and auth_method in {"client_secret_basic", "client_secret_post"}
            ):
                return False
        return _safe_equal(client.get("secret_hash", ""), _sha256_b64(client_secret or ""))

    def _issue_tokens(self, client: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
        access = _opaque()
        refresh = _opaque()
        now = time.time()
        client["tokens"] = {
            "access_hash": _sha256_b64(access),
            "access_until": now + ACCESS_TOKEN_TTL_SECONDS,
            "refresh_hash": _sha256_b64(refresh),
            "refresh_until": now + REFRESH_TOKEN_TTL_SECONDS,
        }
        client["last_token_at"] = now
        self._save(data)
        return {
            "token_type": "Bearer",
            "access_token": access,
            "refresh_token": refresh,
            "expires_in": ACCESS_TOKEN_TTL_SECONDS,
            "scope": "mcp",
        }

    def exchange(
        self,
        *,
        client_id: str,
        client_secret: str,
        auth_method: str | None,
        code: str,
        code_verifier: str,
        redirect_uri: str,
        resource: str | None,
    ) -> dict[str, Any]:
        with self._lock:
            data = self._load()
            client = data["clients"].get(client_id)
            if not self._authenticate_client(client, client_secret, auth_method):
                raise OAuthError("request denied")
            assert client is not None
            code_obj = client.get("code")
            now = time.time()
            effective_resource = resource or self._resource
            if (
                not code_obj
                or not SAFE_TOKEN_RE.match(code or "")
                or not _safe_equal(code_obj["hash"], _sha256_b64(code))
                or now >= code_obj.get("until", 0)
                or redirect_uri != code_obj.get("redirect")
                or effective_resource != self._resource
                or not isinstance(code_verifier, str)
                or not PKCE_VERIFIER_RE.match(code_verifier)
                or not _safe_equal(code_obj["challenge"], _sha256_b64(code_verifier))
            ):
                raise OAuthError("request denied")
            client["code"] = None
            return self._issue_tokens(client, data)

    def refresh(
        self,
        *,
        client_id: str,
        client_secret: str,
        auth_method: str | None,
        refresh_token: str,
        resource: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            data = self._load()
            client = data["clients"].get(client_id)
            if not self._authenticate_client(client, client_secret, auth_method):
                raise OAuthError("request denied")
            assert client is not None
            tokens = client.get("tokens")
            now = time.time()
            if (
                not tokens
                or now >= tokens.get("refresh_until", 0)
                or not SAFE_TOKEN_RE.match(refresh_token or "")
                or not _safe_equal(tokens["refresh_hash"], _sha256_b64(refresh_token))
                or (resource and resource != self._resource)
            ):
                raise OAuthError("request denied")
            return self._issue_tokens(client, data)

    def verify_access_token(self, token: str) -> dict[str, str] | None:
        if not SAFE_TOKEN_RE.match(token or ""):
            return None
        token_hash = _sha256_b64(token)
        now = time.time()
        with self._lock:
            data = self._load()
            for client in data["clients"].values():
                if not client.get("paired"):
                    continue
                tokens = client.get("tokens")
                if (
                    tokens
                    and now < tokens.get("access_until", 0)
                    and _safe_equal(tokens["access_hash"], token_hash)
                ):
                    return {
                        "client_id": client["id"],
                        "label": client.get("label") or client["id"][:8],
                    }
        return None

    def list_clients(self) -> list[dict[str, Any]]:
        with self._lock:
            data = self._load()
            now = time.time()
            result: list[dict[str, Any]] = []
            for client in data["clients"].values():
                if not client.get("paired"):
                    continue
                tokens = client.get("tokens") or {}
                result.append(
                    {
                        "client_id": client["id"],
                        "label": client.get("label") or client["id"][:8],
                        "auth_method": client.get("auth_method"),
                        "access_active": now < tokens.get("access_until", 0),
                        "refresh_active": now < tokens.get("refresh_until", 0),
                        "created_at": client.get("created_at", 0),
                    }
                )
            return result

    def has_paired_clients(self) -> bool:
        return len(self.list_clients()) > 0

    def revoke(self, target: str = "all") -> int:
        """Revoke one client (by full id, id prefix, or label) or all clients."""
        with self._lock:
            data = self._load()
            if target == "all":
                count = sum(1 for c in data["clients"].values() if c.get("paired"))
                data["clients"] = {}
                data["pending_pair"] = None
                self._save(data)
                return count
            matched_ids = [
                cid
                for cid, c in data["clients"].items()
                if cid == target or cid.startswith(target) or c.get("label") == target
            ]
            for cid in matched_ids:
                data["clients"].pop(cid, None)
            if matched_ids:
                self._save(data)
            return len(matched_ids)
