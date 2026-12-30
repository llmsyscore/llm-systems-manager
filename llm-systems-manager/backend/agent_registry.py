"""Agent registry for the LLM Systems Manager.

Admin-managed self-registration + bearer-token approval. Owns:
- data/agents.json (read/write under threading locks; mtime-cached by-token index)
- /api/agents/* routes (register, status, whoami, heartbeat, approve, disable,
  delete, role-primary, llama-state, llama-pool, cert-bundle, stream-token,
  collection, global, the agents-list GET)
- /api/admin/push-ca-to-agents (force-rotate every approved agent's TLS bundle)
- Heartbeat ack assembly: manager_https_url, ingest_token, alarm_engine_url,
  proxy flags, primary-llama signal, the conditional TLS bundle issuance.
- TLS bundle issuance (_maybe_issue_tls_bundle) — sits in the heartbeat hot path,
  uses the manager's internal CA via the _pki module to sign per-agent leaf certs.
- Agent dialing helpers consumed by terminal / proxies / openclaw in PRs M3-M5:
  agent_callback_urls, agent_tls_kwargs, agent_request (multi-fallback dialer),
  primary_agent, pick_agent (round-robin), browser_reachable_bind_url,
  is_local_bind_url, agent_liveness, approved_agent_caps.

Wired into the Flask app by main via register_routes(app); deps populated
via set_deps(ctx, ...). Shared cross-module deps (settings, data_dir,
version, require_admin, admin_ip_allowed, agent_admin_allow, alarm_engine_url,
manager_secret, ae_session) come from `app_context.Context`; module-specific
deps (heartbeat-ack helpers, llama wake/idle controls, infra-version cache,
PKI loader) stay as explicit kwargs. Main retains ownership of the brand
palette, manager TLS / AE TLS cert issuance, and the _pki lazy-loader
itself — agent_registry calls into main for those through ctx + kwargs,
the same pattern auth.py uses.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import re as _re
import hmac as _hmac
import json
import logging
import os
import secrets as _secrets
import subprocess
import threading
import time
import uuid as _uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Optional

import requests
import urllib.parse
from flask import Response, jsonify, request as flask_request

import provider_state  # type: ignore[import-not-found]  # sibling — leaf module, no cycle
import providers  # type: ignore[import-not-found]  # sibling — leaf package, no cycle
import tls_roles  # type: ignore[import-not-found]  # sibling — leaf module, no cycle
from durable_io import set_aside, write_durable  # type: ignore[import-not-found]  # sibling — leaf module
from _best_effort import best_effort  # type: ignore[import-not-found]  # sibling

log = logging.getLogger("llm-systems-manager.agent_registry")

__all__ = [
    "register_routes",
    "set_deps",
    "load_agents",
    "save_agents",
    "agent_by_token",
    "bearer_from_request",
    "browser_reachable_bind_url",
    "is_local_bind_url",
    "agent_callback_urls",
    "note_dial_result",
    "note_dial_error",
    "agent_tls_kwargs",
    "agent_http",
    "agent_role_locked",
    "plain_http_refusal",
    "role_warnings",
    "agent_request",
    "primary_agent",
    "pick_agent",
    "pinned_agent",
    "resolve_agent_by_id",
    "default_agent_id_for",
    "agent_liveness",
    "agent_host_keys",
    "colocated_infra",
    "approved_agent_caps",
    "issue_stream_token",
    "issue_handoff_token",
    "handoff_key",
    "ingest_token_for_agent",
    "AGENTS_FILE",
]

# ── Module-level state ───────────────────────────────────────────────
# Path is set by set_deps(); the constant name is exported so test fixtures
# can monkey-patch it to a tmp_path file, mirroring the auth module pattern.
AGENTS_FILE: Optional[Path] = None

_agents_lock = threading.Lock()
# RLock so load_agents() can call save_agents() (which re-acquires this lock)
# from inside its own critical section during the v2 schema migration.
_agents_cache_lock = threading.RLock()
_agents_cache: "dict[str, Any]" = {"mtime": 0.0, "data": None, "by_token": {}}
# Serializes save_agents' tmp-write+rename across all callers.
_save_io_lock = threading.Lock()

# Public aliases: main keeps a few admin routes that mutate agents.json
# (llama-pins, post-restart auto-promotion) and need to coordinate with
# the same lock + reference the cert-format invariant. Exporting them as
# public symbols keeps those callsites readable without reaching into
# underscore-prefixed module privates.
agents_lock = _agents_lock

# Per-provider round-robin cursors for pool pickers, one shared lock.
_pool_rr_lock = threading.Lock()
_pool_rr_index: "dict[str, int]" = {}

# Bound the manager->agent dial so an unreachable/slow callback URL fails fast
# instead of pinning a Cheroot worker thread for the full read timeout (xN
# callback URLs tried serially). Connect is capped at this; the caller's read
# timeout is preserved for slow-but-alive operations.
_AGENT_CONNECT_TIMEOUT_S = 4.0

# agent_id -> last callback base that connected; dialed first next time.
_dial_pref_lock = threading.Lock()
_dial_pref: "dict[str, str]" = {}

# Throttle agents.json disk writes on the heartbeat hot path. The in-memory
# registry cache is mutated in place every beat (liveness reads stay fresh);
# the file is flushed on a material change or at most once per this interval.
_HB_FLUSH_MIN_INTERVAL_S = 30.0
_hb_last_flush_at = 0.0

# Both blank and the "REPLACE_ME" placeholder mean "ingest is open" on the AE
# side (api/auth.py:_UNSET) — normalize to blank here so agents don't carry
# a meaningless bearer over the wire when the operator hasn't filled it in.
_INGEST_TOKEN_UNSET = {"", "REPLACE_ME"}

# The "issued before this timestamp → reissue" invariant lives on the
# _pki module itself (AKI_FIX_TS) because three different issuers consult
# it: agent_registry (here), the manager's HTTPS server cert in main, and
# the AE TLS cert in main. Centralizing the constant in _pki keeps the
# three issuers reading from one source of truth.

# ── Cross-module deps (populated by set_deps) ────────────────────────
_deps = SimpleNamespace(
    settings=None,                # config.unified_config.settings singleton
    data_dir=None,                # Path
    version="",                   # manager __version__ string
    require_admin=lambda: None,   # admin-gate callable (returns Response or None)
    admin_ip_allowed=lambda _ip: False,
    agent_admin_allow=lambda: [],
    alarm_engine_url=lambda: "",  # getter; URL may auto-upgrade after registration
    request_host_no_port=lambda: "",
    rewrite_loopback_host=lambda url, host: url,
    manager_public_hosts=lambda: [],  # operator public hosts for cert/AE-URL

    set_llama_awake=lambda _b: None,
    get_interval=lambda: 0,
    manager_secret=lambda: b"",
    latest_agent_version=lambda: None,
    refresh_infra_versions=lambda: None,
    infra_version_get=lambda _k: None,
    hostname="",
    loopback_hosts=frozenset(),
    pki_ensure_ca=lambda: (None, None, None),
)


# ── Public API: agents.json read/write ──────────────────────────────
def _migrate_agents_schema(data: dict) -> bool:
    """In-place schema migration. Returns True if anything changed.
    v2: copy global.primary_<p>_id → global.default_<p>_id (additive alias);
    legacy keys stay so old code keeps working. Idempotent."""
    changed = False
    if data.get("schema_version") != 2:
        data["schema_version"] = 2
        changed = True
    g = data.setdefault("global", {})
    for name in providers.names():
        prim_key = f"primary_{name}_id"
        def_key = f"default_{name}_id"
        if g.get(prim_key) and not g.get(def_key):
            g[def_key] = g[prim_key]
            changed = True
    return changed


def _reconcile_agent_refs(data: dict) -> bool:
    """Prune global references to agent ids absent from agents{}: primary/
    default ids, host_agent_id, pool entries, model pins, autopilot
    placements. Tolerates hand-edited/corrupt value shapes. True if changed."""
    agents = data.get("agents")
    glob = data.get("global")
    if not isinstance(agents, dict) or not isinstance(glob, dict):
        return False

    def _dangling(aid) -> bool:
        return isinstance(aid, str) and bool(aid) and aid not in agents

    changed = False
    for name in providers.names():
        for key in (f"primary_{name}_id", f"default_{name}_id"):
            aid = glob.get(key)
            if _dangling(aid):
                glob[key] = ""
                changed = True
                log.warning("registry reconcile: cleared %s (dangling agent %s)",
                            key, aid[:8])
        spec = providers.get(name)
        pin_key = spec.pin_dict_key if spec else None
        pins = glob.get(pin_key) if pin_key else None
        if isinstance(pins, dict):
            for model in [m for m, aid in pins.items() if _dangling(aid)]:
                dropped = pins.pop(model)
                changed = True
                log.warning("registry reconcile: dropped %s pin %s (dangling agent %s)",
                            pin_key, model, dropped[:8])
    for name in providers.pool_provider_names():
        pool_key = f"{name}_pool"
        pool = glob.get(pool_key)
        if not isinstance(pool, list):
            continue
        kept = [aid for aid in pool if isinstance(aid, str) and aid in agents]
        if len(kept) != len(pool):
            glob[pool_key] = kept
            changed = True
            log.warning("registry reconcile: removed %d dangling entr%s from %s",
                        len(pool) - len(kept),
                        "y" if len(pool) - len(kept) == 1 else "ies", pool_key)
    hid = glob.get("host_agent_id")
    if _dangling(hid):
        glob.pop("host_agent_id", None)
        changed = True
        log.warning("registry reconcile: cleared host_agent_id (dangling agent %s)",
                    hid[:8])
    # Autopilot entries pin via placement=<agent id> ("auto" = planner's pick);
    # a dangling pin resets to "auto" so the entry re-places instead of stalling.
    ap = glob.get("autopilot")
    entries = ap.get("entries") if isinstance(ap, dict) else None
    for e in (entries if isinstance(entries, list) else []):
        if not isinstance(e, dict):
            continue
        placement = e.get("placement")
        if placement != "auto" and _dangling(placement):
            e["placement"] = "auto"
            changed = True
            log.warning("registry reconcile: reset autopilot placement %s/%s "
                        "(dangling agent %s)",
                        e.get("model"), e.get("provider"), placement[:8])
    return changed


def load_agents() -> dict:
    if AGENTS_FILE is None:
        return {"agents": {}, "global": {"auth_disabled": False}, "schema_version": 2}
    try:
        mt = AGENTS_FILE.stat().st_mtime
    except OSError:
        # File missing — return the empty-state default each call. Not
        # cached because mtime is unobservable, and the empty-state case
        # is rare + cheap.
        return {"agents": {}, "global": {"auth_disabled": False}, "schema_version": 2}
    with _agents_cache_lock:
        if mt == _agents_cache["mtime"] and _agents_cache["data"] is not None:
            return _agents_cache["data"]
        try:
            data = json.loads(AGENTS_FILE.read_text())
        except FileNotFoundError:
            data = {"agents": {}, "global": {"auth_disabled": False}, "schema_version": 2}
        except Exception as e:
            data = _recover_unreadable_registry(e)
        # Apply v2 migration + dangling-reference reconcile in-place;
        # persist if anything changed.
        try:
            migrated = _migrate_agents_schema(data)
            reconciled = _reconcile_agent_refs(data)
            if migrated or reconciled:
                save_agents(data)
                try:
                    mt = AGENTS_FILE.stat().st_mtime
                except OSError:
                    pass
                if migrated:
                    log.info("agents.json migrated to schema_version=2")
        except Exception as e:
            log.warning("agents.json schema migration/reconcile failed: %s", e)
        _agents_cache["data"] = data
        _agents_cache["mtime"] = mt
        _agents_cache["by_token"] = {
            a["token"]: a
            for a in data.get("agents", {}).values()
            if a.get("token") and a.get("status") == "approved"
        }
        return data


def _registry_bak_path() -> Path:
    return AGENTS_FILE.with_name(AGENTS_FILE.name + ".bak")


def _read_registry(path: Path) -> dict:
    """Parses a registry file; raises when it is not a registry."""
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or not isinstance(data.get("agents"), dict):
        raise ValueError("not an agent registry")
    return data


def _keep_previous_registry() -> None:
    """Hard-links a readable registry file to agents.json.bak before a save."""
    bak = _registry_bak_path()
    tmp = bak.with_name(bak.name + ".tmp")
    try:
        _read_registry(AGENTS_FILE)
    except Exception:
        return
    try:
        tmp.unlink(missing_ok=True)
        os.link(AGENTS_FILE, tmp)
        os.replace(tmp, bak)
    except OSError:
        tmp.unlink(missing_ok=True)


def _recover_unreadable_registry(err: Exception) -> dict:
    """Sets a damaged registry file aside and loads the previous copy if it parses."""
    aside: "Path | None" = None
    try:
        aside = set_aside(AGENTS_FILE)
    except OSError:
        pass  # reported as None in the log lines below
    bak = _registry_bak_path()
    try:
        data = _read_registry(bak)
    except Exception as bak_err:
        log.error("agents.json unreadable (%s) and no usable previous copy (%s): "
                  "starting with an empty agent list; damaged file kept at %s",
                  err, bak_err, aside)
        return {"agents": {}, "global": {"auth_disabled": False}, "schema_version": 2}
    log.error("agents.json unreadable (%s): restored the previous copy; "
              "damaged file kept at %s", err, aside)
    with _save_io_lock:
        try:
            os.link(bak, AGENTS_FILE)
        except OSError:
            try:
                write_durable(AGENTS_FILE, json.dumps(data, indent=2))
            except OSError as write_err:
                log.error("could not put the restored agents.json back: %s", write_err)
    return data


def save_agents(data: dict) -> None:
    if AGENTS_FILE is None:
        raise RuntimeError("agent_registry not initialised (call set_deps first)")
    # One writer at a time: in-load reconcile saves don't hold _agents_lock.
    with _save_io_lock:
        AGENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        _keep_previous_registry()
        write_durable(AGENTS_FILE, json.dumps(data, indent=2))
    # Refresh the cache eagerly so the next load_agents inside this
    # process sees its own write without paying for another mtime miss
    # → reparse cycle.
    with _agents_cache_lock:
        try:
            _agents_cache["mtime"] = AGENTS_FILE.stat().st_mtime
        except OSError:
            _agents_cache["mtime"] = 0.0
        _agents_cache["data"] = data
        _agents_cache["by_token"] = {
            a["token"]: a
            for a in data.get("agents", {}).values()
            if a.get("token") and a.get("status") == "approved"
        }


# ── Public API: bearer-token auth helpers ────────────────────────────
def agent_by_token(token: str) -> "dict | None":
    """O(1) lookup via the cached reverse index built in load_agents.
    Calls load_agents first to ensure the mtime check fires + the index
    is fresh, then reads the {token → agent} dict under the lock."""
    if not token:
        return None
    load_agents()
    with _agents_cache_lock:
        return _agents_cache["by_token"].get(token)


def bearer_from_request() -> "str | None":
    h = flask_request.headers.get("Authorization", "")
    if h.startswith("Bearer "):
        return h[len("Bearer "):].strip()
    return None


# ── Public API: bind_url helpers ─────────────────────────────────────
def browser_reachable_bind_url(agent: dict) -> str:
    """Return the agent's bind_url with the hostname swapped for the
    agent's registered IP when the host portion isn't already an IP
    literal.

    The agent's bind_url usually comes from socket.gethostname() on
    the agent host — fine for agent-to-agent calls but useless for a
    browser that doesn't know that hostname. We substitute the IP we
    saw the agent register from so the browser-side EventSource can
    connect without needing the agent's name in DNS / /etc/hosts.

    Falls back to the raw bind_url if anything is missing or unparsable.
    """
    bind_url = (agent.get("bind_url") or "").rstrip("/")
    if not bind_url:
        return ""
    try:
        from urllib.parse import urlparse, urlunparse
        from ipaddress import ip_address
        p = urlparse(bind_url)
        host = p.hostname or ""
        if not host:
            return bind_url
        # Already an IP literal — leave it alone.
        try:
            ip_address(host)
            return bind_url
        except ValueError:
            pass
        rfrom = (agent.get("registered_from") or "").strip()
        if not rfrom or ":" in rfrom and not rfrom.startswith("["):
            # ipv6 without brackets or missing — bail to raw URL.
            return bind_url
        port = f":{p.port}" if p.port else ""
        netloc = f"{rfrom}{port}"
        return urlunparse((p.scheme, netloc, p.path, p.params, p.query, p.fragment)).rstrip("/")
    except Exception:
        return bind_url


def _remote_is_loopback(remote_addr: str) -> bool:
    """True when the request source IP is loopback — the precondition for
    auto-approving a co-located agent. IPv4-mapped IPv6 is normalized first."""
    import ipaddress
    try:
        ip = ipaddress.ip_address((remote_addr or "").strip())
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback


_FORWARDED_ADDR_HEADERS = ("X-Forwarded-For", "Forwarded", "X-Real-IP")


def direct_local_caller(remote_addr: str, headers) -> bool:
    """True for a loopback caller whose request carries no forwarded-address header."""
    return _remote_is_loopback(remote_addr) and not any(h in headers for h in _FORWARDED_ADDR_HEADERS)


def is_local_bind_url(bind_url: str) -> bool:
    """True when the agent advertises a loopback or this-host URL — eligible for auto-approval.

    Loopback check uses _deps.loopback_hosts (the same frozenset main passes in
    for colocated_infra) so the set stays single-sourced — `0.0.0.0` and `""`
    count as loopback alongside the obvious ones. Host comparison is
    case-insensitive: socket.gethostname() can return mixed case after a
    `hostnamectl set-hostname` and urlparse preserves it, so a strict `==`
    would diverge from the agent_host_keys / colocated_infra paths.
    """
    try:
        from urllib.parse import urlparse
        host = (urlparse(bind_url).hostname or "").lower()
    except Exception:
        return False
    if host in _deps.loopback_hosts:
        return True
    return host == _deps.hostname.lower()


def agent_callback_urls(agent: dict) -> list:
    out = []
    bind = (agent.get("bind_url") or "").rstrip("/")
    src = (agent.get("registered_from") or "").strip()
    hn = (agent.get("hostname") or "").strip().lower()

    parsed = None
    bind_host = ""
    bind_host_lower = ""
    if bind:
        try:
            from urllib.parse import urlparse
            parsed = urlparse(bind)
            bind_host = (parsed.hostname or "").strip()
            bind_host_lower = bind_host.lower()
        except Exception:
            parsed = None

    def _safe_bind_host(host_lower: str) -> bool:
        # All comparisons case-insensitive so a mixed-case hostname (from
        # socket.gethostname() on a Windows-style host, or hostnamectl with
        # capitalization) doesn't disagree with agent_host_keys, which lowercases.
        # Loopback set is sourced from _deps.loopback_hosts — the same constant
        # main owns — so 0.0.0.0 and "" count alongside 127.0.0.1/::1/localhost.
        if not host_lower:
            return False
        if host_lower in _deps.loopback_hosts:
            return True
        if src and host_lower == src.lower():
            return True
        if hn and host_lower == hn:
            return True
        return False

    if bind and _safe_bind_host(bind_host_lower):
        out.append(bind)

    if src and parsed is not None:
        with best_effort("agent callback: build src fallback url", log=log):
            from urllib.parse import urlunparse
            if bind_host_lower != src.lower():
                netloc = f"{src}:{parsed.port}" if parsed.port else src
                fallback = urlunparse((parsed.scheme or "https", netloc, parsed.path or "", "", "", ""))
                fallback = fallback.rstrip("/")
                if fallback not in out:
                    out.append(fallback)

    # Dial the base that last connected first.
    pref = _dial_pref.get(agent.get("agent_id") or "")
    if pref in out:
        out.remove(pref)
        out.insert(0, pref)
    return out


def note_dial_result(agent: dict, base: str, ok: bool) -> None:
    """Record whether ``base`` connected for this agent; a base that just
    failed loses its preferred slot, a base that connected takes it."""
    aid = agent.get("agent_id")
    if not aid or not base:
        return
    with _dial_pref_lock:
        if ok:
            _dial_pref[aid] = base
        elif _dial_pref.get(aid) == base:
            _dial_pref.pop(aid, None)


def note_dial_error(agent: dict, base: str, exc: BaseException) -> None:
    """Demote ``base`` only when the connection itself failed."""
    if isinstance(exc, requests.exceptions.ConnectionError):
        note_dial_result(agent, base, False)


def agent_tls_kwargs(url: str) -> dict:
    if not url.startswith("https://"):
        return {}
    ca_path = (_deps.data_dir or Path(".")) / "internal-ca.crt"
    return {"verify": str(ca_path)} if ca_path.is_file() else {}


# Agent ids whose served certificate lacks their role: logs once, drives the restart advice.
_role_warned: "set[str]" = set()


def _agent_role_name(agent: dict) -> str:
    return f"{str(agent['agent_id']).lower()}.agent.{_ROLE_ZONE}"


def _older_than(iso: Any, seconds: float) -> bool:
    """True when an ISO timestamp lies more than `seconds` in the past; False when absent or unreadable."""
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() > seconds


def _hb_role_fields(body: dict) -> dict:
    """The agent's stored/served role flags from a heartbeat; anything but a real boolean becomes None."""
    def flag(key: str):
        v = body.get(key)
        return v if isinstance(v, bool) else None
    return {"tls_cert_has_role": flag("tls_cert_has_role"), "tls_serves_role": flag("tls_serves_role")}


