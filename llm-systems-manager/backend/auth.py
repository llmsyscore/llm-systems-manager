"""Dashboard authentication for the LLM Systems Manager.

Browser sessions are gated per [manager.auth].mode (required | disabled |
trusted_cidr). Agent (bearer) calls and a small infra allowlist are never
gated. Password hashing is stdlib scrypt (no extra dependency). Credentials
resolve from the UI-managed data/manager_auth.json first, then the TOML
[manager.auth] (installer provisioning). With neither, no admin exists until
admin_password.py creates one with a temporary password on the manager host;
a temporary password must be changed at first sign-in.

Wired into the Flask app by main via register_auth(app, ctx, ...). The
before_request gate, /login, /logout, and /api/admin/auth (GET/POST) all
live here. Shared cross-module deps come from `app_context.Context`;
module-specific deps (the brand palette, TOML rewrite path, agent-token
resolvers) stay as kwargs. Both are copied into module-level globals at
registration so the hot path doesn't pay an attribute lookup per request.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac as _hmac
import html
import json
import logging
import os
import posixpath
import re
import secrets
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, NamedTuple, Optional

from flask import g, jsonify, redirect, request as flask_request, session
from flask.sessions import SecureCookieSessionInterface

from durable_io import keep_damaged, write_durable  # type: ignore[import-not-found]  # sibling — leaf module

log = logging.getLogger("llm-systems-manager.auth")

__all__ = [
    "register_auth",
    "scrypt_hash",
    "scrypt_verify",
    "auth_runtime",
    "auth_write",
    "auth_credential",
    "auth_policy",
    "auth_mode",
    "effective_role",
    "admin_ip_ok",
    "write_toml_auth_mode",
    "DEFAULT_AUTH_USER",
    "uses_retired_password",
    "reset_command",
    "AUTH_OPEN_PATHS",
    "AUTH_MODES",
    "AUTH_RUNTIME_MODES",
]

# ── Public constants ──────────────────────────────────────────────────
DEFAULT_AUTH_USER = "llmadmin"

# Always reachable without a session: the agent bootstrap (no bearer yet),
# health, and the auth routes themselves. Other agent endpoints are exempted
# dynamically by their bearer token (see _auth_gate).
AUTH_OPEN_PATHS = frozenset({
    "/health", "/login", "/logout", "/api/agents/register", "/api/pki/ca",
    # PWA manifest + service worker (#522) — fetched without credentials.
    "/manifest.webmanifest", "/sw.js",
    # Alarm-engine web-push bridge (#538): self-gated on a bearer token, and
    # falls back to _require_admin when no token is configured.
    "/api/companion/push/notify",
})

# PWA app icons (#522) — matched post-normalization in _auth_gate.
_PWA_ICON_PREFIX = "/static/icons/"

# Agent certificate and status-poll routes — the only paths their gate exemptions admit.
_CERT_BUNDLE_PATH_RE = re.compile(r"/api/agents/[^/]+/cert-bundle")
_AGENT_STATUS_PATH_RE = re.compile(r"/api/agents/[^/]+/status")

# Runtime gate behaviours vs. the TOML policy value. "auto" is a policy-only
# value (not a runtime mode): it hands live control of the mode to the
# UI-managed data/manager_auth.json. Any other TOML value pins the mode and
# the JSON `mode` is ignored — so a manual TOML edit always wins (after a
# manager restart, since the TOML loads once at import).
AUTH_RUNTIME_MODES = ("required", "disabled", "trusted_cidr")
AUTH_MODES = AUTH_RUNTIME_MODES + ("auto",)  # values selectable in the UI / TOML

# Module-level path of the UI-managed JSON credentials/mode store. Set by
# register_auth() from the data_dir kwarg so tests can monkey-patch it to
# a tmp_path file without touching the live install.
MANAGER_AUTH_FILE: Optional[Path] = None

# ── Private module state (populated by register_auth) ─────────────────
_AUTH_WRITE_LOCK = threading.Lock()

# (file key, parsed document) of the last manager_auth.json read.
_AUTH_FILE_CACHE: "tuple[Optional[tuple], dict]" = (None, {})
_auth_file_warned: Optional[str] = None  # last read failure logged

_trusted_cidr_deny_last_log = 0.0  # throttle for the trusted_cidr deny diagnostic

# AE version cache used by the login page footer.
_AE_VERSION_CACHE: "dict[str, Any]" = {"version": "", "fetched_at": 0.0}
_AE_VERSION_LOCK = threading.Lock()
_AE_VERSION_TTL = 60.0   # seconds; AE version only changes when AE restarts

# Cross-module dependencies, set once by register_auth() and read by the
# gate / routes thereafter. Storing them as module-level globals (rather
# than walking a SimpleNamespace per request) keeps the auth gate hot
# path branch-free of attribute lookups.
_settings: Any = None
_manager_version: str = ""
_config_path: Optional[Path] = None
_agent_by_token: Callable[[str], Any] = lambda _t: None
_bearer_from_request: Callable[[], Optional[str]] = lambda: None
_admin_ip_allowed: Callable[[str], bool] = lambda _ip: False
_require_admin: Callable[[], Any] = lambda: None
_brand_palette: Callable[[], dict] = lambda: {}
_brand_logo_svg: Callable[[dict, int], str] = lambda _p, _s=66: ""
_agent_admin_allow: Callable[[], list] = lambda: []
_alarm_engine_url: Callable[[], str] = lambda: ""
_ae_session: Any = None


def _request_is_secure() -> bool:
    try:
        return bool(flask_request.is_secure)
    except RuntimeError:
        return False


class SchemeAwareSessionInterface(SecureCookieSessionInterface):
    """TLS requests use a separate `__Secure-`-prefixed session cookie carrying `Secure` and
    its own signing salt; plain-HTTP requests keep the configured cookie name, flags and salt."""

    @property
    def salt(self) -> str:  # type: ignore[override]
        return "cookie-session-tls" if _request_is_secure() else "cookie-session"

    def get_cookie_name(self, app) -> str:
        name = super().get_cookie_name(app)
        return f"__Secure-{name}" if _request_is_secure() else name

    def get_cookie_secure(self, app) -> bool:
        return bool(super().get_cookie_secure(app)) or _request_is_secure()

    def should_set_cookie(self, app, session) -> bool:
        """Never on the tool-origin listener; the parent's answer elsewhere."""
        if g.get("listener") == "tools":
            return False
        # An unmodified session from before a password change is not sent back to the browser.
        if not session.modified and not _checked_since_last_save() and not _password_stamp_current(session):
            return False
        return super().should_set_cookie(app, session)