def _hb_gpu_fields(body: dict) -> dict:
    """The agent's GPU card list and GPU_DEVICE setting from a heartbeat, type-checked and capped."""
    def text(v, n):
        return v[:n] if isinstance(v, str) else None
    cards = []
    raw = body.get("gpu_cards")
    for c in (raw if isinstance(raw, list) else [])[:16]:
        if not isinstance(c, dict) or not text(c.get("id"), 64):
            continue
        vram = c.get("vram_bytes")
        cards.append({
            "id": text(c.get("id"), 64), "vendor": text(c.get("vendor"), 16), "name": text(c.get("name"), 120),
            "vram_bytes": vram if isinstance(vram, int) and not isinstance(vram, bool) else None,
            "monitored": c.get("monitored") is True,
        })
    return {"gpu_cards": cards, "gpu_device": text(body.get("gpu_device"), 256)}


def role_warnings(agents: list) -> "list[str]":
    """System Health lines for live agents whose certificate role is overdue."""
    out = []
    for a in agents:
        if a.get("status") != "approved" or agent_liveness(a) != "live":
            continue
        sent = a.get("cert_role_sent_at")
        hb = a.get("last_heartbeat_data") or {}
        host = a.get("hostname") or str(a.get("agent_id") or "")[:8]
        if agent_role_locked(a):
            refused = plain_http_refusal(a)
            if refused:
                out.append(refused)
            continue
        if str(a.get("agent_id") or "") in _role_warned and _older_than(sent, 300):
            out.append(f"agent {host}: still serves its old certificate — restart or update the agent "
                       "so it serves its new one")
        elif hb.get("tls_serves_role") is True and _older_than(sent, 300):
            out.append(f"agent {host}: certificate role not checked although the agent serves its new "
                       "certificate — check that the manager can reach it")
        elif hb.get("tls_cert_has_role") is False and _older_than(sent, 900):
            out.append(f"agent {host}: has not stored its new certificate — use Push CA under "
                       "Admin → Agents → Manage")
    return out


def agent_role_locked(agent: "dict | None") -> bool:
    """True once this agent's certificate role has been seen."""
    return bool(agent and agent.get("tls_role_checked_at"))


def plain_http_refusal(agent: "dict | None") -> "str | None":
    """Message for a role-checked agent that reports a plain-HTTP address; None for any other agent."""
    if not agent_role_locked(agent) or not str(agent.get("bind_url") or "").lower().startswith("http://"):
        return None
    host = agent.get("hostname") or str(agent.get("agent_id") or "")[:8]
    return (f"agent {host}: reports a plain-HTTP address although its certificate role is checked, "
            "so the manager does not connect to it — restart the agent")


def agent_http(agent: "dict | None"):
    """HTTP client for dialing this agent: once locked, a session that requires its role and refuses plain HTTP."""
    if agent_role_locked(agent):
        return tls_roles.role_session(_agent_role_name(agent))
    return requests


def _role_probe_tick(data: dict) -> None:
    """Locks every live approved agent whose served certificate carries its role."""
    for agent_id, agent in list((data.get("agents") or {}).items()):
        if (agent.get("status") != "approved" or agent_role_locked(agent)
                or not agent.get("cert_role_sent_at")
                or not str(agent.get("bind_url") or "").startswith("https://")
                or agent_liveness(agent) != "live"):
            continue
        name = _agent_role_name(agent)
        for base in agent_callback_urls(agent):
            if not base.startswith("https://"):
                continue
            url = f"{base}/health"
            try:
                ok = tls_roles.role_session(name, quiet=True).get(url, timeout=(3, 5), **agent_tls_kwargs(url)).ok
            except Exception as e:
                if tls_roles.is_name_mismatch(e) and agent_id not in _role_warned:
                    _role_warned.add(agent_id)
                    log.warning("agent %s (%s) has no role yet in the certificate it serves — "
                                "it takes the new certificate at its next restart",
                                agent_id, agent.get("hostname"))
                continue
            if not ok:
                continue
            with _agents_lock:
                fresh = load_agents()
                rec = (fresh.get("agents") or {}).get(agent_id)
                if rec is not None and not rec.get("tls_role_checked_at"):
                    rec["tls_role_checked_at"] = datetime.now(timezone.utc).isoformat()
                    save_agents(fresh)
            agent["tls_role_checked_at"] = datetime.now(timezone.utc).isoformat()
            _role_warned.discard(agent_id)
            log.info("agent %s (%s): certificate role checked — required from now on",
                     agent_id, agent.get("hostname"))
            break


# Seconds after a first TLS bundle during which the agent is expected to be restarting.
_TLS_RESTART_WINDOW_S = 90


def _in_planned_restart(agent: dict) -> bool:
    """True while the agent is inside its post-approval restart window."""
    until = agent.get("tls_restart_until")
    if not until:
        return False
    try:
        dt = datetime.fromisoformat(str(until).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) < dt


class RequestError(str):
    """agent_request failure text; timed_out marks a read timeout on a callback URL."""
    timed_out = False

    def __new__(cls, text: str, timed_out: bool = False):
        obj = super().__new__(cls, text)
        obj.timed_out = timed_out
        return obj


def agent_request(method: str, agent: dict, path: str, **kwargs
                  ) -> "tuple[requests.Response | None, list, RequestError | None]":
    if any(seg in (".", "..") or urllib.parse.unquote(seg) in (".", "..") for seg in path.split("/")):
        return None, [], RequestError("refused: dot segment in proxied path")
    urls = agent_callback_urls(agent)
    if not urls:
        return None, [], RequestError("no callback URL recorded")
    # Cap connect time so a dead callback URL fails in seconds, not the full
    # read timeout. A bare scalar timeout becomes (connect, read); an explicit
    # (connect, read) tuple is left as the caller set it. No timeout at all
    # would mean "block forever" in requests, so default the read leg to 30s.
    raw_to = kwargs.pop("timeout", 30)
    if isinstance(raw_to, (int, float)):
        kwargs["timeout"] = (min(float(raw_to), _AGENT_CONNECT_TIMEOUT_S), float(raw_to))
    else:
        kwargs["timeout"] = raw_to
    last_err = None
    timed_out = False
    tried = []
    for base in urls:
        full = f"{base}{path}"
        tried.append(full)
        call_kwargs = dict(kwargs)
        if "verify" not in call_kwargs:
            call_kwargs.update(agent_tls_kwargs(full))
        try:
            resp = agent_http(agent).request(method, full, **call_kwargs)
            note_dial_result(agent, base, True)
            return resp, tried, None
        except Exception as e:
            note_dial_error(agent, base, e)
            if _in_planned_restart(agent):
                log.info("agent_request %s %s failed while the agent restarts for HTTPS: %s",
                         method, full, type(e).__name__)
            else:
                log.warning("agent_request %s %s failed: %s: %s", method, full, type(e).__name__, e)
            timed_out |= isinstance(e, requests.exceptions.ReadTimeout)
            last_err = f"{full}: request failed"
            continue
    return None, tried, RequestError(last_err, timed_out)


# ── Public API: liveness + capability rollups ────────────────────────
HOLD_MAX_MIN = 240


def hold_until(agent: "dict | None", now: "float | None" = None) -> "float | None":
    """Epoch second an agent's hold ends, or None when it is not on hold (unset or expired)."""
    v = (agent or {}).get("hold_until")
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v) if v > (time.time() if now is None else now) else None


def agent_liveness(agent: dict) -> str:
    """Returns 'live' | 'stale' | 'down' | 'pending' | 'disabled'."""
    status = agent.get("status")
    if status == "pending":
        return "pending"
    if status == "disabled":
        return "disabled"
    last = agent.get("last_heartbeat")
    if not last:
        return "down"
    try:
        dt = datetime.fromisoformat(last)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - dt).total_seconds()
    except Exception:
        return "down"
    if age >= _deps.settings.manager.agents.down_after_s:
        return "down"
    if age >= _deps.settings.manager.agents.stale_after_s:
        return "stale"
    return "live"


def clock_skew_s(agent_ts: Any, now: Optional[datetime] = None) -> Optional[float]:
    """Seconds the agent's heartbeat `ts` runs ahead of the manager clock (negative = behind); None when absent."""
    text = str(agent_ts or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return round((dt - (now or datetime.now(timezone.utc))).total_seconds(), 3)


def agent_host_keys(agent: dict) -> "set[str]":
    """Lowercase set of host identifiers for an agent: hostname,
    short hostname, bind_url host, and registered_from IP. Used to
    decide whether a service URL points at the same machine."""
    keys: "set[str]" = set()
    for h in (agent.get("hostname"), agent.get("registered_from")):
        if h:
            h = str(h).strip().lower()
            keys.add(h)
            if "." in h and not h.replace(".", "").isdigit():
                keys.add(h.split(".", 1)[0])
    with best_effort("agent host keys: parse bind_url host", log=log):
        from urllib.parse import urlparse
        bh = (urlparse(agent.get("bind_url") or "").hostname or "").lower()
        if bh:
            keys.add(bh)
    return {k for k in keys if k}


def designated_host_agent_id() -> "str | None":
    """agent_id the operator pinned as the manager's host agent (Admin tab),
    or None. Lets containerized installs — where the manager's own hostname is
    a container id and the host agent arrives via the bridge gateway, so
    hostname/loopback matching never fires — still resolve the co-located
    agent for the manager-host metrics + version pills."""
    return ((load_agents().get("global") or {}).get("host_agent_id")) or None


def colocated_infra(agent: dict, host_agent_id: "str | None" = None) -> "list[dict]":
    """Return [{role, version}, ...] for core services running on the
    same host as this agent. Empty list when nothing's colocated.

    A service is "colocated" when its configured URL resolves to the same
    host the agent registered from, OR the agent is the operator-designated
    manager host agent (host_agent_id) — the latter covers containerized
    installs where the control-plane services sit behind compose service
    names the agent's host keys can't match."""
    from urllib.parse import urlparse
    out: "list[dict]" = []
    keys = agent_host_keys(agent)
    if host_agent_id is None:
        host_agent_id = designated_host_agent_id()
    designated = bool(agent.get("agent_id") and agent.get("agent_id") == host_agent_id)
    if not keys and not designated:
        return out

    local_keys = set(_deps.loopback_hosts) | {
        _deps.hostname.lower(), _deps.hostname.split(".", 1)[0].lower(),
    }
    is_host = bool(keys & local_keys) or designated

    def _matches(svc_host: str) -> bool:
        svc = (svc_host or "").lower()
        if not svc:
            return False
        if svc in keys:
            return True
        # Service configured as localhost → it lives on the manager
        # host; only matches agents that are also on the manager host.
        if svc in _deps.loopback_hosts:
            return is_host
        return False

    # Manager itself — by definition runs on this host.
    if is_host:
        out.append({"role": "manager", "version": _deps.version})

    ae_url = _deps.alarm_engine_url() or ""
    if ae_url:
        ae_host = urlparse(ae_url).hostname or ""
        # A designated host agent stands in for the whole control plane, so
        # its sibling AE/influx (compose service names) count as colocated.
        if _matches(ae_host) or designated:
            out.append({"role": "alarm_engine",
                        "version": _deps.infra_version_get("ae")})

    ix_host = _deps.settings.influxdb.host or ""
    if ix_host and (_matches(ix_host) or designated):
        out.append({"role": "influxdb",
                    "version": _deps.infra_version_get("influxdb")})

    return out


def approved_agent_caps() -> dict:
    """Capability + hostname rollup per registered provider:
    {<name>: bool, <name>_host: first approved hostname|None, "either": bool}."""
    approved = [
        a for a in ((load_agents().get("agents") or {}).values())
        if a.get("status") == "approved"
    ]
    out: dict = {}
    either = False
    for name in providers.names():
        spec = providers.get(name)
        cap = spec.capability_key if spec else name
        out[name] = any((a.get("capabilities") or {}).get(cap) for a in approved)
        out[f"{name}_host"] = next(
            (a.get("hostname") for a in approved
             if (a.get("capabilities") or {}).get(cap)),
            None,
        )
        either = either or out[name]
    out["either"] = either
    return out


def hostname_matched_agent_id() -> "str | None":
    """agent_id of an approved agent whose host keys match the manager's own
    hostname/loopback — the bare-metal co-located agent, resolvable WITHOUT an
    explicit designation. None under Docker (container hostname never matches)."""
    local_keys = set(_deps.loopback_hosts) | {
        _deps.hostname.lower(), _deps.hostname.split(".", 1)[0].lower(),
    }
    for aid, a in ((load_agents().get("agents") or {}).items()):
        if a.get("status") != "approved":
            continue
        if agent_host_keys(a) & local_keys:
            return aid
    return None


def self_agent_id() -> "str | None":
    """agent_id of the approved agent running on the manager's own host, so
    the frontend can scope the manager-host cards by agent id (not hostname).
    None when no such agent is registered (caller degrades to no host filter)."""
    data = load_agents()
    agents = data.get("agents") or {}
    # Operator-designated host agent wins (covers containerized installs).
    designated = (data.get("global") or {}).get("host_agent_id")
    if designated:
        a = agents.get(designated)
        if a and a.get("status") == "approved":
            return designated
    return hostname_matched_agent_id()


# ── Public API: primary-agent resolution ─────────────────────────────
def primary_agent(kind: str) -> "dict | None":
    data = load_agents()
    glob = data.get("global") or {}

    spec = providers.get(kind)
    if spec and spec.default_picker == "pool":
        pool = glob.get(f"{kind}_pool") or []
        if pool:
            agents_map = data.get("agents") or {}
            for aid in pool:
                a = agents_map.get(aid)
                if a and a.get("status") == "approved":
                    return a
            # Fall through if pool exists but none is approved — let the
            # legacy primary_<kind>_id lookup below take over.

    aid = glob.get(f"primary_{kind}_id")
    if not aid:
        return None
    agent = (data.get("agents") or {}).get(aid)
    if not agent or agent.get("status") != "approved":
        return None
    return agent


def default_agent_id_for(provider: str) -> "str | None":
    """Pick the default agent_id for a provider. Reads global.default_<p>_id
    first (the new key PR4's "Set as Default" UI will write), falls back to
    global.primary_<p>_id (legacy), then to the first approved agent with the
    matching capability. Returns None if nothing matches."""
    data = load_agents()
    glob = data.get("global") or {}
    agents_map = data.get("agents") or {}
    aid = glob.get(f"default_{provider}_id") or glob.get(f"primary_{provider}_id")
    if aid:
        a = agents_map.get(aid)
        if a and a.get("status") == "approved":
            return aid
    spec = providers.get(provider)
    cap_key = spec.capability_key if spec else provider
    for a in agents_map.values():
        if a.get("status") != "approved":
            continue
        if (a.get("capabilities") or {}).get(cap_key):
            return a.get("agent_id")
    return None


def _set_provider_default(glob: dict, kind: str, agent_id: str) -> None:
    """Write the dashboard default for a provider. Keeps the new
    default_<kind>_id and the legacy primary_<kind>_id in lockstep so
    default_agent_id_for (reads default first) and any legacy primary reader
    never diverge. Pass "" to clear both."""
    glob[f"default_{kind}_id"] = agent_id
    glob[f"primary_{kind}_id"] = agent_id


def _default_for_agent(data: dict, agent_id: str,
                       provider_names: "list[str] | None" = None) -> "list[str]":
    """Returns the list of provider names this agent is the default for.
    Reads global.default_<p>_id first, falls back to global.primary_<p>_id
    so a manual TOML/JSON edit to either key keeps working."""
    g = data.get("global") or {}
    names = provider_names if provider_names is not None else providers.names()
    out: "list[str]" = []
    for name in names:
        sel = g.get(f"default_{name}_id") or g.get(f"primary_{name}_id")
        if sel == agent_id:
            out.append(name)
    return out


def resolve_agent_by_id(agent_id: str,
                        capability: "str | None" = None) -> "dict | None":
    """Return the approved agent with this id, optionally requiring a
    capability. Returns None for unknown / not-approved / missing-capability
    so callers fall through to their default selector — a bad ?agent= param
    degrades to "default agent", never an error."""
    if not agent_id:
        return None
    data = load_agents()
    a = (data.get("agents") or {}).get(agent_id)
    if not a or a.get("status") != "approved":
        return None
    if capability and not (a.get("capabilities") or {}).get(capability):
        return None
    return a


_stale_pin_warned: "set[tuple]" = set()


def pinned_agent(provider: str, model_id: "str | None") -> "dict | None":
    """Pin-only lookup via the provider spec's pin_dict_key: the agent a model
    is pinned to if approved+live, else None. No pool/legacy fallback."""
    spec = providers.get(provider)
    pin_key = spec.pin_dict_key if spec else None
    if not pin_key or not model_id:
        return None
    data = load_agents()
    glob = data.get("global") or {}
    agents_map = data.get("agents") or {}
    pinned_id = (glob.get(pin_key) or {}).get(model_id)
    if not pinned_id:
        return None
    a = agents_map.get(pinned_id)
    sig = (provider, model_id, pinned_id)
    if a and a.get("status") == "approved" and agent_liveness(a) == "live":
        _stale_pin_warned.discard(sig)
        return a
    # Warn once per stale pin, not per request.
    if sig not in _stale_pin_warned:
        _stale_pin_warned.add(sig)
        log.warning("%s model %s pinned to agent %s but it's not approved+live "
                    "(status=%s liveness=%s); falling back",
                    provider, model_id, pinned_id,
                    (a or {}).get("status"),
                    agent_liveness(a) if a else "?")
    return None


def pick_agent(provider: str, model_id: "str | None" = None) -> "dict | None":
    data = load_agents()
    glob = data.get("global") or {}
    agents_map = data.get("agents") or {}

    # 1. Per-model pinning takes precedence.
    if model_id:
        pinned = pinned_agent(provider, model_id)
        if pinned:
            return pinned

    # 2. Pool round-robin. Filter to approved+live first; if every pool
    #    member is stale (e.g. brief manager-restart window where no
    #    heartbeats have landed yet), accept approved-but-not-live so
    #    we don't bounce everything to the legacy fallback.
    pool = glob.get(f"{provider}_pool") or []
    approved      = [agents_map[a] for a in pool
                     if a in agents_map and agents_map[a].get("status") == "approved"]
    approved_live = [a for a in approved if agent_liveness(a) == "live"]
    candidates = approved_live or approved
    if candidates:
        with _pool_rr_lock:
            idx = _pool_rr_index.get(provider, 0) % len(candidates)
            _pool_rr_index[provider] = (idx + 1) % len(candidates)
        return candidates[idx]

    # 3. Legacy single-primary fallback.
    return primary_agent(provider)


# ── Public API: ingest token + stream token ──────────────────────────
def ingest_token_for_agent() -> str:
    tok = (_deps.settings.alarm_engine.ingest_token or "").strip()
    return "" if tok in _INGEST_TOKEN_UNSET else tok


_SECRET_UNSET = {"", "REPLACE_ME"}


def enrollment_secret() -> str:
    """The configured enrollment secret; blank when unset or still the placeholder."""
    cfg = getattr(getattr(_deps.settings, "manager", None), "agents", None)
    v = str(getattr(cfg, "enrollment_secret", "") or "").strip()
    return "" if v in _SECRET_UNSET else v


def _registration_gate_problem() -> "str | None":
    """'missing' or 'wrong' when a configured secret was not presented correctly; None when accepted."""
    secret = enrollment_secret()
    if not secret:
        return None
    supplied = (flask_request.headers.get("X-Enrollment-Secret") or "").strip()
    # A pasted value often keeps its surrounding quotes.
    if len(supplied) >= 2 and supplied[0] == supplied[-1] and supplied[0] in "\"'":
        supplied = supplied[1:-1].strip()
    if not supplied:
        return "missing"
    return None if _hmac.compare_digest(supplied.encode(), secret.encode()) else "wrong"


_ca_fp_cache: dict = {}


def ca_fingerprint() -> str:
    """sha256:<hex> of the internal CA certificate (DER), or blank when there is no CA yet."""
    ca_path = (_deps.data_dir or Path(".")) / "internal-ca.crt"
    try:
        st = ca_path.stat()
    except OSError:
        _ca_fp_cache.clear()
        return ""
    key = (str(ca_path), st.st_mtime_ns, st.st_size)
    if _ca_fp_cache.get("key") == key:
        return _ca_fp_cache["value"]
    try:
        from cryptography import x509 as _x509
        from cryptography.hazmat.primitives.serialization import Encoding as _Enc
        cert = _x509.load_pem_x509_certificate(ca_path.read_bytes())
        value = "sha256:" + hashlib.sha256(cert.public_bytes(_Enc.DER)).hexdigest()
    except Exception as e:
        log.warning("ca fingerprint unavailable: %s", e)
        return ""
    _ca_fp_cache["key"] = key
    _ca_fp_cache["value"] = value
    return value


def manager_https_url() -> str:
    """https://<host the caller used>:<tls_port>, or blank when manager TLS is off."""
    port = int(getattr(_deps.settings.manager, "tls_port", 0) or 0)
    return f"https://{_deps.request_host_no_port()}:{port}" if port > 0 else ""


def _agent_stream_key(agent_id: str) -> bytes:
    """Per-agent stream-token key: HMAC(HMAC(manager_secret, "agent-stream-key"), agent_id)."""
    sub = _hmac.new(_deps.manager_secret(), b"agent-stream-key", hashlib.sha256).digest()
    return _hmac.new(sub, agent_id.encode(), hashlib.sha256).digest()


def _stream_expiry(ttl: "int | None") -> int:
    return int(time.time()) + (_deps.settings.manager.security.stream_token_ttl_s if ttl is None else ttl)


def _sign_stream_token(key: bytes, agent_id: str, path: str, ttl: "int | None",
                       expiry: "int | None" = None) -> str:
    if expiry is None:
        expiry = _stream_expiry(ttl)
    msg = f"{agent_id}|{path}|{expiry}".encode()
    sig = _hmac.new(key, msg, hashlib.sha256).hexdigest()
    return f"{expiry}.{sig}"


# (agent_id, path, expiry) of every stream token that has not expired.
_issued: "set[tuple[str, str, int]]" = set()
_issued_lock = threading.Lock()
_EXPIRY_SLACK_S = 60
# The direct_streams module, set by the manager; without it no stream link is remembered.
stream_links: Any = None


def issue_stream_token(agent_id: str, path: str, ttl: "int | None" = None) -> str:
    """Browser->agent stream token, signed with that agent's own stream key. The same sign-in may get
    the same token again; no two sign-ins share one."""
    first = _stream_expiry(ttl)
    if stream_links is not None:
        known = stream_links.reuse(agent_id, path, first - int(time.time()))
        if known:
            return known
    with _issued_lock:
        now = time.time()
        _issued.difference_update([k for k in _issued if k[2] < now])
        expiry = next((e for e in range(first, first + _EXPIRY_SLACK_S) if (agent_id, path, e) not in _issued), None)
        if expiry is None:
            raise RuntimeError("too many stream links requested at once")
        _issued.add((agent_id, path, expiry))
    token = _sign_stream_token(_agent_stream_key(agent_id), agent_id, path, ttl, expiry)
    if stream_links is not None:
        stream_links.track(agent_id, path, token)
    return token


def handoff_key() -> bytes:
    """Hand-off token key: HMAC(manager_secret, "stream-handoff-key"), separate from every other token kind."""
    return _hmac.new(_deps.manager_secret(), b"stream-handoff-key", hashlib.sha256).digest()


def issue_handoff_token(agent_id: str, path: str, ttl: "int | None" = None) -> str:
    """Manager SSE-daemon hand-off token, signed with the hand-off key; no two are the same."""
    nonce = _secrets.token_hex(8)
    return f"{_sign_stream_token(handoff_key(), agent_id, f'{path}#{nonce}', ttl)}.{nonce}"


# ── Private: cert build/sign (shared by heartbeat-ack issuer + admin-tab rotation) ──
def _canon_ip(value: Any) -> "str | None":
    """Canonical text of an IP literal (no zone, IPv4-mapped IPv6 as IPv4), else None."""
    import ipaddress
    try:
        ip = ipaddress.ip_address(str(value or "").strip().split("%", 1)[0])
    except ValueError:
        return None
    return str(getattr(ip, "ipv4_mapped", None) or ip)


def _url_host(url: Any) -> str:
    """Host part of a URL, "" when the URL does not parse."""
    try:
        return urllib.parse.urlparse(str(url or "")).hostname or ""
    except ValueError:
        return ""


def _plain_name(name: Any) -> str:
    """Lowercase host name without a trailing dot."""
    return str(name or "").strip().rstrip(".").lower()


_HOST_IPS_TTL_S = 300.0
_host_ips_cache: "tuple[float, frozenset[str]]" = (0.0, frozenset())


def _manager_host_ips() -> "frozenset[str]":
    """Addresses on the manager host's own interfaces, refreshed every _HOST_IPS_TTL_S."""
    global _host_ips_cache
    at, ips = _host_ips_cache
    if ips and time.monotonic() - at < _HOST_IPS_TTL_S:
        return ips
    found: "set[str]" = set()
    with best_effort("manager host ips: list interface addresses", log=log):
        import psutil
        import socket
        for addrs in psutil.net_if_addrs().values():
            found.update(ip for a in addrs if a.family in (socket.AF_INET, socket.AF_INET6)
                         and (ip := _canon_ip(a.address)))
    _host_ips_cache = (time.monotonic(), frozenset(found))
    return _host_ips_cache[1]


def _on_manager_host(agent: dict, src: "str | None") -> bool:
    """True when the agent connects from the manager's own host or is its designated host agent."""
    if agent.get("agent_id") and agent.get("agent_id") == designated_host_agent_id():
        return True
    return bool(src) and (_remote_is_loopback(src) or src in _manager_host_ips())


def _address_taken(agent: dict, ip: str) -> bool:
    """True when `ip` is loopback, unspecified, or an address of the manager, its public
    hosts, the alarm engine or another agent."""
    import ipaddress
    addr = ipaddress.ip_address(ip)
    if addr.is_loopback or addr.is_unspecified or ip in _manager_host_ips():
        return True
    hosts = [*_deps.manager_public_hosts(), _url_host(_deps.alarm_engine_url())]
    if ip in {_canon_ip(h) for h in hosts}:
        return True
    return any(aid != agent.get("agent_id") and _canon_ip(a.get("registered_from")) == ip
               for aid, a in (load_agents().get("agents") or {}).items())


# A host name a certificate may carry: letters, digits, `_`, `-` and dots; no wildcard.
_CERT_NAME_RE = _re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?")
_ROLE_ZONE = "role.llmsys.internal"


def _name_taken(name: str, src: "str | None", local: bool) -> bool:
    """True when `name` is not a plain host name, or names the manager, one of its public
    hosts or the alarm engine while the agent is not on that host."""
    if not _CERT_NAME_RE.fullmatch(name.strip().rstrip(".")):
        return True
    if _plain_name(name) == _ROLE_ZONE or _plain_name(name).endswith("." + _ROLE_ZONE):
        return True
    plain = _plain_name(name).removesuffix(".agents.local")
    mine = _plain_name(_deps.hostname)
    own = {"localhost", mine, *(_plain_name(h) for h in _deps.manager_public_hosts())}
    if plain in own or plain.split(".", 1)[0] in ("localhost", mine.split(".", 1)[0]):
        return not local
    ae = _plain_name(_url_host(_deps.alarm_engine_url()))
    if not ae or plain != ae or _canon_ip(ae):
        return False
    import socket
    ae_ips: "set[str | None]" = set()
    with best_effort("agent cert: resolve alarm-engine host", log=log):
        ae_ips = {_canon_ip(i[4][0]) for i in socket.getaddrinfo(ae, None)}
    return src not in ae_ips


def _agent_cert_sans(agent: dict, warn: bool = False) -> "tuple[str, list[str]]":
    """(DNS name, IP SANs) for this agent's leaf certificate: its observed source address, plus
    its bind_url address unless another member of the install answers on that address."""
    note = log.warning if warn else log.debug
    src = _canon_ip(agent.get("registered_from"))
    claimed = _canon_ip(_url_host(agent.get("bind_url")))
    local = _on_manager_host(agent, src)
    if claimed and claimed != src and not local and _address_taken(agent, claimed):
        note("agent %s cert: bind_url address %s belongs to another member — left out of the SAN",
             agent.get("agent_id"), claimed)
        claimed = None
    ips = [ip for ip in dict.fromkeys((claimed, src)) if ip]
    name = str(agent.get("hostname") or agent["agent_id"])
    if _name_taken(name, src, local):
        note("agent %s cert: hostname %r is not usable as its DNS name — agent id used instead",
             agent.get("agent_id"), name)
        name = agent["agent_id"]
    return name, ips


def _build_and_sign_agent_cert(agent: dict, csr_pem: "str | None" = None) -> "dict | None":
    """SAN derivation + sign; returns {cert_pem, ca_pem, expires_at} plus key_pem when the manager made the key."""
    ca_cert, ca_key, pki = _deps.pki_ensure_ca()
    if pki is None:
        log.warning("pki_ensure_ca returned None module; cannot sign cert for agent %s",
                    agent.get("agent_id"))
        return None
    public_key = _csr_public_key(csr_pem, agent) if csr_pem else None
    name, ips = _agent_cert_sans(agent, warn=True)
    cert_pem, key_pem = pki.sign_agent_cert(
        ca_cert, ca_key,
        agent_id=agent["agent_id"],
        hostname=name,
        ip_san=ips[0] if ips else "",
        extra_ip_sans=ips[1:],
        role=pki.ROLE_AGENT,
        public_key=public_key,
    )
    ca_pem = pki.ca_bundle_pem(_deps.data_dir)
    from cryptography import x509 as _x509
    parsed = _x509.load_pem_x509_certificate(cert_pem.encode("ascii"))
    out = {"cert_pem": cert_pem, "ca_pem": ca_pem, "expires_at": parsed.not_valid_after_utc.isoformat()}
    if key_pem:
        out["key_pem"] = key_pem
    return out


def _csr_public_key(csr_pem: str, agent: dict):
    """Public key of a well-formed, self-signed CSR; None (manager makes the key) otherwise."""
    try:
        from cryptography import x509 as _x509
        from cryptography.hazmat.primitives.asymmetric import ec as _ec, rsa as _rsa
        csr = _x509.load_pem_x509_csr(csr_pem.encode("ascii"))
        if not csr.is_signature_valid:
            raise ValueError("CSR signature invalid")
        pub = csr.public_key()
        if not isinstance(pub, (_rsa.RSAPublicKey, _ec.EllipticCurvePublicKey)):
            raise ValueError("unsupported key type")
        if isinstance(pub, _rsa.RSAPublicKey) and pub.key_size < 2048:
            raise ValueError("RSA key too small")
        return pub
    except Exception as e:
        log.warning("agent %s sent an unusable CSR (%s); issuing a manager-made key instead",
                    str(agent.get("agent_id") or "")[:8], e)
        return None


# ── Private: TLS bundle issuance ─────────────────────────────────────
def _maybe_issue_tls_bundle(agent: dict, body: dict) -> "dict | None":
    """Return a {cert_pem, key_pem, ca_pem, expires_at, reason} block to
    send back in the heartbeat ack when the agent has no cert yet OR is
    nearing expiry OR was issued before our last PKI fix. Returns None
    when the agent's current cert is still valid and well within the
    rotation window AND was issued by a current-format signer.

    Bearer auth (already enforced at the heartbeat handler) guarantees
    we're issuing only for the agent that owns the token — the signed
    cert is bound to that agent_id/hostname/IP via subject + SAN.
    """
    try:
        has_cert = bool(body.get("has_tls_cert"))
        expires_at = body.get("tls_expires_at")  # ISO-8601 from agent
        needs_new = not has_cert
        reason_hint = "first-issue"
        rotation_days_left = _deps.settings.manager.security.tls_rotation_warn_days
        if not needs_new and expires_at:
            try:
                exp = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
                remaining = (exp - datetime.now(timezone.utc)).total_seconds() / 86400.0
                if remaining < rotation_days_left:
                    needs_new = True
                    reason_hint = "rotation"
            except Exception:
                # Malformed timestamp — safer to reissue than ignore.
                needs_new = True
                reason_hint = "rotation"
        # Force re-issuance for certs that were issued before the last
        # PKI fix landed (their format is incompatible with modern
        # OpenSSL chain verification — see _pki.AKI_FIX_TS).
        if not needs_new:
            last_issued = agent.get("last_cert_issued_at")
            if last_issued:
                with best_effort("tls bundle: check cert issue age", log=log):
                    li = datetime.fromisoformat(last_issued.replace("Z", "+00:00"))
                    # Read the constant from the loaded _pki module — it lives
                    # there because three different cert issuers consult it.
                    _, _, _pki_for_aki = _deps.pki_ensure_ca()
                    if _pki_for_aki is not None and li < _pki_for_aki.AKI_FIX_TS:
                        needs_new = True
                        reason_hint = "format-upgrade"
        # Explicit admin-requested rotation. The /api/admin/push-ca-to-agents
        # endpoint sets this flag on every approved agent at once — useful
        # after a manager CA rotation, since the agent's stored ca_pem is
        # otherwise updated only at first issue / format-upgrade and there's
        # no other trigger that fires when the CA changes but the leaf cert
        # is still valid. Cleared below after the fresh bundle is sent so
        # subsequent heartbeats don't keep reissuing.
        if not needs_new and agent.get("force_cert_reissue"):
            needs_new = True
            reason_hint = "admin-rotation"
        # One-time send of a certificate that carries the agent's role name.
        if not needs_new and not agent.get("cert_role_sent_at"):
            needs_new = True
            reason_hint = "role-upgrade"
        # Send again when the agent says its stored certificate has no role; at most every 10 minutes.
        if (not needs_new and body.get("tls_cert_has_role") is False
                and _older_than(agent.get("cert_role_sent_at"), 600)):
            needs_new = True
            reason_hint = "role-resend"
        # Belt-and-suspenders: if the agent's current bind_url is
        # https:// but the IP in it isn't the one we'd put in a new
        # cert's SAN, the existing cert almost certainly has a stale
        # SAN. This catches the case where _pki.AKI_FIX_TS isn't tight
        # enough (e.g., the operator restarted between two commits and
        # got an intermediate-version cert).
        if not needs_new:
            from urllib.parse import urlparse as _urlparse
            import ipaddress as _ipaddr
            bind = agent.get("bind_url") or ""
            san_ips = body.get("tls_san_ips") or []
            if isinstance(san_ips, list) and san_ips:
                san_ips = [_canon_ip(ip) or ip for ip in san_ips]
                # SAN must cover bind_url's host so direct dials verify, AND
                # registered_from so the agent_callback_urls loopback-fallback
                # path verifies. Either missing → reissue.
                try:
                    bind_host = _urlparse(bind).hostname
                    if bind_host and bind.startswith("https://"):
                        _ipaddr.ip_address(bind_host)
                        bind_host = _canon_ip(bind_host)
                        if bind_host not in san_ips and bind_host in _agent_cert_sans(agent)[1]:
                            needs_new = True
                            reason_hint = "san-mismatch"
                            log.info("agent %s cert SAN=%s lacks bind_url host %s — reissuing",
                                     agent.get("hostname"), san_ips, bind_host)
                except (ValueError, TypeError):
                    pass
                if not needs_new:
                    rfrom = _canon_ip(agent.get("registered_from")) or ""
                    try:
                        _ipaddr.ip_address(rfrom)
                        if rfrom and rfrom not in san_ips:
                            needs_new = True
                            reason_hint = "san-mismatch"
                            log.info("agent %s cert SAN=%s lacks registered_from %s — reissuing",
                                     agent.get("hostname"), san_ips, rfrom)
                    except (ValueError, TypeError):
                        pass
        if not needs_new:
            return None

        bundle = _build_and_sign_agent_cert(
            agent, csr_pem=body.get("csr_pem") if isinstance(body.get("csr_pem"), str) else None)
        if bundle is None:
            return None
        # `reason_hint` set above based on which gate triggered: first
        # issue (no cert), rotation (near expiry / malformed timestamp),
        # or format-upgrade (issued before _pki.AKI_FIX_TS).
        log.info("heartbeat-ack TLS %s for agent %s (host=%s, expires=%s)",
                 reason_hint, agent["agent_id"], agent.get("hostname"),
                 bundle["expires_at"])
        with _agents_lock:
            data = load_agents()
            a = (data.get("agents") or {}).get(agent["agent_id"])
            if a is not None:
                a["last_cert_issued_at"] = datetime.now(timezone.utc).isoformat()
                a["cert_role_sent_at"] = a["last_cert_issued_at"]
                # An agent on plain HTTP restarts itself to bind HTTPS after this bundle.
                if reason_hint == "first-issue" or (a.get("bind_url") or "").startswith("http://"):
                    a["tls_restart_until"] = (
                        datetime.now(timezone.utc) + timedelta(seconds=_TLS_RESTART_WINDOW_S)
                    ).isoformat()
                # Clear the admin-rotation flag once the fresh bundle has
                # actually been built; otherwise every subsequent heartbeat
                # would keep issuing.
                a.pop("force_cert_reissue", None)
                save_agents(data)
        return {**bundle, "reason": reason_hint}
    except Exception as e:
        log.exception("TLS bundle issuance failed for agent %s: %s",
                      agent.get("agent_id"), e)
        return None


# ── Private: liveness watcher thread ─────────────────────────────────
def _agent_liveness_watcher() -> None:
    """Background thread: log transitions to/from down/stale, every 60s.

    Only logs when an approved agent's liveness *changes*, so a long-down
    agent doesn't spam the log every minute. State is kept in-memory.
    """
    last_seen_state: "dict[str, str]" = {}
    while True:
        try:
            time.sleep(_deps.settings.manager.agents.liveness_watch_interval_s)
            data = load_agents()
            with best_effort("agent role probe", log=log):
                _role_probe_tick(data)
            for agent_id, agent in (data.get("agents") or {}).items():
                if agent.get("status") != "approved":
                    continue
                liveness = agent_liveness(agent)
                prev = last_seen_state.get(agent_id)
                if prev != liveness:
                    last_seen_state[agent_id] = liveness
                    if prev is None and liveness == "live":
                        # Initial sighting at startup — not noteworthy
                        continue
                    last_hb = agent.get("last_heartbeat") or "never"
                    msg = (
                        "agent liveness change: id=%s hostname=%s "
                        "%s -> %s (last_heartbeat=%s)"
                    ) % (agent_id, agent.get("hostname"),
                         prev or "<new>", liveness, last_hb)
                    if liveness == "down":
                        log.warning(msg)
                    elif liveness == "stale":
                        log.warning(msg)
                    else:
                        log.info(msg)
        except Exception:
            log.exception("agent liveness watcher tick failed")


# ── Registration limits (#1201) ─────────────────────────────────────
_REG_MAX_BODY = 64 * 1024
_REG_RATE_PER_MIN = 6
_REG_PENDING_MAX = 100
_REG_PENDING_PER_ADDR = 10
_REG_PENDING_TTL_S = 7 * 86400
_REG_SWEEP_INTERVAL_S = 3600
_REG_RATE_TABLE_MAX = 4096
_REG_STR_FIELDS = {"hostname": 253, "bind_url": 512, "fingerprint": 256, "version": 64,
                   "description": 1000, "agent_user": 128, "role": 64}
_reg_rate: "dict[str, deque]" = {}
_reg_refused_logged: "dict[str, float]" = {}
_reg_rate_lock = threading.Lock()


def _reg_rate_limited(addr: str, now: "float | None" = None) -> bool:
    """True once addr has sent _REG_RATE_PER_MIN registrations in the last minute."""
    now = time.time() if now is None else now
    with _reg_rate_lock:
        q = _reg_rate.setdefault(addr, deque())
        while q and q[0] <= now - 60:
            q.popleft()
        if len(q) >= _REG_RATE_PER_MIN:
            if now - _reg_refused_logged.get(addr, 0.0) >= 60:
                _reg_refused_logged[addr] = now
                log.warning("registration REFUSED (rate limit) from %s: %d/min reached",
                            addr, _REG_RATE_PER_MIN)
            return True
        q.append(now)
        if len(_reg_rate) > _REG_RATE_TABLE_MAX:
            for k in [k for k, v in _reg_rate.items() if not v or v[-1] <= now - 60]:
                _reg_rate.pop(k, None)
                _reg_refused_logged.pop(k, None)
            while len(_reg_rate) > _REG_RATE_TABLE_MAX:
                oldest = next(iter(_reg_rate))
                _reg_rate.pop(oldest, None)
                _reg_refused_logged.pop(oldest, None)
        return False


def _validate_registration(body) -> "str | None":
    """The first field problem in a registration body, or None."""
    if not isinstance(body, dict):
        return "JSON object required"
    for key, limit in _REG_STR_FIELDS.items():
        val = body.get(key)
        if val is not None and not isinstance(val, str):
            return f"{key} must be text"
        if isinstance(val, str) and len(val) > limit:
            return f"{key} is too long (max {limit} characters)"
    bind_url = body.get("bind_url") or ""
    if bind_url and not bind_url.startswith(("http://", "https://")):
        return "bind_url must start with http:// or https://"
    caps = body.get("capabilities")
    if caps is not None and (not isinstance(caps, dict) or len(caps) > 64
                             or not all(isinstance(k, str) and len(k) <= 64 for k in caps)):
        return "capabilities must be an object of named flags"
    port = body.get("image_gen_port")
    if port is not None and (isinstance(port, bool) or not isinstance(port, int)
                             or not 1 <= port <= 65535):
        return "image_gen_port must be a whole number from 1 to 65535"
    return None


def sweep_expired_pending(now: "datetime | None" = None) -> int:
    """Removes pending records whose last registration is older than _REG_PENDING_TTL_S."""
    now = now or datetime.now(timezone.utc)
    removed = 0
    with _agents_lock:
        data = load_agents()
        for aid, agent in list(data.get("agents", {}).items()):
            if agent.get("status") != "pending":
                continue
            try:
                ts = datetime.fromisoformat(agent.get("last_register") or agent.get("first_seen") or "")
            except (TypeError, ValueError):
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if (now - ts).total_seconds() > _REG_PENDING_TTL_S:
                del data["agents"][aid]
                removed += 1
                log.info("expired pending registration removed: id=%s hostname=%s from=%s",
                         aid, agent.get("hostname"), agent.get("registered_from"))
        if removed:
            save_agents(data)
    return removed


def _pending_sweep_loop() -> None:
    while True:
        time.sleep(_REG_SWEEP_INTERVAL_S)
        with best_effort("pending registration sweep", log=log):
            sweep_expired_pending()


# ── Private route handlers ───────────────────────────────────────────
# ── Enrollment window (#1218) ────────────────────────────────────────
_ENROLL_MODES = ("auto", "open", "closed")
_ENROLL_DEFAULT_WINDOW_MIN = 15
_ENROLL_RETRY_AFTER_S = 60
_enroll_boot_at: "datetime | None" = None
_enroll_boot_until: "datetime | None" = None


def _enroll_settings() -> "tuple[str, int]":
    """(mode, window minutes) from [manager.agents]; bad values fall back to auto / 15."""
    cfg = getattr(getattr(_deps.settings, "manager", None), "agents", None)
    mode = str(getattr(cfg, "enrollment_mode", "auto") or "auto").strip().lower()
    if mode not in _ENROLL_MODES:
        mode = "auto"
    try:
        window = int(getattr(cfg, "enrollment_window_min", _ENROLL_DEFAULT_WINDOW_MIN))
    except (TypeError, ValueError):
        window = _ENROLL_DEFAULT_WINDOW_MIN
    return mode, max(1, window)


def _enroll_parse(iso) -> "datetime | None":
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def start_enrollment_boot_window(now: "datetime | None" = None) -> None:
    """In auto mode, opens enrollment for one window from now; other modes clear the start-up window."""
    global _enroll_boot_at, _enroll_boot_until
    mode, window = _enroll_settings()
    now = now or datetime.now(timezone.utc)
    _enroll_boot_at = now
    _enroll_boot_until = now + timedelta(minutes=window) if mode == "auto" else None


def clear_enrollment_override() -> None:
    """Drops a manual open/close so the enrollment_mode setting applies again."""
    with _agents_lock:
        data = load_agents()
        if (data.get("global") or {}).pop("enrollment", None) is not None:
            save_agents(data)


def enrollment_state(data: dict, now: "datetime | None" = None) -> dict:
    """Whether new machines may register right now, when that ends, and where the state came from."""
    mode, window = _enroll_settings()
    now = now or datetime.now(timezone.utc)
    out = {"open": False, "until": None, "mode": mode, "window_min": window, "source": "setting"}
    ov = (data.get("global") or {}).get("enrollment") or {}
    until = _enroll_parse(ov.get("until"))
    set_at = _enroll_parse(ov.get("set_at"))
    # In auto mode a manual open/close lasts only until the next manager start.
    fresh = mode != "auto" or (set_at is not None and _enroll_boot_at is not None and set_at >= _enroll_boot_at)
    if ov.get("mode") == mode and fresh:
        if ov.get("state") == "closed":
            out["source"] = "manual"
            return out
        if ov.get("state") == "open" and until is not None and until > now:
            out.update(open=True, until=until.isoformat(), source="manual")
            return out
    if mode == "open":
        out["open"] = True
    elif mode == "auto" and _enroll_boot_until is not None and _enroll_boot_until > now:
        out.update(open=True, until=_enroll_boot_until.isoformat(), source="startup")
    return out


def _agents_enrollment():
    """Admin: open (or extend by one window) / close enrollment for new machines."""
    deny = _deps.require_admin()
    if deny is not None:
        return deny
    body = flask_request.get_json(force=True, silent=True) or {}
    action = body.get("action")
    if action not in ("open", "close"):
        return jsonify({"ok": False, "error": "action must be open or close"}), 400
    mode, window = _enroll_settings()
    now = datetime.now(timezone.utc)
    with _agents_lock:
        data = load_agents()
        g = data.setdefault("global", {})
        if action == "close":
            g["enrollment"] = {"state": "closed", "until": None, "mode": mode, "set_at": now.isoformat()}
        else:
            cur = enrollment_state(data, now)
            base = _enroll_parse(cur["until"]) if cur["open"] else None
            start = base if base is not None and base > now else now
            g["enrollment"] = {"state": "open", "mode": mode, "set_at": now.isoformat(),
                               "until": (start + timedelta(minutes=window)).isoformat()}
        save_agents(data)
        state = enrollment_state(data, now)
    log.info("agent enrollment %s by %s: open=%s until=%s",
             action, flask_request.remote_addr, state["open"], state["until"])
    return jsonify({"ok": True, "enrollment": state})


def _agents_register():
    """No-auth endpoint: agent posts its identity, gets back agent_id + status."""
    remote = flask_request.remote_addr or ""
    if (flask_request.content_length or 0) > _REG_MAX_BODY \
            or len(flask_request.get_data(cache=True)) > _REG_MAX_BODY:
        return jsonify({"ok": False, "error": "request body too large"}), 413
    if _reg_rate_limited(remote):
        return jsonify({"ok": False,
                        "error": "too many registrations from this address; try again in a minute"}), 429
    try:
        body = flask_request.get_json(force=True) or {}
    except Exception:
        return jsonify({"ok": False, "error": "invalid JSON"}), 400
    problem = _validate_registration(body)
    if problem:
        return jsonify({"ok": False, "error": problem}), 400

    hostname = (body.get("hostname") or "").strip()
    os_ = (body.get("os") or "").strip()
    if not hostname or os_ not in ("linux", "macos"):
        return jsonify({"ok": False, "error": "hostname + valid os required"}), 400

    bind_url = body.get("bind_url", "")
    fingerprint = body.get("fingerprint", "")

    with _agents_lock:
        data = load_agents()
        # Re-registration: a record for the same (hostname, os) that the caller
        # re-authenticates to (prior bearer token or fingerprint) is updated in place.
        auth_header = flask_request.headers.get("Authorization", "")
        supplied_tok = ""
        if auth_header.startswith("Bearer "):
            supplied_tok = auth_header[len("Bearer "):].strip()
        matches = [(aid, a) for aid, a in data["agents"].items()
                   if a.get("hostname") == hostname and a.get("os") == os_]
        existing = None
        tok_ok = False
        reauth_factor = None
        for aid, agent in matches:
            stored_tok = agent.get("token") or ""
            tok_ok = bool(stored_tok) and bool(supplied_tok) and _hmac.compare_digest(supplied_tok.encode(), stored_tok.encode())
            reauth_factor = _agent_reauth_factor(agent, fingerprint)
            if tok_ok or reauth_factor is not None:
                existing = (aid, agent)
                break
        if existing:
            agent_id, agent = existing
            agent["bind_url"] = bind_url
            agent["fingerprint"] = fingerprint or agent.get("fingerprint") or ""
            agent["version"] = body.get("version", agent.get("version"))
            if fingerprint:
                agent["fp_version"] = agent["version"]
            agent["description"] = body.get("description", agent.get("description"))
            agent["capabilities"] = body.get("capabilities", agent.get("capabilities"))
            agent["agent_user"] = body.get("agent_user", agent.get("agent_user"))
            agent["role"] = body.get("role", agent.get("role"))
            agent["image_gen_port"] = body.get("image_gen_port", agent.get("image_gen_port"))
            # registered_from follows the source of a token- or
            # fingerprint-authenticated re-registration.
            agent["registered_from"] = remote or agent.get("registered_from") or ""
            agent["last_register"] = datetime.now(timezone.utc).isoformat()
            data["agents"][agent_id] = agent
            save_agents(data)
            log.info("agent re-registered: id=%s hostname=%s status=%s auth=%s",
                     agent_id, hostname, agent.get("status"),
                     "tok" if tok_ok else reauth_factor)
            return jsonify({
                "ok": True,
                "agent_id": agent_id,
                "status": agent.get("status", "pending"),
                "approval_url": f"/?tab=admin#agent={agent_id}",
                **({"token": agent["token"]} if agent.get("status") == "approved" and agent.get("token") else {}),
            })

        problem = _registration_gate_problem()
        if problem:
            log.warning("agent registration refused: enrollment secret %s (hostname=%s from=%s)",
                        "missing" if problem == "missing" else "wrong", hostname, remote)
            return jsonify({"ok": False,
                            "error": "enrollment secret missing or wrong; install the agent with "
                                     "the current secret shown on Admin › Agents",
                            "code": "enrollment_secret"}), 403

        # An approved or disabled record owns the hostname; pending ones do not,
        # so a fresh registration may sit beside them until an admin picks one.
        blocking = next(((aid, a) for aid, a in matches if a.get("status") != "pending"), None)
        if blocking:
            agent_id, agent = blocking
            log.warning("agent re-registration rejected: id=%s hostname=%s remote=%s (no matching token/fp)",
                        agent_id, hostname, remote)
            return jsonify({
                "ok": False,
                "error": "re-registration requires matching token or fingerprint",
                "agent_id": agent_id,
                "status": agent.get("status", "pending"),
            }), 403

        # Unless approved outright, the same address registering the same hostname
        # again gets its waiting record back unchanged instead of a second row.
        auto_approve = direct_local_caller(remote, flask_request.headers)
        repeat = None if auto_approve else next(
            ((aid, a) for aid, a in matches if (a.get("registered_from") or "") == remote), None)
        if repeat:
            agent_id, agent = repeat
            log.info("agent registration repeated while pending: id=%s hostname=%s remote=%s",
                     agent_id, hostname, remote)
            return jsonify({
                "ok": True,
                "agent_id": agent_id,
                "status": "pending",
                "approval_url": f"/?tab=admin#agent={agent_id}",
            })

        # A direct registration from this host is approved; every other caller
        # lands in "pending" for manual approval.
        if not auto_approve:
            if not enrollment_state(data)["open"]:
                log.info("agent registration refused: enrollment closed (hostname=%s from=%s)",
                         hostname, remote)
                return jsonify({"ok": False,
                                "error": "enrollment is closed; open it in Admin › Agents "
                                         "(Open enrollment) and the agent registers on its next try",
                                "retry_after_s": _ENROLL_RETRY_AFTER_S}), 503, \
                    {"Retry-After": str(_ENROLL_RETRY_AFTER_S)}
            pending = [a for a in data["agents"].values() if a.get("status") == "pending"]
            same_addr = sum(1 for a in pending if (a.get("registered_from") or "") == remote)
            if len(pending) >= _REG_PENDING_MAX or same_addr >= _REG_PENDING_PER_ADDR:
                log.warning("agent registration refused: pending cap reached (total=%d from=%s same_addr=%d)",
                            len(pending), remote, same_addr)
                return jsonify({"ok": False,
                                "error": "too many registrations are waiting for approval; "
                                         "approve or delete some in Admin › Agents"}), 429

        agent_id = str(_uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        token = _secrets.token_hex(32) if auto_approve else None
        agent = {
            "agent_id": agent_id,
            "hostname": hostname,
            "os": os_,
            "role": body.get("role", "auto"),
            "bind_url": bind_url,
            "fingerprint": fingerprint,
            "description": body.get("description", ""),
            "capabilities": body.get("capabilities", {}),
            "agent_user": body.get("agent_user", ""),
            "version": body.get("version", ""),
            "fp_version": body.get("version", ""),
            "image_gen_port": body.get("image_gen_port"),
            "status": "approved" if auto_approve else "pending",
            "token": token,
            "first_seen": now,
            "last_register": now,
            "last_heartbeat": None,
            "approved_at": now if auto_approve else None,
            "approved_by": "auto-local" if auto_approve else None,
            "registered_from": remote,
        }
        data["agents"][agent_id] = agent
        save_agents(data)

    log.info("agent registered: id=%s hostname=%s os=%s status=%s",
             agent_id, hostname, os_, agent["status"])
    out = {
        "ok": True,
        "agent_id": agent_id,
        "status": agent["status"],
        "approval_url": f"/?tab=admin#agent={agent_id}",
    }
    if auto_approve:
        out["token"] = token
    return jsonify(out)


# First agent version whose fingerprint is a per-install secret.
FP_REAUTH_FROM_VERSION = "v2026.08.16-1"


def _agent_reauth_factor(agent: dict, supplied_fp: str) -> "str | None":
    """"fp" when the supplied fingerprint matches the stored one, else None. A fingerprint
    stored by a pre-FP_REAUTH_FROM_VERSION agent never re-authenticates."""
    key = _version_key(agent["fp_version"] if "fp_version" in agent else agent.get("version"))
    if key is not None and key < _FP_REAUTH_KEY:
        return None
    stored_fp = agent.get("fingerprint") or ""
    if not (isinstance(stored_fp, str) and isinstance(supplied_fp, str) and stored_fp and supplied_fp):
        return None
    return "fp" if _hmac.compare_digest(supplied_fp.encode(), stored_fp.encode()) else None


def _agents_get_status(agent_id: str):
    """No-auth endpoint: agents poll this until approved. Returns the token only
    when the X-Agent-Fingerprint header re-authenticates the caller."""
    data = load_agents()
    agent = data.get("agents", {}).get(agent_id)
    if not agent:
        return jsonify({"ok": False, "error": "unknown agent"}), 404
    out = {"ok": True, "status": agent.get("status")}
    if agent.get("status") == "approved" and agent.get("token"):
        supplied_fp = (flask_request.headers.get("X-Agent-Fingerprint") or "").strip()
        if _agent_reauth_factor(agent, supplied_fp):
            out["token"] = agent["token"]
    return jsonify(out)


def _agents_whoami():
    """Token-cache validation endpoint for the agent."""
    tok = bearer_from_request()
    agent = agent_by_token(tok or "")
    if not agent:
        return jsonify({"ok": False, "error": "invalid token or not approved"}), 401
    return jsonify({
        "ok": True,
        "agent_id": agent["agent_id"],
        "status": agent["status"],
        "hostname": agent["hostname"],
    })


_TARBALL_BUILD_TIMEOUT_S = 120


def _build_agent_tarball_bytes() -> bytes:
    """Build a tar.gz of <repo>/agent/ into memory (buffered so it can be signed)."""
    agent_dir = Path(__file__).resolve().parents[2] / "agent"
    if not agent_dir.is_dir():
        raise FileNotFoundError(f"agent/ not found at {agent_dir}")
    try:
        proc = subprocess.run(
            ["tar", "-czf", "-",
             "--exclude=__pycache__", "--exclude=*.pyc",
             "--exclude=venv", "--exclude=.pytest_cache",
             "agent"],
            cwd=str(agent_dir.parent),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=_TARBALL_BUILD_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"tar did not finish within {_TARBALL_BUILD_TIMEOUT_S}s")
    if proc.returncode != 0:
        raise RuntimeError(f"tar failed: {proc.stderr.decode('utf-8', 'replace')[:200]}")
    return proc.stdout


def _sign_tarball(tgz: bytes, ca_key) -> str:
    """RSA-PKCS1v15/SHA-256 sign the tarball bytes with the CA key; base64 result."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    sig = ca_key.sign(tgz, padding.PKCS1v15(), hashes.SHA256())
    return base64.b64encode(sig).decode("ascii")


def _agent_tarball():
    """Serve a freshly-built, CA-signed tarball of <repo>/agent/ to an approved agent.
    Agent bearer auth; the agent's install.sh hits this on --update so the
    manager (not GitHub) is the source of truth. Private repo stays private,
    no GitHub credentials needed on agent hosts."""
    tok = bearer_from_request()
    agent = agent_by_token(tok or "")
    if not agent:
        return jsonify({"ok": False, "error": "invalid token or not approved"}), 401

    try:
        tgz = _build_agent_tarball_bytes()
    except FileNotFoundError as e:
        log.error("agent tarball build failed: %s", e)
        return jsonify({"ok": False, "error": "agent/ source directory missing"}), 500
    except Exception as e:
        log.error("agent tarball build failed: %s", e)
        return jsonify({"ok": False, "error": "tarball build failed"}), 500

    try:
        _ca_cert, ca_key, _pki = _deps.pki_ensure_ca()
        sig_b64 = _sign_tarball(tgz, ca_key)
    except Exception as e:
        log.error("agent tarball signing failed: %s", e)
        return jsonify({"ok": False, "error": "tarball signing unavailable"}), 500

    log.info("agent tarball → agent:%s host=%s bytes=%d",
             str(agent.get("agent_id") or "")[:8], agent.get("hostname"), len(tgz))
    return Response(tgz, mimetype="application/gzip", headers={
        "Content-Disposition": "attachment; filename=agent.tar.gz",
        "Cache-Control": "no-store",
        "X-Agent-Tarball-Sig": sig_b64,
        "X-Agent-Tarball-Sig-Alg": "rsa-pkcs1-sha256",
    })


def _swap_url_host(url: str, host: str) -> str:
    """Replace url's host, preserving scheme+port; IPv6 hosts get bracketed.
    A malformed url/port returns the url unchanged (never raises)."""
    from urllib.parse import urlsplit, urlunsplit
    try:
        p = urlsplit(url)
        port = p.port or 8081
    except ValueError:
        return url
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return urlunsplit((p.scheme or "http", f"{host}:{port}", "", "", ""))


def _agents_heartbeat():
    """Bearer-auth endpoint: agent posts liveness + state."""
    tok = bearer_from_request()
    agent = agent_by_token(tok or "")
    if not agent:
        # Reject distinctly so the agent can clear its approved flag.
        return jsonify({"ok": False, "error": "invalid token or not approved"}), 401
    try:
        body = flask_request.get_json(force=True) or {}
    except Exception:
        body = {}
    global _hb_last_flush_at
    with _agents_lock:
        data = load_agents()
        live = data["agents"].get(agent["agent_id"])
        if live:
            prev_version = live.get("version")
            now_utc = datetime.now(timezone.utc)
            live["last_heartbeat"] = now_utc.isoformat()
            live["last_heartbeat_data"] = {
                "collection_enabled": body.get("collection_enabled"),
                "llama_state": body.get("llama_state"),
                "samples_posted": body.get("samples_posted"),
                "tls_expires_at": body.get("tls_expires_at"),
                # Agent clock minus manager clock, from the heartbeat's own `ts` (#1091).
                "clock_skew_s": clock_skew_s(body.get("ts"), now_utc),
                # True when the agent reports its MANAGER_URL is https — pairs
                # with bind_url scheme in /api/admin/system-health to drive the
                # admin tab's bidirectional-TLS indicator.
                "control_channel_tls": bool(body.get("control_channel_tls")),
                **_hb_role_fields(body),
                **_hb_gpu_fields(body),
            }
            # Refresh the version from each heartbeat so the admin tab
            # reflects post-self-update reality without waiting for the
            # next full re-registration.
            v = body.get("version")
            version_changed = bool(v and isinstance(v, str) and v != prev_version)
            if version_changed:
                live.setdefault("fp_version", prev_version)
                live["version"] = v
            # Capabilities ride along too, so a /config/reload that enables a
            # provider is honoured by the ingest gate within one heartbeat.
            caps = body.get("capabilities")
            if isinstance(caps, dict) and caps != live.get("capabilities"):
                live["capabilities"] = caps
                version_changed = True  # material change: flush now
            data["agents"][agent["agent_id"]] = live
            # load_agents returns the cached dict, so the mutations above are
            # already visible to in-process liveness reads without a write.
            # Flush to disk only on a material change or once per interval.
            now_mono = time.monotonic()
            if version_changed or (now_mono - _hb_last_flush_at) >= _HB_FLUSH_MIN_INTERVAL_S:
                save_agents(data)
                _hb_last_flush_at = now_mono
        auth_disabled = bool(data.get("global", {}).get("auth_disabled", False))
        llama_state = body.get("llama_state")
        if agent["agent_id"] == default_agent_id_for("llama") and llama_state in ("awake", "sleeping"):
            _deps.set_llama_awake(llama_state == "awake")
    if stream_links is not None:
        stream_links.agent_seen(agent["agent_id"], body.get("boot"), body.get("open_links"))

    desc = agent.get("description") or ""
    log.info(
        "heartbeat agent:%s host=%s%s ip=%s collection=%s llama_state=%s samples=%s",
        agent["agent_id"][:8],
        agent.get("hostname"),
        f" desc={desc!r}" if desc else "",
        flask_request.remote_addr,
        body.get("collection_enabled"),
        body.get("llama_state"),
        body.get("samples_posted"),
    )
    tls_block = _maybe_issue_tls_bundle(agent, body)

    # Rewrite a loopback-configured AE URL to whatever hostname the
    # agent used to reach the manager — sending "localhost:8081" to a
    # remote agent would point it at its own machine.
    ae_url_for_agent = _deps.rewrite_loopback_host(
        _deps.alarm_engine_url() or "",
        _deps.request_host_no_port(),
    )
    # Docker/NAT: agents can't resolve a compose-internal AE host. If the
    # operator declared public host(s), advertise the AE at one (same port),
    # preferring the host this agent used to reach the manager (multi-homed).
    pubs = _deps.manager_public_hosts()
    if pubs and ae_url_for_agent:
        req = _deps.request_host_no_port()
        ae_url_for_agent = _swap_url_host(ae_url_for_agent, req if req in pubs else pubs[0])
    # When the alarm engine serves TLS, advertise it as https:// so the agent
    # upgrades its metric push (it verifies the AE cert against the same CA).
    if bool(_deps.settings.alarm_engine.tls_enabled) and ae_url_for_agent.startswith("http://"):
        ae_url_for_agent = "https://" + ae_url_for_agent[len("http://"):]

    # Advertise the manager's HTTPS URL so an approved agent (which holds our
    # CA) can auto-upgrade its control channel from http://:5000 to TLS. Built
    # from the host the agent actually used + the configured tls_port; blank
    # when TLS is disabled. The agent probes it before switching, so a wrong
    # value can't strand the heartbeat.
    manager_https_url_ = manager_https_url()

    return jsonify({
        "ok": True,
        "auth_disabled": auth_disabled,
        "manager_secret": _agent_stream_key(agent["agent_id"]).hex(),
        # Agents consume this on first heartbeat after process start and
        # ignore subsequent values — restart picks up later changes.
        "alarm_engine_url": ae_url_for_agent,
        "manager_https_url": manager_https_url_,
        # Shared ingest token for the alarm engine's metric POST routes. Blank
        # when ingest auth is off; agents attach it as the bearer on their
        # BufferedMetricClient pushes. Read live so a rotation propagates on the
        # next heartbeat (≤60s) without a manager restart. ingest_token_for_agent
        # normalizes the "REPLACE_ME" placeholder to blank — same set the AE's
        # require_ingest_token treats as "ingest open" — so agents never POST
        # a meaningless bearer when the operator hasn't filled it in.
        "ingest_token": ingest_token_for_agent(),
        # The list of providers this agent is the default for — agents read
        # this to decide whether to publish state-change broadcasts as the
        # provider's "default" agent. PR2: agents fall back to is_primary_llama
        # when default_for is missing (old manager). is_primary_llama is kept
        # forever as a one-bit back-compat signal — see plan §Heartbeat ack.
        "default_for": _default_for_agent(data, agent["agent_id"]),
        "is_primary_llama": bool(
            (data.get("global", {}) or {}).get("default_llama_id") == agent["agent_id"]
            or (data.get("global", {}) or {}).get("primary_llama_id") == agent["agent_id"]
        ),
        "tls": tls_block,
    })


def _version_key(v: "str | None") -> "tuple[int, int, int, int] | None":
    """Sortable key for vYYYY.MM.DD-N agent versions; None when unparseable."""
    m = _re.match(r"^v?(\d{4})\.(\d{2})\.(\d{2})-(\d+)$", str(v or "").strip())
    if not m:
        return None
    return tuple(int(x) for x in m.groups())  # type: ignore[return-value]


_FP_REAUTH_KEY = _version_key(FP_REAUTH_FROM_VERSION)


def agent_update_available(cur: "str | None", latest: "str | None") -> bool:
    """True only when `latest` is strictly newer than `cur` — a manager
    holding an older agent copy must not offer a downgrade as an update.
    Unparseable versions fall back to plain inequality."""
    if not cur or not latest:
        return False
    ck, lk = _version_key(cur), _version_key(latest)
    if ck is not None and lk is not None:
        return lk > ck
    return cur != latest


def _agents_list():
    deny = _deps.require_admin()
    if deny is not None:
        return deny
    data = load_agents()
    latest = _deps.latest_agent_version()
    _deps.refresh_infra_versions()
    # Redact tokens — admin UI doesn't need them after approval flow.
    hid = (data.get("global") or {}).get("host_agent_id") or None
    # Auto-detected = the manager already resolves its host agent by hostname
    # (bare metal), so the "manager host" toggle is unnecessary and hidden.
    host_auto_detected = bool(hostname_matched_agent_id()) and not hid
    safe = []
    for agent in data.get("agents", {}).values():
        a = dict(agent)
        if a.get("token"):
            a["token"] = "<redacted>"
        a["liveness"] = agent_liveness(agent)
        if hold_until(agent) is None:
            for k in _HOLD_KEYS:
                a.pop(k, None)
        # Convenience flag for the admin tab — true iff the manager's local
        # copy is strictly newer than the agent's reported version.
        a["update_available"] = agent_update_available(a.get("version"), latest)
        a["is_host_agent"] = bool(a.get("agent_id") and a.get("agent_id") == hid)
        a["colocated_infra"] = colocated_infra(agent, hid)
        # Power-arbiter snapshot from this agent's latest llama sample (#966).
        _llama = (((provider_state.STORE.get("llama", a.get("agent_id")) or {})
                   .get("sample") or {}).get("llama") or {})
        a["power"] = _llama.get("power") if isinstance(_llama.get("power"), dict) else None
        safe.append(a)
    return jsonify({
        "agents": safe,
        "global": data.get("global", {"auth_disabled": False}),
        "enrollment": enrollment_state(data),
        "enrollment_secret_required": bool(enrollment_secret()),
        "ca_fingerprint": ca_fingerprint(),
        "manager_https_url": manager_https_url(),
        "host_auto_detected": host_auto_detected,
        "latest_agent_version": latest,
        "manager_version": _deps.version,
        "collect_interval_s": _deps.get_interval(),
        # Pool-picker providers, for the admin pool/pins provider chips.
        "pool_providers": [
            {"name": n, "label": spec.label, "pin_key": spec.pin_dict_key}
            for n in providers.pool_provider_names()
            if (spec := providers.get(n))
        ],
        # All registered providers, for the admin primary checkboxes,
        # view-dashboard buttons, and provider→sub-tab jump routing.
        "providers": [
            {"name": spec.name, "label": spec.label,
             "capability_key": spec.capability_key,
             "sub_tab": (spec.sub_tab_keys[0] if spec.sub_tab_keys else spec.name)}
            for n in providers.names()
            if (spec := providers.get(n))
        ],
    })


def _agents_approve(agent_id: str):
    deny = _deps.require_admin()
    if deny is not None:
        return deny
    with _agents_lock:
        data = load_agents()
        agent = data["agents"].get(agent_id)
        if not agent:
            return jsonify({"ok": False, "error": "unknown agent"}), 404
        if not agent.get("token"):
            agent["token"] = _secrets.token_hex(32)
        agent["status"] = "approved"
        agent["approved_at"] = datetime.now(timezone.utc).isoformat()
        agent["approved_by"] = flask_request.remote_addr
        data["agents"][agent_id] = agent
        # Auto-promote the first approved capability holder to primary
        # so a fresh split install actually shows data on the dashboard
        # without a follow-up "set primary" click. Skipped when an
        # existing primary or pool is already in place — the operator
        # gets to make the call once more than one capable agent shows up.
        glob = data.setdefault("global", {})
        caps = agent.get("capabilities") or {}
        auto_promoted = []
        for name in providers.names():
            spec = providers.get(name)
            cap = spec.capability_key if spec else name
            if not caps.get(cap):
                continue
            if glob.get(f"default_{name}_id") or glob.get(f"primary_{name}_id"):
                continue
            # Pool-picker providers: an existing pool also counts as "set".
            if spec and spec.default_picker == "pool" and glob.get(f"{name}_pool"):
                continue
            _set_provider_default(glob, name, agent_id)
            auto_promoted.append(name)
        save_agents(data)
    log.info("agent approved by %s: id=%s hostname=%s%s",
             flask_request.remote_addr, agent_id, agent.get("hostname"),
             f"; auto-primary={'+'.join(auto_promoted)}" if auto_promoted else "")
    return jsonify({"ok": True, "status": "approved",
                    "auto_primary": auto_promoted})


def _agents_disable(agent_id: str):
    deny = _deps.require_admin()
    if deny is not None:
        return deny
    with _agents_lock:
        data = load_agents()
        agent = data["agents"].get(agent_id)
        if not agent:
            return jsonify({"ok": False, "error": "unknown agent"}), 404
        agent["status"] = "disabled"
        data["agents"][agent_id] = agent
        save_agents(data)
    provider_state.STORE.evict(agent_id)
    log.warning("agent disabled by %s: id=%s", flask_request.remote_addr, agent_id)
    return jsonify({"ok": True, "status": "disabled"})


# Called with the agent id after a successful delete (#1009); set by the manager.
on_agent_deleted: "Optional[Callable[[str], None]]" = None


def _agents_delete(agent_id: str):
    deny = _deps.require_admin()
    if deny is not None:
        return deny
    with _agents_lock:
        data = load_agents()
        if agent_id in data.get("agents", {}):
            del data["agents"][agent_id]
            # Cascade-clean every global reference; a reconcile error must
            # not abort the delete + save.
            with best_effort("agent delete: reconcile refs", log=log):
                _reconcile_agent_refs(data)
            save_agents(data)
    provider_state.STORE.evict(agent_id)
    with _dial_pref_lock:
        _dial_pref.pop(agent_id, None)
    if on_agent_deleted is not None:
        with best_effort("agent delete: on_agent_deleted hook", log=log):
            on_agent_deleted(agent_id)
    log.warning("agent deleted by %s: id=%s", flask_request.remote_addr, agent_id)
    return jsonify({"ok": True})


def _agents_set_primary(agent_id: str):
    """Mark an approved agent as primary for a registered provider.
    Body: {"kind": <provider name>, "set": true|false}"""
    deny = _deps.require_admin()
    if deny is not None:
        return deny
    body = flask_request.get_json(force=True) or {}
    kind = body.get("kind")
    if kind not in providers.names():
        allowed = ", ".join(f"'{n}'" for n in providers.names())
        return jsonify({"ok": False, "error": f"kind must be one of {allowed}"}), 400
    set_flag = bool(body.get("set", True))
    with _agents_lock:
        data = load_agents()
        agent = data["agents"].get(agent_id)
        if not agent:
            return jsonify({"ok": False, "error": "unknown agent"}), 404
        if set_flag:
            if agent.get("status") != "approved":
                return jsonify({"ok": False, "error": "agent not approved"}), 400
            caps = agent.get("capabilities", {}) or {}
            if not caps.get(kind):
                return jsonify({"ok": False,
                                "error": f"agent does not advertise {kind} capability"}), 400
            _set_provider_default(data.setdefault("global", {}), kind, agent_id)
        else:
            _set_provider_default(data.setdefault("global", {}), kind, "")
        save_agents(data)
    log.info("primary_%s_id %s by %s: agent=%s hostname=%s",
             kind, "set" if set_flag else "cleared",
             flask_request.remote_addr, agent_id, agent.get("hostname"))
    return jsonify({
        "ok": True,
        "primary": data.get("global", {}).get(f"primary_{kind}_id") or None,
    })


def _agents_set_host(agent_id: str):
    """Designate (or clear) the manager's host agent — the approved agent on
    the manager's own host. Body: {"set": true|false}. Persisted as
    global.host_agent_id so self_agent_id()/colocated_infra() resolve the
    manager-host metrics + version pills even under Docker."""
    deny = _deps.require_admin()
    if deny is not None:
        return deny
    set_flag = bool((flask_request.get_json(force=True) or {}).get("set", True))
    with _agents_lock:
        data = load_agents()
        glob = data.setdefault("global", {})
        if set_flag:
            agent = data.get("agents", {}).get(agent_id)
            if not agent:
                return jsonify({"ok": False, "error": "unknown agent"}), 404
            if agent.get("status") != "approved":
                return jsonify({"ok": False, "error": "agent not approved"}), 400
            glob["host_agent_id"] = agent_id
        elif glob.get("host_agent_id") == agent_id:
            glob.pop("host_agent_id", None)
        save_agents(data)
    log.info("host_agent_id %s by %s: agent=%s",
             "set" if set_flag else "cleared", flask_request.remote_addr, agent_id)
    return jsonify({"ok": True,
                    "host_agent_id": (data.get("global") or {}).get("host_agent_id") or None})


def _agents_push_llama_state(agent_id: str):
    tok = bearer_from_request()
    agent = agent_by_token(tok or "")
    if not agent or agent["agent_id"] != agent_id:
        return jsonify({"ok": False, "error": "invalid token"}), 401
    body = flask_request.get_json(force=True) or {}
    state = (body.get("state") or "").lower()
    if state not in ("awake", "sleeping"):
        return jsonify({"ok": False, "error": "state must be 'awake' or 'sleeping'"}), 400

    if default_agent_id_for("llama") != agent_id:
        # Not the primary — return 200 so the agent doesn't retry, but
        # don't touch the interval. Pool-driven multi-host support
        # could lift this restriction later.
        return jsonify({"ok": True, "applied": False, "reason": "not primary llama"}), 200

    _deps.set_llama_awake(state == "awake")
    return jsonify({"ok": True, "applied": True, "state": state, "interval": _deps.get_interval()})


def set_pool_membership(agent_id: str, provider: str, in_pool: bool,
                        position: "int | None" = None
                        ) -> "tuple[bool, str | None, list | None, str | None]":
    """Add/remove/reorder agent_id in <provider>_pool; shared by the pool
    route and the autopilot executor. Returns (ok, error, pool, hostname)."""
    spec = providers.get(provider)
    cap = spec.capability_key if spec else provider
    pool_key = f"{provider}_pool"

    with _agents_lock:
        data = load_agents()
        agent = data["agents"].get(agent_id)
        # Removal is allowed for ids no longer in the registry (dangling pool
        # entries); only additions require a real, capable, approved agent.
        if in_pool:
            if not agent:
                return False, "unknown agent", None, None
            caps = agent.get("capabilities", {}) or {}
            if not caps.get(cap):
                return False, f"agent does not advertise {cap} capability", None, None
            if agent.get("status") != "approved":
                return False, "agent not approved", None, None

        glob = data.setdefault("global", {})
        pool = list(glob.get(pool_key) or [])
        # Remove if present, then re-add at target index — handles both
        # add (was absent) and re-order (was present) in one path.
        if agent_id in pool:
            pool.remove(agent_id)
        if in_pool:
            if isinstance(position, int) and 0 <= position <= len(pool):
                pool.insert(position, agent_id)
            else:
                pool.append(agent_id)
        glob[pool_key] = pool
        save_agents(data)

    return True, None, pool, (agent or {}).get("hostname")


def _agents_set_pool(agent_id: str, provider: str):
    deny = _deps.require_admin()
    if deny is not None:
        return deny
    body = flask_request.get_json(force=True) or {}
    in_pool = bool(body.get("in_pool", True))
    position = body.get("position")

    ok, err, pool, hostname = set_pool_membership(agent_id, provider, in_pool, position)
    if not ok:
        status = 404 if err == "unknown agent" else 400
        return jsonify({"ok": False, "error": err}), status

    pool_key = f"{provider}_pool"
    log.info("%s %s by %s: agent=%s host=%s; pool=%s",
             pool_key, "add/move" if in_pool else "remove",
             flask_request.remote_addr, agent_id, hostname, pool)
    return jsonify({"ok": True, pool_key: pool})


_HOLD_KEYS = ("hold_until", "hold_reason", "hold_loaded")


def _hold_loaded(agent_id: str, caps: dict) -> dict:
    """{provider: [models]} the host's latest samples show loaded; {} when unreadable."""
    try:
        import autopilot  # type: ignore[import-not-found]  # sibling; imports this module
        return autopilot.loaded_now(agent_id, caps)
    except Exception as e:
        log.warning("hold: loaded models of %s unreadable: %s", agent_id, e)
        return {}


def _agents_hold(agent_id: str):
    """POST sets a hold ending minutes from now, replacing any earlier end ({minutes, reason});
    DELETE clears it."""
    deny = _deps.require_admin()
    if deny is not None:
        return deny
    if flask_request.method == "DELETE":
        with _agents_lock:
            data = load_agents()
            agent = data["agents"].get(agent_id)
            if not agent:
                return jsonify({"ok": False, "error": "unknown agent"}), 404
            had = hold_until(agent) is not None
            if any(k in agent for k in _HOLD_KEYS):
                for k in _HOLD_KEYS:
                    agent.pop(k, None)
                save_agents(data)
        log.info("agent hold cleared by %s: agent=%s host=%s",
                 flask_request.remote_addr, agent_id, agent.get("hostname"))
        return jsonify({"ok": True, "cleared": had})
    body = flask_request.get_json(silent=True)
    body = body if isinstance(body, dict) else {}
    minutes = body.get("minutes")
    if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) \
            or not 1 <= minutes <= HOLD_MAX_MIN:
        return jsonify({"ok": False, "error": f"minutes must be a number from 1 to {HOLD_MAX_MIN}"}), 400
    reason = body.get("reason") or ""
    if not isinstance(reason, str):
        return jsonify({"ok": False, "error": "reason must be text"}), 400
    reason = reason.strip()[:200]
    until = round(time.time() + float(minutes) * 60, 1)
    with _agents_lock:
        data = load_agents()
        agent = data["agents"].get(agent_id)
        if not agent:
            return jsonify({"ok": False, "error": "unknown agent"}), 404
        if hold_until(agent) is None:
            # A new hold records the models the host has loaded now.
            agent["hold_loaded"] = _hold_loaded(agent_id, agent.get("capabilities") or {})
        agent["hold_until"] = until
        agent["hold_reason"] = reason
        save_agents(data)
    log.info("agent hold set by %s: agent=%s host=%s minutes=%s reason=%r",
             flask_request.remote_addr, agent_id, agent.get("hostname"), minutes, reason)
    return jsonify({"ok": True, "hold_until": until,
                    "hold_until_iso": datetime.fromtimestamp(until, timezone.utc).isoformat(),
                    "hold_reason": reason})


def _agents_issue_cert(agent_id: str):
    deny = _deps.require_admin()
    if deny is not None:
        return deny

    data = load_agents()
    agent = (data.get("agents") or {}).get(agent_id)
    if not agent:
        return jsonify({"ok": False, "error": "unknown agent"}), 404
    if agent.get("status") != "approved":
        return jsonify({"ok": False, "error": "agent not approved"}), 400

    try:
        bundle = _build_and_sign_agent_cert(agent)
    except Exception:
        log.exception("cert issuance failed for agent %s", agent_id)
        return jsonify({"ok": False, "error": "certificate signing failed"}), 500
    if bundle is None:
        return jsonify({"ok": False, "error": "pki module unavailable"}), 500

    # Lightweight audit trail in the registry — record when we last
    # issued a cert for this agent so the admin tab can show staleness.
    # Unlike the heartbeat-driven issuer, this path deliberately does NOT
    # clear force_cert_reissue — that flag is heartbeat-consumed.
    with _agents_lock:
        data = load_agents()
        a = (data.get("agents") or {}).get(agent_id)
        if a is not None:
            a["last_cert_issued_at"] = datetime.now(timezone.utc).isoformat()
            save_agents(data)

    log.info("issued cert for agent %s (host=%s, expires=%s)",
             agent_id, agent.get("hostname"), bundle["expires_at"])
    return jsonify({
        "ok": True,
        "agent_id": agent_id,
        "cert_pem": bundle["cert_pem"],
        "key_pem":  bundle["key_pem"],
        "ca_pem":   bundle["ca_pem"],
        "expires_at": bundle["expires_at"],
    })


def mark_agents_for_cert_reissue() -> "list[dict]":
    """Set force_cert_reissue on every approved agent and persist it.

    Non-HTTP helper shared by the push-ca-to-agents admin view and the
    manager-import identity-restore flow. Returns the list of agents marked.
    """
    with _agents_lock:
        data = load_agents()
        agents = (data.get("agents") or {})
        marked: "list[dict]" = []
        for aid, a in agents.items():
            if a.get("status") != "approved":
                continue
            a["force_cert_reissue"] = True
            marked.append({"agent_id": aid,
                           "hostname": a.get("hostname") or "",
                           "bind_url": a.get("bind_url") or ""})
        if marked:
            save_agents(data)
    return marked


def _admin_push_ca_to_agents():
    """Force every approved agent to pull a fresh cert+key+CA bundle on its
    next heartbeat ack. Use after rotating the manager's internal CA — the
    agent's stored data/tls-ca.pem otherwise updates only at first issue,
    near-expiry rotation, or format-upgrade, none of which fire when the
    CA changes but the leaf cert is still valid. The flag is consumed by
    _maybe_issue_tls_bundle and cleared after the bundle is built; agents
    pick up the new bundle within one heartbeat (≤60s).

    No payload — admin auth alone authorizes the rotation. Returns the
    list of agents that were marked plus the manager's CA fingerprint so
    the operator can spot-check that everything pivots correctly afterward.
    """
    deny = _deps.require_admin()
    if deny is not None:
        return deny
    marked = mark_agents_for_cert_reissue()
    # CA fingerprint for the operator to verify against agent-side
    # tls-ca.pem after the heartbeat round-trip lands.
    ca_fp = ""
    with best_effort("push-ca: compute CA fingerprint", log=log):
        ca_path = (_deps.data_dir or Path(".")) / "internal-ca.crt"
        if ca_path.is_file():
            ca_fp = hashlib.sha256(ca_path.read_bytes()).hexdigest()
    log.warning("admin push-ca-to-agents by %s: marked %d approved agent(s) "
                "for cert-reissue on next heartbeat (CA fp=%s)",
                flask_request.remote_addr, len(marked), ca_fp[:16] or "?")
    return jsonify({
        "ok": True,
        "marked_count": len(marked),
        "marked": marked,
        "ca_fingerprint_sha256": ca_fp,
        "note": "Agents will receive the fresh bundle on their next "
                "heartbeat (≤60s). Watch /api/admin/system-health or the "
                "Admin → Agents page; the ↔ TLS badge confirms each agent "
                "has the new CA AND has re-probed the manager's HTTPS.",
    })


def _agents_stream_token(agent_id: str):
    """Issue a short-lived HMAC stream token for direct browser→agent SSE."""
    deny = _deps.require_admin()
    if deny is not None:
        return deny
    body = flask_request.get_json(force=True) or {}
    path = body.get("path") or ""
    if not path.startswith("/"):
        return jsonify({"ok": False, "error": "path must start with /"}), 400
    ttl = int(body.get("ttl", 300))
    ttl = max(30, min(900, ttl))
    data = load_agents()
    agent = data["agents"].get(agent_id)
    if not agent or agent.get("status") != "approved":
        return jsonify({"ok": False, "error": "unknown or unapproved agent"}), 404
    refused = plain_http_refusal(agent)
    if refused:
        return jsonify({"ok": False, "error": refused}), 409
    token = issue_stream_token(agent_id, path, ttl)
    return jsonify({
        "ok": True,
        "url": f"{browser_reachable_bind_url(agent)}{path}?token={token}",
        "expires_in": ttl,
    })


def _agents_collection(agent_id: str):
    deny = _deps.require_admin()
    if deny is not None:
        return deny
    body = flask_request.get_json(force=True) or {}
    enabled = bool(body.get("enabled", True))
    data = load_agents()
    agent = data["agents"].get(agent_id)
    if not agent or not agent.get("bind_url") or not agent.get("token"):
        return jsonify({"ok": False, "error": "unknown agent or missing token"}), 404
    r, tried, err = agent_request(
        "POST", agent, "/agent/collection",
        json={"enabled": enabled},
        headers={"Authorization": f"Bearer {agent['token']}"},
        timeout=5,
    )
    if r is None:
        log.warning("collection toggle: agent request failed: %s (tried=%s)", err, tried)
        return jsonify({"ok": False, "error": "upstream agent request failed", "tried": tried}), 502
    # Optimistically reflect the new state in the cached heartbeat data so
    # the admin UI flips the pause/resume button immediately. Without this
    # the button doesn't toggle until the next heartbeat (HEARTBEAT_INTERVAL_S,
    # currently 60s), leaving the user looking at a "Pause" button that
    # they just clicked.
    if r.ok:
        with _agents_lock:
            data2 = load_agents()
            agent2 = data2["agents"].get(agent_id)
            if agent2 is not None:
                hb = dict(agent2.get("last_heartbeat_data") or {})
                hb["collection_enabled"] = enabled
                agent2["last_heartbeat_data"] = hb
                save_agents(data2)
    return jsonify({"ok": r.ok, "status_code": r.status_code, "tried": tried,
                    "data": r.json() if r.ok else "upstream agent returned an error"})


def _agents_global():
    deny = _deps.require_admin()
    if deny is not None:
        return deny
    body = flask_request.get_json(force=True) or {}
    with _agents_lock:
        data = load_agents()
        data.setdefault("global", {})
        if "auth_disabled" in body:
            data["global"]["auth_disabled"] = bool(body["auth_disabled"])
        save_agents(data)
    log.info("global agent settings updated by %s: %s",
             flask_request.remote_addr, data.get("global"))
    return jsonify({"ok": True, "global": data.get("global", {})})


# ── Public: set_deps + register_routes ───────────────────────────────
def set_deps(ctx, *,
             request_host_no_port: Callable[[], str],
             rewrite_loopback_host: Callable[[str, str], str],
             manager_public_hosts: Callable[[], list],
             set_llama_awake: Callable[[bool], None],
             get_interval: Callable[[], int],
             latest_agent_version: Callable[[], Any],
             refresh_infra_versions: Callable[[], None],
             infra_version_get: Callable[[str], Any],
             hostname: str,
             loopback_hosts: "frozenset[str] | set[str]",
             pki_ensure_ca: Callable[[], Any]) -> None:
    """Populate cross-module dependencies. Call before register_routes.

    Shared deps come from `ctx` (app_context.Context); the explicit kwargs
    are the ones only the registry reads — heartbeat-ack assembly helpers,
    LLaMA wake/idle controls, the infra-version cache, and the PKI loader.
    """
    global AGENTS_FILE
    AGENTS_FILE = Path(ctx.data_dir) / "agents.json"
    # Tighten file mode on startup. Previously _save_agents never chmod'd, so
    # historical installs likely landed at umask-default 0644 — the chmod here
    # one-shot upgrades them at the next manager restart without waiting for
    # the next write to fire (which only happens on heartbeat / admin actions).
    if AGENTS_FILE.is_file():
        try:
            import os as _os
            _os.chmod(AGENTS_FILE, 0o600)
        except OSError as e:
            log.warning("could not chmod %s to 0o600: %s", AGENTS_FILE, e)
    _deps.settings = ctx.settings
    _deps.data_dir = Path(ctx.data_dir)
    _deps.version = ctx.version
    _deps.require_admin = ctx.require_admin
    _deps.admin_ip_allowed = ctx.admin_ip_allowed
    _deps.agent_admin_allow = ctx.agent_admin_allow
    _deps.alarm_engine_url = ctx.alarm_engine_url
    _deps.manager_secret = ctx.manager_secret
    _deps.request_host_no_port = request_host_no_port
    _deps.rewrite_loopback_host = rewrite_loopback_host
    _deps.manager_public_hosts = manager_public_hosts
    _deps.set_llama_awake = set_llama_awake
    _deps.get_interval = get_interval
    _deps.latest_agent_version = latest_agent_version
    _deps.refresh_infra_versions = refresh_infra_versions
    _deps.infra_version_get = infra_version_get
    _deps.hostname = hostname
    _deps.loopback_hosts = frozenset(loopback_hosts)
    _deps.pki_ensure_ca = pki_ensure_ca


def register_routes(app) -> None:
    """Wire all agent-registry routes into `app` and start the liveness watcher.

    Call once at startup, AFTER set_deps(). Routes registered:
      POST   /api/agents/register
      GET    /api/agents/<id>/status
      GET    /api/agents/whoami
      GET    /api/agent-tarball
      POST   /api/agents/heartbeat
      GET    /api/agents
      POST   /api/agents/<id>/approve
      POST   /api/agents/<id>/disable
      DELETE /api/agents/<id>
      POST   /api/agents/<id>/role-primary
      POST   /api/agents/<id>/llama-state
      POST   /api/agents/<id>/llama-pool
      POST   /api/agents/<id>/cert-bundle
      POST   /api/agents/<id>/hold, DELETE /api/agents/<id>/hold
      POST   /api/admin/push-ca-to-agents
      POST   /api/agents/<id>/stream-token
      POST   /api/agents/<id>/collection
      POST   /api/agents/global
    """
    app.add_url_rule("/api/agents/register", endpoint="agents_register",
                     view_func=_agents_register, methods=["POST"])
    app.add_url_rule("/api/agents/<agent_id>/status", endpoint="agents_get_status",
                     view_func=_agents_get_status, methods=["GET"])
    app.add_url_rule("/api/agents/whoami", endpoint="agents_whoami",
                     view_func=_agents_whoami, methods=["GET"])
    app.add_url_rule("/api/agent-tarball", endpoint="agent_tarball",
                     view_func=_agent_tarball, methods=["GET"])
    app.add_url_rule("/api/agents/heartbeat", endpoint="agents_heartbeat",
                     view_func=_agents_heartbeat, methods=["POST"])
    app.add_url_rule("/api/agents", endpoint="agents_list",
                     view_func=_agents_list, methods=["GET"])
    app.add_url_rule("/api/agents/<agent_id>/approve", endpoint="agents_approve",
                     view_func=_agents_approve, methods=["POST"])
    app.add_url_rule("/api/agents/<agent_id>/disable", endpoint="agents_disable",
                     view_func=_agents_disable, methods=["POST"])
    app.add_url_rule("/api/agents/<agent_id>", endpoint="agents_delete",
                     view_func=_agents_delete, methods=["DELETE"])
    app.add_url_rule("/api/agents/<agent_id>/role-primary", endpoint="agents_set_primary",
                     view_func=_agents_set_primary, methods=["POST"])
    app.add_url_rule("/api/agents/<agent_id>/host-role", endpoint="agents_set_host",
                     view_func=_agents_set_host, methods=["POST"])
    app.add_url_rule("/api/agents/<agent_id>/llama-state", endpoint="agents_push_llama_state",
                     view_func=_agents_push_llama_state, methods=["POST"])
    # One pool route per pool-picker provider, bound via functools.partial.
    for _pname in providers.pool_provider_names():
        app.add_url_rule(f"/api/agents/<agent_id>/{_pname}-pool",
                         endpoint=f"agents_set_{_pname}_pool",
                         view_func=functools.partial(_agents_set_pool, provider=_pname),
                         methods=["POST"])
    app.add_url_rule("/api/agents/<agent_id>/hold", endpoint="agents_hold",
                     view_func=_agents_hold, methods=["POST", "DELETE"])
    app.add_url_rule("/api/agents/<agent_id>/cert-bundle", endpoint="agents_issue_cert",
                     view_func=_agents_issue_cert, methods=["POST"])
    app.add_url_rule("/api/admin/push-ca-to-agents", endpoint="admin_push_ca_to_agents",
                     view_func=_admin_push_ca_to_agents, methods=["POST"])
    app.add_url_rule("/api/agents/<agent_id>/stream-token", endpoint="agents_stream_token",
                     view_func=_agents_stream_token, methods=["POST"])
    app.add_url_rule("/api/agents/<agent_id>/collection", endpoint="agents_collection",
                     view_func=_agents_collection, methods=["POST"])
    app.add_url_rule("/api/agents/global", endpoint="agents_global",
                     view_func=_agents_global, methods=["POST"])
    app.add_url_rule("/api/agents/enrollment", endpoint="agents_enrollment",
                     view_func=_agents_enrollment, methods=["POST"])

    start_enrollment_boot_window()
    threading.Thread(target=_agent_liveness_watcher, daemon=True,
                     name="agent-liveness-watcher").start()
    threading.Thread(target=_pending_sweep_loop, daemon=True,
                     name="agent-pending-sweep").start()