# ── Password hashing ──────────────────────────────────────────────────
def scrypt_hash(password: str, salt: "bytes | None" = None) -> str:
    salt = salt or os.urandom(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt,
                        n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def scrypt_verify(password: str, stored: str) -> bool:
    try:
        algo, salt_b64, dk_b64 = stored.split("$")
        if algo != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        want = base64.b64decode(dk_b64)
        got = hashlib.scrypt(password.encode("utf-8"), salt=salt,
                             n=2 ** 14, r=8, p=1, dklen=len(want))
        return _hmac.compare_digest(got, want)
    except Exception:
        return False


# ── Credential / mode resolution ──────────────────────────────────────
def auth_runtime() -> dict:
    """UI-managed overrides in data/manager_auth.json (mode + credential).
    When present, each field overrides the [manager.auth] TOML defaults — so
    the admin tab can change auth without rewriting the operator's config.
    Parsed again only when the file on disk has changed; returns a copy."""
    global _AUTH_FILE_CACHE, _auth_file_warned
    if MANAGER_AUTH_FILE is None:
        return {}
    try:
        st = MANAGER_AUTH_FILE.stat()
        key = (str(MANAGER_AUTH_FILE), st.st_mtime_ns, st.st_size, st.st_ino)
        cached_key, doc = _AUTH_FILE_CACHE
        if key != cached_key:
            raw = MANAGER_AUTH_FILE.read_text()
            try:
                doc = json.loads(raw)
            except ValueError as e:
                log.warning("manager_auth.json unreadable: %s", e)
                doc = {}
            if not isinstance(doc, dict):
                doc = {}
            _AUTH_FILE_CACHE = (key, doc)
            _auth_file_warned = None
        return copy.deepcopy(doc)
    except FileNotFoundError:
        return {}
    except Exception as e:
        if str(e) != _auth_file_warned:
            _auth_file_warned = str(e)
            log.warning("manager_auth.json unreadable: %s", e)
        return {}


def auth_write(updates: dict) -> None:
    """Merge updates into data/manager_auth.json (0600), preserving other keys.
    Locked read-modify-write with a per-thread temp so concurrent admin saves
    can't lose updates or collide on the temp path."""
    if MANAGER_AUTH_FILE is None:
        raise RuntimeError("auth module not initialised (call register_auth first)")
    with _AUTH_WRITE_LOCK:
        cur = auth_runtime()
        cur.update(updates)
        cur["updated_at"] = datetime.now(timezone.utc).isoformat()
        keep_damaged(MANAGER_AUTH_FILE, log)
        write_durable(MANAGER_AUTH_FILE, json.dumps(cur))


def auth_credential() -> "tuple[str, str, bool]":
    """(username, password_hash, unset). UI-managed data/manager_auth.json
    wins (admin-tab edits always take effect); then the TOML [manager.auth]
    (installer provisioning); with neither the hash is "" and unset is True."""
    a = _settings.manager.auth
    rt = auth_runtime()
    if rt.get("password_hash"):
        return (rt.get("username") or a.username or DEFAULT_AUTH_USER), rt["password_hash"], False
    if (a.password_hash or "").strip():
        return (a.username or DEFAULT_AUTH_USER), a.password_hash.strip(), False
    return (a.username or DEFAULT_AUTH_USER), "", True


def uses_retired_password(password_hash: str) -> bool:
    """True when the hash is of the password older releases shipped for the first admin."""
    return scrypt_verify(DEFAULT_AUTH_USER, password_hash)


def reset_command() -> str:
    """The host command that gives the admin a temporary password."""
    if os.environ.get("LSM_CONTAINERIZED") == "1":
        return "docker compose exec manager python3 backend/admin_password.py reset"
    cfg = os.environ.get("LLM_SYSTEMS_CONFIG")
    env = f"LLM_SYSTEMS_CONFIG={cfg} " if cfg else ""
    return f"sudo {env}{sys.executable} {Path(__file__).with_name('admin_password.py')} reset"


def auth_policy() -> str:
    """The TOML [manager.auth].mode — 'auto' | one of AUTH_RUNTIME_MODES."""
    m = (_settings.manager.auth.mode or "required").strip().lower()
    return m if m in AUTH_MODES else "required"


def auth_mode() -> str:
    """Effective runtime gate mode. Under policy 'auto' the JSON wins (instant,
    UI-managed); otherwise the pinned TOML value wins."""
    policy = auth_policy()
    if policy == "auto":
        m = (auth_runtime().get("mode") or "required").strip().lower()
        return m if m in AUTH_RUNTIME_MODES else "required"
    return policy


# A gateway api_keys entry may be written "label=secret". Trailing "="
# padding on a bare base64 key is not a separator.
_GW_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$")



def _raw_gateway_api_keys() -> list:
    gw = getattr(_settings.manager, "gateway", None)
    return [str(k) for k in (getattr(gw, "api_keys", None) or []) if k]


def _split_gateway_key(raw: str) -> "tuple[Optional[str], str]":
    """(label, secret) for a 'label=secret' entry, else (None, raw)."""
    label, sep, secret = raw.partition("=")
    if sep and _GW_LABEL_RE.match(label) and secret.strip("="):
        return label, secret
    return None, raw


def gateway_key_entries() -> list:
    """[(label, secret)] for every configured key; unlabeled keys get key-N."""
    out = []
    for i, raw in enumerate(_raw_gateway_api_keys(), 1):
        label, secret = _split_gateway_key(raw)
        out.append((label or f"key-{i}", secret))
    return out


def _gateway_api_keys() -> list:
    """Bearer secrets only, with any 'label=' prefix stripped."""
    return [secret for _label, secret in gateway_key_entries()]


def gateway_key_label(token: "Optional[str]" = None) -> "Optional[str]":
    """Label of the configured key matching the presented bearer, else None."""
    tok = (token if token is not None else _bearer_from_request()) or ""
    if not tok:
        return None
    hit = None
    for label, secret in gateway_key_entries():
        if _hmac.compare_digest(secret.encode(), tok.encode()):
            hit = label
    return hit


def _gateway_key_ok() -> bool:
    """Constant-time bearer check against [manager.gateway].api_keys."""
    keys = _gateway_api_keys()
    tok = _bearer_from_request() or ""
    if not keys or not tok:
        return False
    ok = False
    for k in keys:
        if _hmac.compare_digest(k.encode(), tok.encode()):
            ok = True
    return ok


def _bypass_role() -> str:
    """Role assigned to login-bypassed sessions (trusted_cidr/disabled)."""
    r = (getattr(_settings.manager.auth, "bypass_role", "admin") or "admin").strip().lower()
    return r if r in ("admin", "operator") else "admin"


class SignIn(NamedTuple):
    """Who opened a connection: the user, their password stamp then, and the sign-in's own id."""
    user: str
    pw_at: str
    login: str


def sign_in() -> "Optional[SignIn]":
    """The sign-in that admitted this request, or None when none did."""
    pw_at = g.get("auth_pw_at")
    if pw_at is None or not g.get("auth_user"):
        return None
    return SignIn(g.auth_user, pw_at, g.get("auth_login") or "")


def password_stamp(user_rec: "dict | None") -> str:
    """Value a sign-in keeps to tell whether the user's password changed since."""
    return str((user_rec or {}).get("password_changed_at") or "")


def _store_saves() -> "int | None":
    """Writes made to the user store so far; None when it is not wired."""
    import manager_users  # lazy import
    return manager_users.STORE.saves if manager_users.STORE is not None else None


def _checked_since_last_save() -> bool:
    """True when the gate accepted this request's session and no user was saved since."""
    seen = g.get("auth_store_saves")
    return seen is not None and seen == _store_saves()


def _password_stamp_current(sess) -> bool:
    """False when the session's user changed or lost their password since it signed in."""
    import manager_users  # lazy import
    user = sess.get("user")
    if not user or manager_users.STORE is None:
        return True
    u = manager_users.STORE.get(user)
    return u is not None and password_stamp(u) == sess.get("pw_at")


def live_role(user: str, pw_at: "str | None", signed_in_role: "str | None") -> "tuple[Optional[str], bool]":
    """(role, valid) for a sign-in, re-derived from the user store. valid=False: the user is
    gone, disabled or awaiting a reset, or the password changed since the sign-in."""
    import manager_users  # lazy import
    if not user or manager_users.STORE is None:
        return (signed_in_role or "admin"), True
    u = manager_users.STORE.get(user)
    if not u or u.get("disabled") or u.get("reset_required") or password_stamp(u) != pw_at:
        return None, False
    return (u.get("role") or "operator"), True


def _live_role_for_session() -> "tuple[Optional[str], bool]":
    """live_role() for the request's session, so a disable, delete, role change or password
    reset takes effect on the next request."""
    return live_role(session.get("user") or "", session.get("pw_at"), session.get("role"))


def bypass_admitted_role() -> Optional[str]:
    """Role given to this request without a sign-in (disabled / trusted_cidr modes), else None."""
    mode = auth_mode()
    if mode == "disabled" or (mode == "trusted_cidr"
                              and _admin_ip_allowed(flask_request.remote_addr or "")):
        return _bypass_role()
    return None


def effective_role() -> Optional[str]:
    """Requester's role: gate-resolved g.auth_role if set, else resolved from the
    session / bypass mode. None when unauthenticated — so admin gates fail closed
    on agent/anon contexts the gate exempted early (e.g. /api/remote/* handlers).
    Session roles are re-derived from the store (disabled/deleted → None)."""
    r = getattr(g, "auth_role", None)
    if r is not None:
        return r
    r = bypass_admitted_role()
    if r is not None:
        return r
    if session.get("auth_ok") is True:
        role, valid = _live_role_for_session()
        return role if valid else None
    return None


def admin_ip_ok() -> bool:
    """True when the request's remote_addr is within the admin CIDR allowlist."""
    return bool(_admin_ip_allowed(flask_request.remote_addr or ""))


def write_toml_auth_mode(mode: str) -> None:
    """Saves [manager.auth].mode to the live TOML through the settings writer.
    Raises when there is no config file on disk."""
    if _config_path is None or not Path(_config_path).is_file():
        raise RuntimeError("no TOML config file on disk to update")
    import settings_toml_io  # type: ignore[import-not-found]  # deferred: needs the repo root on sys.path
    settings_toml_io.apply_patches({"manager.auth.mode": mode}, config_path=Path(_config_path))


def _operator_denied(path: str) -> bool:
    """True when an operator-role session must be blocked from `path`. Carve-outs
    (picker list, agent infra) are allowed; agent infra reaches the gate as
    open paths and never gets here, but list-by-provider is explicitly allowed."""
    if path in ("/api/agents/list-by-provider", "/api/agents/hosts"):
        return False
    if re.match(r"^/api/agents/[^/]+/system$", path):
        return False  # host page live sample
    if path == "/api/admin/telemetry" and flask_request.method == "GET":
        return False  # operators read the report switches; the route strips the payload
    if path.startswith("/api/admin/"):
        return True
    if path.startswith("/api/terminal/") or path.startswith("/api/lms/terminal/") \
            or path.startswith("/api/vllm/terminal/"):
        return True
    # Exact-or-slash so a future /api/agent-<x> route can't slip the deny set.
    if path == "/api/agents" or path.startswith("/api/agents/"):
        return True
    return False


def _agent_bearer_allowed(path: str, method: "str | None" = None) -> bool:
    """The complete set of endpoints an approved agent's machine token may reach,
    beyond /api/remote/*, /status, and /cert-bundle already allowed in the gate."""
    if path in ("/api/agents/heartbeat", "/api/agents/whoami",
                "/api/agent-tarball", "/api/metrics", "/api/history",
                "/api/manager/request-stats"):
        return True
    # Write-only: an agent records its own finished runs (#772) but must not
    # read or clear the ledger.
    if path == "/api/tools/runs":
        return method == "POST"
    # Write-only: an agent stores its own finished live-bench run (#879).
    if path == "/api/benchmark/live/store":
        return method == "POST"
    return path.startswith("/api/agents/") and path.endswith("/llama-state")


# ── Anonymous request budget (#1216) ─────────────────────────────────
_ANON_BUDGET_PATHS = frozenset({"/api/agents/register", "/login", "/api/pki/ca"})
_ANON_BUDGET_WINDOW_S = 60


def _anon_budget_limit() -> int:
    """[manager.security].anon_request_budget_per_min; 0 disables the budget."""
    try:
        return max(0, int(getattr(_settings.manager.security, "anon_request_budget_per_min", 600)))
    except (AttributeError, TypeError, ValueError):
        return 600


# Called once per rolled window that refused requests: (requests, refused, limit).
on_window_refused: "Optional[Callable[[int, int, int], None]]" = None


def _notify_window_refused(requests: int, refused: int, limit: int) -> None:
    hook = on_window_refused
    if hook is None:
        return
    try:
        hook(requests, refused, limit)
    except Exception as e:  # noqa: BLE001 — a reporting hook never breaks a request
        log.debug("flood hook failed: %s", e)


class _AnonBudget:
    """Fixed-window counter over the anonymous routes; logs once per window."""

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        self._now = now
        self._lock = threading.Lock()
        self._cell = int(now() // _ANON_BUDGET_WINDOW_S)
        self._count = 0
        self._refused = 0
        self._prev_count = 0
        self._prev_refused = 0

    def _roll(self, now: float) -> "tuple[int, int]":
        """Moves to the clock's current minute cell; returns (requests, refusals) of the cell left behind."""
        cell = int(now // _ANON_BUDGET_WINDOW_S)
        if cell == self._cell:
            return 0, 0
        count, refused = self._count + self._refused, self._refused
        # Only the cell right before this one counts as the last full minute.
        if cell == self._cell + 1:
            self._prev_count, self._prev_refused = count, refused
        else:
            self._prev_count, self._prev_refused = 0, 0
        self._cell, self._count, self._refused = cell, 0, 0
        return count, refused

    def stats(self) -> dict:
        """Requests and refusals on the open routes in the last full minute."""
        with self._lock:
            requests, summary = self._roll(self._now())
            out = {"anon_requests_per_min": self._prev_count,
                   "anon_refused_per_min": self._prev_refused}
        if summary:
            limit = _anon_budget_limit()
            log.warning("refused %d anonymous requests in the last minute (budget %d/min)",
                        summary, limit)
            _notify_window_refused(requests, summary, limit)
        return out

    def allow(self) -> bool:
        limit = _anon_budget_limit()
        if limit <= 0:
            return True
        first = False
        with self._lock:
            requests, summary = self._roll(self._now())
            if self._count < limit:
                self._count += 1
                allowed = True
            else:
                self._refused += 1
                first = self._refused == 1
                allowed = False
        if summary:
            log.warning("refused %d anonymous requests in the last minute (budget %d/min)",
                        summary, limit)
            _notify_window_refused(requests, summary, limit)
        if first:
            log.warning("anonymous request budget spent (budget %d/min) — refusing "
                        "registrations, status polls and logins until the window rolls", limit)
        return allowed


_ANON_BUDGET = _AnonBudget()


def anon_request_stats() -> dict:
    """{anon_requests_per_min, anon_refused_per_min} for the last full minute."""
    return _ANON_BUDGET.stats()


def _request_stats_view():
    return jsonify({"ok": True, **anon_request_stats()})


def _anon_budgeted(path: str) -> bool:
    """True for a budgeted path requested without a session or a known agent bearer."""
    if not (path in _ANON_BUDGET_PATHS or _AGENT_STATUS_PATH_RE.fullmatch(path) is not None
            or _CERT_BUNDLE_PATH_RE.fullmatch(path) is not None):
        return False
    if session.get("auth_ok") is True and _live_role_for_session()[1]:
        return False
    return not _agent_by_token(_bearer_from_request() or "")


def _anon_budget_refusal(path: str):
    g.anon_budget_refused = True
    headers = {"Retry-After": str(_ANON_BUDGET_WINDOW_S)}
    if _wants_json(path):
        return jsonify({"ok": False, "error": "too many requests; try again later"}), 429, headers
    return "Too many requests; try again later.\n", 429, {**headers, "Content-Type": "text/plain; charset=utf-8"}


# ── before_request gate ──────────────────────────────────────────────
def _wants_json(path: str) -> bool:
    return path.startswith(("/api/", "/proxy/", "/sdcpp", "/ws/"))


# Tool-origin hooks (#1213); the manager wires the real callables at import.
tool_origin = SimpleNamespace(
    listener_kind=lambda: "dashboard",
    enabled=lambda: False,
    tools_port=lambda: 0,
    exchange_ticket=lambda ticket: None,
    cookie_claims=lambda: None,
)
_TOOL_PATHS = frozenset({"/api/openclaw-ws-ticket", "/tools-ping"})
_TOOL_PREFIXES = ("/proxy/", "/sdcpp")
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _foreign_origin() -> bool:
    """True for an unsafe request whose Origin names another host:port than the request's own."""
    if flask_request.method in _SAFE_METHODS:
        return False
    origin = (flask_request.headers.get("Origin") or "").strip().lower()
    if not origin:
        return False
    if origin == "null":
        return True
    from urllib.parse import urlsplit
    return (urlsplit(origin).netloc or "") != (flask_request.host or "").lower()


def _tool_listener_gate():
    """Gate for requests on the tool-origin listener: tool routes only, tool cookie only."""
    path = flask_request.path or "/"
    if path == "/tools-ping":
        return None
    if not (path.startswith(_TOOL_PREFIXES) or path in _TOOL_PATHS):
        return jsonify({"ok": False, "error": "not found"}), 404
    ticket = flask_request.args.get("tool_ticket")
    if ticket is not None:
        resp = tool_origin.exchange_ticket(ticket)
        if resp is None:
            return jsonify({"ok": False, "error": "tool ticket invalid or expired"}), 403
        return resp
    g.auth_store_saves = _store_saves()
    claims = tool_origin.cookie_claims()
    if claims is None:
        return jsonify({"ok": False, "error": "tool sign-in required", "tool_auth_required": True}), 403
    g.auth_user, g.auth_role = claims
    if g.auth_role != "admin" and _operator_denied(path):
        return jsonify({"ok": False, "error": "operator role: forbidden", "role_denied": True}), 403
    return None


def _auth_gate():
    mode = auth_mode()
    path = flask_request.path or "/"
    g.listener = tool_origin.listener_kind()
    if g.listener == "tools":
        return _tool_listener_gate()
    if tool_origin.enabled() and path.startswith(_TOOL_PREFIXES):
        return jsonify({"ok": False, "error": f"tool pages are served on port {tool_origin.tools_port()}"}), 404
    if _anon_budgeted(path) and not _ANON_BUDGET.allow():
        return _anon_budget_refusal(path)
    # Always-open infra paths — never gated, never role-checked. The icon
    # prefix (#522) requires an ALREADY-normalized path: the gate and
    # Werkzeug's dispatcher disagree about "..", in both directions.
    if (path in AUTH_OPEN_PATHS or path.startswith("/api/remote/")
            or (path == posixpath.normpath(path)
                and path.startswith(_PWA_ICON_PREFIX))):
        return None
    if path.startswith("/api/gateway/") and _gateway_key_ok():
        return None
    if _CERT_BUNDLE_PATH_RE.fullmatch(path):
        return None
    if _AGENT_STATUS_PATH_RE.fullmatch(path):
        return None
    if _agent_by_token(_bearer_from_request() or ""):
        # Machine token: allow only its known infra + read endpoints; deny the
        # rest (operator/admin control — terminal, svcconfig, downloads, admin).
        if _agent_bearer_allowed(path, flask_request.method):
            return None
        return jsonify({"ok": False, "error": "forbidden for agent token",
                        "role_denied": True}), 403
    # Resolve admission + effective role for browser / bypass requests.
    role = bypass_admitted_role()
    via_session = False
    if role is None and session.get("auth_ok") is True:
        # Re-derive role from the store so a mid-session disable/delete/demote or
        # password reset applies now; an ended session falls to 401.
        saves = _store_saves()
        store_role, valid = _live_role_for_session()
        if not valid:
            session.clear()
            # Leaves the browser's cookie as it is.
            session.modified = False
        else:
            role = store_role or "admin"
            via_session = True
            g.auth_store_saves = saves
    if role is None:
        # Unauthenticated: same diagnostics + 401/redirect as before.
        if mode == "trusted_cidr":
            global _trusted_cidr_deny_last_log
            _now_deny = time.time()
            if _now_deny - _trusted_cidr_deny_last_log >= 30:
                _trusted_cidr_deny_last_log = _now_deny
                log.info("trusted_cidr: login required — remote_addr=%r not in admin_cidrs=%s",
                         flask_request.remote_addr, _agent_admin_allow())
        if _wants_json(path):
            g.auth_refused = True
            return jsonify({"ok": False, "error": "authentication required",
                            "auth_required": True}), 401
        # Allowlisted pages (the companion) keep their destination through
        # the login round-trip instead of landing on the desktop dashboard.
        nxt = safe_next(path)
        return redirect(f"/login?next={nxt}" if nxt else "/login")
    if via_session and _session_must_change():
        if path not in _PW_CHANGE_ALLOWED_PATHS:
            if _wants_json(path):
                return jsonify({"ok": False, "error": "password change required",
                                "password_change_required": True}), 403
            nxt = safe_next(path)
            return redirect(f"/login?next={nxt}" if nxt else "/login")
    g.auth_role = role
    g.auth_user = session.get("user")
    g.auth_pw_at = (session.get("pw_at") or "") if via_session else None
    g.auth_login = session.get("login")
    if _foreign_origin():
        return jsonify({"ok": False, "error": "cross-origin request refused"}), 403
    if role != "admin" and _operator_denied(path):
        if _wants_json(path):
            return jsonify({"ok": False, "error": "operator role: forbidden",
                            "role_denied": True}), 403
        return redirect("/")  # browser nav to an admin-only page → bounce home
    return None


# ── Login page (AE version cache + renderer + needed-here predicate) ─
def _ae_version_cached() -> str:
    """Return the AE's `__version__` as advertised by /health, cached for
    _AE_VERSION_TTL seconds so login renders don't hammer the AE. Empty
    string when AE is unreachable or the field is absent — callers render
    conditionally on truthiness rather than showing a placeholder.

    Two non-obvious bits:

    1. The TTL guard is gated on `fetched_at` ONLY, not on the cached
       value being truthy. If it required truthiness, a sustained AE
       outage (cached value = "") would defeat the rate limiter and
       every login render would block on a fresh 1.5s probe. Stamping
       fetched_at on the failure path is the deliberate negative-cache
       that protects /login from a downed-AE storm; the cost is up to
       TTL seconds of stale "" after AE recovery before the next probe
       reflects it.

    2. The lock is non-blocking: when TTL has expired and another worker
       is already probing, fresh callers return the stale cache instead
       of queueing on a 1.5s HTTP call. Login pages render fast under
       a stampede; only one thread eats the probe latency."""
    now = time.time()
    last = float(_AE_VERSION_CACHE.get("fetched_at") or 0.0)
    if now - last < _AE_VERSION_TTL and last > 0.0:
        return str(_AE_VERSION_CACHE.get("version") or "")
    if not _AE_VERSION_LOCK.acquire(blocking=False):
        # Another worker is refreshing; return whatever's cached (possibly
        # stale or empty — both are acceptable for this UI surface).
        return str(_AE_VERSION_CACHE.get("version") or "")
    try:
        # Re-check inside lock — another worker may have just refreshed
        # between our outer TTL check and our lock acquisition.
        last = float(_AE_VERSION_CACHE.get("fetched_at") or 0.0)
        if now - last < _AE_VERSION_TTL and last > 0.0:
            return str(_AE_VERSION_CACHE.get("version") or "")
        ae_url = _alarm_engine_url() or ""
        if not ae_url:
            _AE_VERSION_CACHE["fetched_at"] = time.time()
            _AE_VERSION_CACHE["version"] = ""
            return ""
        try:
            r = _ae_session.get(ae_url.rstrip("/") + "/health", timeout=1.5)
            v = (r.json() or {}).get("version") if r.ok else ""
        except Exception:
            v = ""
        _AE_VERSION_CACHE["version"] = v or ""
        _AE_VERSION_CACHE["fetched_at"] = time.time()
        return v or ""
    finally:
        _AE_VERSION_LOCK.release()


def _render_login(error: str = "", change_next: "str | None" = None) -> str:
    """Login form, or the mandatory change-password form when change_next is set."""
    p = _brand_palette()
    logo = _brand_logo_svg(p)
    # AE half elided rather than blank on outage — a transient outage
    # shouldn't surface as a missing-version UI artifact. The two-column
    # grid keeps labels and version strings aligned; white-space:nowrap on
    # the value column prevents hyphenated version strings (e.g. -11) from
    # wrapping mid-token at narrow widths.
    mgr_v = html.escape(_manager_version)
    ae_v  = html.escape(_ae_version_cached())
    rows = [f'<span class="lbl">Manager</span><span class="val">{mgr_v}</span>']
    if ae_v:
        rows.append(f'<span class="lbl">Alarm Engine</span><span class="val">{ae_v}</span>')
    versions_html = f'<div class="versions">{"".join(rows)}</div>'
    accent, btn_text, glow, grad = p["accent"], p["btn_text"], p["glow"], p["grad_top"]
    if change_next is not None:
        import manager_users  # lazy: avoids an import cycle (manager_users imports auth)
        form_html = _CHANGE_FORM_HTML.format_map({
            "next_path": html.escape(change_next), "user": html.escape(session.get("user") or DEFAULT_AUTH_USER),
            "min_len": manager_users.MIN_PASSWORD})
    else:
        form_html = _LOGIN_FORM_HTML.format_map({
            "err_html": (f'<div class="err">{error}</div>' if error else "") + _setup_note()})
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LLM Systems Manager</title>
<link rel="icon" type="image/png" href="/static/icons/icon-192.png">
<style>
  :root {{ --ac:{accent}; --glow:{glow}; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
         background: radial-gradient(1100px 560px at 50% -12%, {grad} 0%, #0c0f13 58%);
         color:#e7edf3; font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }}
  .wrap {{ width:min(420px, 92vw); padding:0 16px; text-align:center; }}
  .brand {{ display:flex; flex-direction:column; align-items:center; gap:16px; margin-bottom:30px; }}
  .logo {{ filter: drop-shadow(0 6px 18px rgba(var(--glow),.35)); line-height:0; }}
  .appname {{ margin:0; font-size:2.15rem; font-weight:750; letter-spacing:.2px; line-height:1.1; }}
  .appname .accent {{ color: var(--ac); }}
  .tagline {{ margin:9px 0 0; font-size:.74rem; letter-spacing:.22em; text-transform:uppercase; color:#7b8a99; }}
  .card {{ background:#11161c; border:1px solid #232c36; border-radius:14px;
          padding:24px 26px; box-shadow:0 24px 60px rgba(0,0,0,.55); text-align:left; }}
  label {{ display:block; font-size:.7rem; text-transform:uppercase; letter-spacing:.1em;
           color:#8b98a8; margin:0 0 6px; }}
  input {{ width:100%; padding:12px 13px; margin:0 0 16px; background:#0b0e12; color:#e7edf3;
           border:1px solid #2a333d; border-radius:9px; font-size:.95rem; outline:none;
           transition:border-color .15s, box-shadow .15s; }}
  input:focus {{ border-color: var(--ac); box-shadow:0 0 0 3px rgba(var(--glow),.25); }}
  button {{ width:100%; padding:12px; margin-top:4px; background: var(--ac); color:{btn_text};
            border:0; border-radius:9px; font-size:.98rem; font-weight:650; cursor:pointer;
            transition:filter .15s; }}
  button:hover {{ filter:brightness(1.08); }}
  .err {{ background:#3a1f24; border:1px solid #7a3540; color:#f3b0b8; padding:9px 11px;
          border-radius:8px; font-size:.82rem; margin-bottom:16px; }}
  .err[hidden] {{ display:none; }}
  .note {{ color:#8b98a8; font-size:.84rem; line-height:1.45; margin:0 0 16px; }}
  .note b {{ color:#e7edf3; }}
  .versions {{ margin:20px auto 0; width:max-content;
               display:grid; grid-template-columns:auto auto; column-gap:14px; row-gap:3px;
               font-family: ui-monospace, "SF Mono", "Cascadia Mono", Consolas, monospace;
               font-variant-numeric: tabular-nums; }}
  .versions .lbl {{ color:#4a5563; text-align:right; text-transform:uppercase;
                    font-size:.6rem; letter-spacing:.14em; align-self:center;
                    white-space:nowrap; }}
  .versions .val {{ color:#6b7785; font-size:.72rem; letter-spacing:.02em;
                    align-self:center; white-space:nowrap; }}
</style></head><body>
  <div class="wrap">
    <div class="brand">
      <span class="logo">{logo}</span>
      <div>
        <h1 class="appname">LLM Systems <span class="accent">Manager</span></h1>
        <div class="tagline">Observability &amp; Control</div>
      </div>
    </div>
    {form_html}
    {versions_html}
  </div>
</body></html>"""


_LOGIN_FORM_HTML = """<form class="card" method="POST" action="/login">
      {err_html}
      <label for="lf-user">Username</label>
      <input id="lf-user" name="username" type="text" autocomplete="username" required autofocus>
      <label for="lf-pass">Password</label>
      <input id="lf-pass" name="password" type="password" autocomplete="current-password" required>
      <button type="submit">Log&nbsp;in</button>
    </form>"""

_CHANGE_FORM_HTML = """<form class="card" id="pwc" data-next="{next_path}">
      <div class="err" id="pwc-err" hidden></div>
      <div class="note">The <b>{user}</b> account has a temporary password. Set a new one to continue.</div>
      <label for="pwc-cur">Current password</label>
      <input id="pwc-cur" name="current_password" type="password" autocomplete="current-password" required autofocus>
      <label for="pwc-new">New password ({min_len}+ characters)</label>
      <input id="pwc-new" name="new_password" type="password" autocomplete="new-password" minlength="{min_len}" required>
      <label for="pwc-confirm">Confirm new password</label>
      <input id="pwc-confirm" name="confirm_password" type="password" autocomplete="new-password" minlength="{min_len}" required>
      <button type="submit">Set password &amp; continue</button>
    </form>
    <script>
    (function () {{
      var f = document.getElementById('pwc'), err = document.getElementById('pwc-err');
      function fail(m) {{ err.textContent = m; err.hidden = false; }}
      f.addEventListener('submit', function (ev) {{
        ev.preventDefault(); err.hidden = true;
        var cur = f.current_password.value, nw = f.new_password.value;
        if (nw !== f.confirm_password.value) return fail('New passwords do not match.');
        if (nw === cur) return fail('Choose a password different from the current one.');
        fetch('/api/account/password', {{ method: 'POST', credentials: 'same-origin',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ current_password: cur, new_password: nw }}) }})
        .then(function (r) {{ return r.json().catch(function () {{ return {{}}; }}).then(function (d) {{ return [r.ok, d]; }}); }})
        .then(function (x) {{
          if (x[0] && x[1].ok) {{ location.assign(f.dataset.next || '/'); return; }}
          fail(x[1].error || 'Password change failed.');
        }}).catch(function () {{ fail('Network error - try again.'); }});
      }});
    }})();
    </script>"""


def _login_page_needed() -> bool:
    """Whether the login form should actually be shown for THIS request. It
    shouldn't in `disabled` mode, nor for a `trusted_cidr` request from an
    allowed IP — in those cases the gate admits the request anyway, so a login
    page (e.g. reached via /login directly or after /logout) is a confusing
    dead-end. Only `required`, or `trusted_cidr` from an untrusted IP, needs it."""
    mode = auth_mode()
    if mode == "disabled":
        return False
    if mode == "trusted_cidr" and _admin_ip_allowed(flask_request.remote_addr or ""):
        return False
    return True


# A post-login redirect may only target one of these exact same-origin paths.
# safe_next returns the matched CONSTANT, never the request value, so the
# redirect target carries no request-derived data — no open redirect.
_ALLOWED_NEXT = ("/companion",)

# Paths a session still on a temporary password may reach.
_PW_CHANGE_ALLOWED_PATHS = frozenset({"/login", "/logout", "/api/account/password"})


def _session_must_change() -> bool:
    """True when the logged-in session's user still has a temporary password."""
    import manager_users  # lazy: avoids an import cycle (manager_users imports auth)
    store = manager_users.STORE
    u = store.get(session.get("user") or "") if store is not None else None
    return bool(u and u.get("must_change"))


def _setup_note() -> str:
    """Login-page note while no admin can sign in; the reset command shows to admin addresses only."""
    import manager_users  # lazy: avoids an import cycle (manager_users imports auth)
    if manager_users.STORE is None or not manager_users.STORE.needs_reset():
        return ""
    how = (f"run <code>{html.escape(reset_command())}</code> on the manager host"
           if _admin_ip_allowed(flask_request.remote_addr or "") else "reset it on the manager host")
    return f'<div class="note">The admin password is not set. To get a temporary one, {how}.</div>'


def safe_next(raw: "str | None") -> Optional[str]:
    """Return the allowlisted path equal to `raw`, else None."""
    return next((p for p in _ALLOWED_NEXT if raw == p), None)


# ── Route handlers ───────────────────────────────────────────────────
def _manager_login():
    if flask_request.method == "GET":
        # Carried through the POST in the session so the installed PWA
        # returns to /companion instead of the desktop dashboard.
        nxt = safe_next(flask_request.args.get("next"))
        signed_in = session.get("auth_ok") is True and _live_role_for_session()[1]
        # An ended session is not written to; the form's own ?next= still carries the page.
        if nxt and (signed_in or session.get("auth_ok") is not True):
            session["next_after_login"] = nxt
        # Don't strand the operator on a login page when this request wouldn't
        # be gated anyway (disabled / trusted-from-allowed-IP) — send them in.
        if not _login_page_needed():
            return redirect(nxt or "/")
        if signed_in and _session_must_change():
            return _render_login(change_next=nxt or "/")
        return _render_login()
    form = flask_request.form
    username = (form.get("username") or "").strip()
    pw = form.get("password") or ""
    import manager_users  # lazy: avoids an import cycle (manager_users imports auth)
    res = manager_users.authenticate(username, pw, flask_request.remote_addr or "")
    if res.get("ok"):
        session.permanent = True
        session["auth_ok"] = True
        session["user"] = res["username"]
        session["role"] = res["role"]
        session["pw_at"] = res["pw_at"]
        session["login"] = secrets.token_hex(8)
        log.info("manager login OK (user=%s role=%s) from %s",
                 res["username"], res["role"], flask_request.remote_addr)
        # Query arg (form action kept it) or the value stashed on the GET;
        # re-validated so the redirect target is always an allowlist constant.
        nxt = (safe_next(flask_request.args.get("next"))
               or safe_next(session.pop("next_after_login", None)))
        return redirect(nxt or "/")
    if res.get("locked"):
        log.warning("manager login LOCKED (user=%s) from %s", username, flask_request.remote_addr)
        return _render_login(error="Too many attempts. Try again later."), 429
    log.warning("manager login FAILED (user=%s) from %s", username, flask_request.remote_addr)
    return _render_login(error="Invalid username or password."), 401


def _manager_logout():
    # Read ?next= before clearing: an installed PWA logging out must come back
    # to /companion, not the desktop dashboard it has no way to leave.
    nxt = safe_next(flask_request.args.get("next"))
    session.clear()
    # Redirect to the app, not /login — the gate then decides. In required mode
    # that lands on the login form; in disabled / trusted_cidr it admits the
    # request (so "Log out" doesn't dump the operator onto a dead-end prompt).
    return redirect(nxt or "/")


def _admin_auth_get():
    deny = _require_admin()
    if deny is not None:
        return deny
    policy = auth_policy()
    # is_default: an enabled admin still has a temporary password or needs a new one.
    import manager_users
    first_admin = auth_credential()[0]
    is_default = bool(manager_users.STORE is not None and manager_users.STORE.password_pending())
    return jsonify({"ok": True, "mode": auth_mode(), "policy": policy,
                    "instant": policy == "auto", "is_default": is_default,
                    "default_user": first_admin,
                    "modes": list(AUTH_MODES), "current_user": session.get("user"),
                    "admin_cidrs": [str(c) for c in (_settings.manager.security.admin_cidrs or [])],
                    "bypass_role": _bypass_role()})


def _admin_auth_set():
    """Change the dashboard auth MODE from the admin tab.

    Credential management moved to the Users card / account menu (the
    manager_users store that /login authenticates against). This route is
    mode-only and no longer writes credentials — the old password write hit the
    legacy manager_auth.json that login no longer consults (#125 divergence)."""
    deny = _require_admin()
    if deny is not None:
        return deny
    body = flask_request.get_json(silent=True) or {}
    updates: dict = {}
    restart_required = False
    mode_changed = False
    requested_mode: Optional[str] = None
    if body.get("mode") is not None:
        requested_mode = str(body["mode"]).strip().lower()
        if requested_mode not in AUTH_MODES:
            return jsonify({"ok": False,
                            "error": f"invalid mode (use one of {', '.join(AUTH_MODES)})"}), 400
        policy = auth_policy()
        # Instant only when the policy hands control to the JSON and the chosen
        # value is an actual runtime mode. Selecting 'auto', or changing the mode
        # while the TOML is pinned, edits the TOML and needs a restart. No-op when
        # the value already matches (the UI always echoes the current mode).
        if policy == "auto" and requested_mode != "auto":
            if requested_mode != auth_mode():
                updates["mode"] = requested_mode
                mode_changed = True
        elif requested_mode != policy:
            try:
                write_toml_auth_mode(requested_mode)
            except Exception as e:
                log.warning("auth mode write failed: %s: %s", type(e).__name__, e)
                return jsonify({"ok": False,
                                "error": "could not write config file"}), 500
            restart_required = True
            mode_changed = True
    if not updates and not restart_required:
        return jsonify({"ok": False, "error": "nothing to update"}), 400
    if updates:
        auth_write(updates)
    if mode_changed:
        log.warning("manager auth mode set to '%s' (%s) via admin tab from %s",
                    requested_mode, "TOML/restart" if restart_required else "json/instant",
                    flask_request.remote_addr)
    return jsonify({"ok": True, "mode": auth_mode(), "policy": auth_policy(),
                    "restart_required": restart_required,
                    "restart_cmd": "sudo systemctl restart llm-systems-manager"})


# ── Public registration ──────────────────────────────────────────────
def register_auth(app, ctx, *,
                  config_path: "Path | str | None",
                  agent_by_token: Callable[[str], Any],
                  bearer_from_request: Callable[[], Optional[str]],
                  brand_palette: Callable[[], dict],
                  brand_logo_svg: Callable[[dict, int], str]) -> None:
    """Wire the auth gate + routes into `app`.

    Call once at startup after `ctx` is fully populated. The
    @before_request gate registers immediately; routes serve once
    Flask is running. Module-specific kwargs are the ones only auth
    reads (login-page brand assets, the TOML rewrite path for mode
    changes, and the two agent-token resolvers — all the cross-module
    shared deps come from `ctx`).
    """
    global MANAGER_AUTH_FILE
    global _settings, _manager_version, _config_path
    global _agent_by_token, _bearer_from_request, _admin_ip_allowed
    global _require_admin, _brand_palette, _brand_logo_svg
    global _agent_admin_allow, _ae_session, _alarm_engine_url

    MANAGER_AUTH_FILE = Path(ctx.data_dir) / "manager_auth.json"

    _settings = ctx.settings
    _manager_version = ctx.version
    _config_path = Path(config_path) if config_path is not None else None
    _agent_by_token = agent_by_token
    _bearer_from_request = bearer_from_request
    _admin_ip_allowed = ctx.admin_ip_allowed
    _require_admin = ctx.require_admin
    _brand_palette = brand_palette
    _brand_logo_svg = brand_logo_svg
    _agent_admin_allow = ctx.agent_admin_allow
    _ae_session = ctx.ae_session
    _alarm_engine_url = ctx.alarm_engine_url

    app.session_interface = SchemeAwareSessionInterface()
    app.before_request(_auth_gate)
    app.add_url_rule("/login", endpoint="manager_login",
                     view_func=_manager_login, methods=["GET", "POST"])
    app.add_url_rule("/logout", endpoint="manager_logout",
                     view_func=_manager_logout, methods=["GET", "POST"])
    app.add_url_rule("/api/admin/auth", endpoint="admin_auth_get",
                     view_func=_admin_auth_get, methods=["GET"])
    app.add_url_rule("/api/admin/auth", endpoint="admin_auth_set",
                     view_func=_admin_auth_set, methods=["POST"])
    app.add_url_rule("/api/manager/request-stats", endpoint="manager_request_stats",
                     view_func=_request_stats_view, methods=["GET"])
