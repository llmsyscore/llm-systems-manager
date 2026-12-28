"""vLLM provider — systemd lifecycle, Prometheus metrics, journal log, svcconfig, OpenAI passthrough, opt-in LoRA (bench + autotune live in vllm_tools.py)."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import ipaddress
import logging
import math
import os
import pwd
import re
import shlex
import socket
import subprocess
import threading
import time
import unicodedata
import warnings
from collections import deque
from pathlib import Path
from typing import Any, NamedTuple, Optional
from urllib.parse import urlsplit

import requests
from fastapi import Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from . import _shared
from . import llama_inventory
from . import residency
from . import run_conditions

# Minimal spec the agent's heartbeat body emits — see providers/llama.py.
PROVIDER_SPEC = {
    "name": "vllm",
    "capability_key": "vllm",
    "push_endpoint": "/api/remote/provider-state",
}

log = logging.getLogger("llm-systems-agent.providers.vllm")

_ctx = None

# Guards the detected, saved and key values below; not held over network or systemctl calls.
_settings_lock = threading.Lock()
# Detected values in use that Save can write, by config key.
_detected: dict[str, str] = {}
# Detected address in use that can change; Save leaves it out.
_unstable_url = ""
# Config keys written by Save since the config was loaded.
_saved_keys: set = set()
_last_det: dict[str, Any] = {}
_redetect_last: Optional[float] = None
# The configured API URL when the last detection pass found it on this computer, else ''.
_here_url = ""
# An API that stopped answering asks for one early pass; when the last such pass ran.
_early_due = False
_early_last: Optional[float] = None
# Whether the server has answered since the last lost connection.
_answered = False
# True from the loss of a server that had the key's permission, until a pass has checked the server again.
_permission_lost = False
# While that check is shown as under way: the first and the last lost connection.
_recheck_first = 0.0
_recheck_since: Optional[float] = None
# True from a lost connection until /v1/models answers or refuses again.
_after_loss = False
# How often a connection was lost, and that count when the last pass began; a pass that sees it change keeps
# no key and no trust.
_losses = 0
_pass_losses = 0
# When /v1/models first refused requests since it last answered or lost its connection.
_refused_since: Optional[float] = None


# The service _silent_state last asked systemd about afresh, and when.
_silent_seen: "tuple[str, float]" = ("", 0.0)
# How many starts, stops and restarts of the service by the agent are under way.
_actions = 0


class _Adopted(NamedTuple):
    """An API address that detection put in the config in memory, in place of the given one."""
    given: str
    url: str
    trusted: bool


# None while the address is the one that was loaded or saved.
_adopted: Optional[_Adopted] = None


class _FoundKey(NamedTuple):
    """A key read from a detected server, with the detection it came from. Kept in memory only."""
    key: str
    pid: Optional[int]
    facts: dict

    def source(self) -> tuple:
        return self.key, self.pid, self.facts["api_url"]


_found_key: Optional[_FoundKey] = None
# The detected key /v1/models refused last, with its server; not used again for that server process.
_refused_key: Optional[tuple] = None
# Keys used lately, hidden in texts after they are no longer in use. Kept in memory only.
_seen_keys: "deque[str]" = deque(maxlen=16)
# Whether the last /v1/models answer asked for an API key; None before the first one.
_needs_key: Optional[bool] = None

_residency_inputs: dict = {"models": [], "server": "unknown"}
# Last /v1/models answer: True ok, False failed, None not probed yet; and the first model it listed.
_api_ok: Optional[bool] = None
_served_model = ""

_vllm_session: Optional[requests.Session] = None
_vllm_session_lock = threading.Lock()


def set_context(ctx) -> None:
    """Sets the agent context; another config object starts detection over."""
    global _ctx, _unstable_url, _last_det, _redetect_last, _here_url, _early_due, _early_last
    global _found_key, _refused_key, _needs_key, _adopted, _silent_seen, _after_loss, _refused_since, _answered
    global _recheck_since, _permission_lost
    _remember_key(_configured_key())
    with _settings_lock:
        if getattr(_ctx, "config", None) is not getattr(ctx, "config", None):
            _detected.clear()
            _saved_keys.clear()
            _unstable_url, _last_det, _redetect_last = "", {}, None
            _here_url, _early_due, _early_last = "", False, None
            _found_key, _refused_key, _needs_key = None, None, None
            _adopted, _silent_seen, _after_loss, _refused_since, _answered = None, ("", 0.0), False, None, False
            _recheck_since, _permission_lost = None, False
        _ctx = ctx


def _require_ctx():
    if _ctx is None:
        raise RuntimeError("providers.vllm.set_context() not called")
    return _ctx


def _get_session() -> requests.Session:
    # Double-checked lazy init of the shared Session.
    global _vllm_session
    if _vllm_session is None:
        with _vllm_session_lock:
            if _vllm_session is None:
                _vllm_session = requests.Session()
    return _vllm_session


def _vllm_check_enabled() -> None:
    if not _require_ctx().config.VLLM_ENABLED:
        raise HTTPException(status_code=503, detail="vllm not enabled on this agent")


# ── Service name and API address ──────────────────────────────────────

def with_suffix(name: str) -> str:
    return name if not name or name.endswith(".service") else name + ".service"


def unit_name() -> str:
    """The configured service name with its .service suffix, '' when none is set."""
    return with_suffix((getattr(_require_ctx().config, "VLLM_SYSTEMD_UNIT", "") or "").strip())


def api_port(url: str) -> Optional[int]:
    """The TCP port of an API URL, the scheme's own port when it names none, None when unparseable."""
    try:
        parts = urlsplit(url or "")
        return parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    except ValueError:
        return None


def _is_own_ip(ip: Any) -> bool:
    return ip.is_loopback or ip in _detect_module()._own_ips("/proc/net")


def _is_local(url: str) -> bool:
    """True when the URL's host is localhost or an IP address /proc lists for this computer; False when unsure."""
    try:
        host = urlsplit(url or "").hostname or ""
        if host == "localhost":
            return True
        return _is_own_ip(ipaddress.ip_address(host))
    except Exception as e:
        log.debug("vllm address check: %s", e)
        return False


def _is_elsewhere(url: str) -> bool:
    """True when the URL's host is another computer, or can't be told apart from one; looks names up."""
    try:
        host = urlsplit(url or "").hostname or ""
        if host in ("localhost", "0.0.0.0", "::", socket.gethostname().lower()):
            return False
        try:
            found = [host] if ipaddress.ip_address(host) else []
        except ValueError:
            found = [str(entry[4][0]).split("%")[0] for entry in socket.getaddrinfo(host, None)]
        return not any(_is_own_ip(ipaddress.ip_address(ip)) for ip in found)
    except Exception as e:
        log.debug("vllm host lookup: %s", e)
        return True


def identified_at(url: str) -> bool:
    """True when vLLM itself answers at this URL on this computer; False when unsure."""
    port = api_port(url)
    if port is None or not _is_local(url):
        return False
    try:
        parts = urlsplit(url)
        address = "127.0.0.1" if parts.hostname == "localhost" else parts.hostname
        return _detect_module()._identify(port, address=address, tls=parts.scheme == "https") in ("open", "key")
    except Exception as e:
        log.debug("vllm identity check: %s", e)
        return False


@functools.lru_cache(maxsize=1)
def _quiet_certificate_warning() -> None:
    """Turns urllib3's warning about unchecked certificates off, once."""
    warnings.filterwarnings("ignore", message="Unverified HTTPS request")


def tls_args(url: str) -> dict[str, Any]:
    """Request arguments for the URL: no certificate check for https on this computer's own address."""
    if not (url or "").lower().startswith("https:") or not _is_local(url):
        return {}
    _quiet_certificate_warning()
    return {"verify": False}


def _is_here(url: str) -> bool:
    """True when the URL is on this computer, by its address or as the last detection pass found for its name."""
    return _is_local(url) or bool(_here_url and _same_url(url, _here_url))


def _shows_same(a: str, b: str) -> bool:
    """True when two API addresses look like one server: equal, or the same port with both here. For display only."""
    if not a or not b:
        return False
    return _same_url(a, b) or (api_port(a) is not None and api_port(a) == api_port(b) and _is_here(a) and _is_here(b))


def _origin(url: str) -> "Optional[tuple[str, int, Any]]":
    """(scheme, port, host) of an API URL, an IP address parsed and localhost as 127.0.0.1; None when unusable."""
    try:
        parts, port = urlsplit(url or ""), api_port(url)
        host: Any = "127.0.0.1" if parts.hostname == "localhost" else parts.hostname
    except ValueError:
        return None
    if not host or port is None:
        return None
    with contextlib.suppress(ValueError):
        host = ipaddress.ip_address(host)
    return parts.scheme, port, host


def same_server(url: str, facts: "dict[str, Any]") -> bool:
    """True when the detected server's API key may be sent to this URL; facts is the last detection.
    Same scheme and port, and the same host, or both this computer's IPs when it listens on them all."""
    a, b = _origin(url), _origin(facts.get("api_url", ""))
    if a is None or b is None or a[:2] != b[:2]:
        return False
    if a[2] == b[2]:
        return True
    if isinstance(a[2], str) or isinstance(b[2], str):
        return False
    listen = facts.get("listen", "")
    everywhere = listen == "::" or (listen == "0.0.0.0" and a[2].version == b[2].version == 4)
    return everywhere and _is_local(url) and _is_local(facts["api_url"])


def owns_url(det: Any, url: str) -> bool:
    """True when the detected, running vLLM server is what answers at this URL."""
    if not (det and det.found and det.running and det.api_url) or api_port(url) != api_port(det.api_url):
        return False
    return (_is_local(url) and _is_local(det.api_url)) or urlsplit(url).hostname == urlsplit(det.api_url).hostname


# ── API key and requests ──────────────────────────────────────────────

_MODELS_PATH = "/v1/models"
NEEDS_KEY = "vLLM needs an API key. Check VLLM_API_KEY in agent_config.yaml on this computer, then restart the agent."
RECHECKING = "The agent is checking the vLLM server again. Try again in a few seconds."
# How long a check counts as under way after the last and after the first lost connection, and how long a request waits.
_RECHECK_FOR_S = 60.0
_RECHECK_MOST_S = 900.0
_RECHECK_WAIT_S = 6.0
# Keys from this length on are hidden anywhere in a text, shorter ones as a whole word.
_MIN_HIDDEN = 8


def _configured_key() -> str:
    """VLLM_API_KEY from the config, '' when it is blank."""
    raw = getattr(getattr(_ctx, "config", None), "VLLM_API_KEY", "")
    return "" if raw is None else str(raw).strip()


def _remember_key(key: str) -> None:
    """Keeps a key for hide_secrets."""
    if key and key not in _seen_keys:
        _seen_keys.append(key)


def _header_key(key: str) -> str:
    """The key when it can be sent in a header, else ''."""
    return key if re.fullmatch(r"[\x20-\x7e\xa0-\xff]+", key) else ""


def _key_held(url: str) -> bool:
    """True when VLLM_API_KEY is set but may not go to this address: detection chose it, not the config or Save,
    and its server is not a trusted one."""
    a = _adopted
    if a is None or not _header_key(_configured_key()) or _same_url(url, a.given):
        return False
    return not (a.trusted and _same_url(url, a.url))


def _key_to_detected() -> bool:
    """True when requests carry a key to an address that detection chose, not the config or Save."""
    url = getattr(_require_ctx().config, "VLLM_API_URL", "") or ""
    return bool(_adopted and not _same_url(url, _adopted.given) and auth_headers())


def _trusts(d: Any, url: str) -> bool:
    """True when a detection shows a trusted, running server at this address."""
    return bool(d.found and d.running and d.trusted and d.holds_port and d.api_url and _same_url(d.api_url, url))


def rechecking() -> bool:
    """True while a server that lost the key's permission is on its way up or answers, until a pass has checked it."""
    since = _recheck_since
    return since is not None and time.monotonic() - since < _RECHECK_FOR_S and not auth_headers()


def _await_recheck() -> None:
    """While a re-check is waiting: runs the pass that is due, or waits for the running one, for a few seconds."""
    end = time.perf_counter() + _RECHECK_WAIT_S
    for _ in range(2):
        if not rechecking():
            return
        _start_pass(_detect_pass, lambda: rechecking() and _detect_due())
        left = min(end - time.perf_counter(), _RECHECK_WAIT_S - (time.monotonic() - _pass_since))
        if not _pass_lock.acquire(timeout=max(0.0, left)):
            return
        _pass_lock.release()


def request_headers(url: str) -> "dict[str, str]":
    """auth_headers for a request made for a user, after a re-check that is waiting. Not for the collector."""
    _await_recheck()
    return auth_headers(url)


def key_note() -> str:
    """What to do about a key that is not sent to the server in use, '' when it is sent or not set."""
    if rechecking():
        return RECHECKING
    cfg = _require_ctx().config
    url = getattr(cfg, "VLLM_API_URL", "") or ""
    if not _key_held(url):
        return ""
    how = ("Press Save to use the key with this server." if "VLLM_API_URL" in _values_to_save(cfg, "") else
           f"To use the key with this server, set VLLM_API_URL to {url} in agent_config.yaml on this computer, "
           "then restart the agent.")
    return ("vLLM needs an API key. The agent found this server by itself and can't tell that it is yours, "
            f"so it does not send VLLM_API_KEY to it. {how}")


def auth_headers(url: Optional[str] = None) -> "dict[str, str]":
    """The Authorization header for a request to url, the configured address when None; {} without a key for it.
    The configured key wins, unless _key_held; a detected one is used while the address is its server's."""
    own = getattr(_require_ctx().config, "VLLM_API_URL", "") or ""
    if url is not None and url.rstrip("/") != own.rstrip("/"):
        return {}
    key, found = _configured_key(), _found_key
    if key and _key_held(own):
        return {}
    if not key and found and same_server(own, found.facts):
        key = found.key
    key = _header_key(key)
    return {"Authorization": f"Bearer {key}"} if key else {}


def note_answer(status: Any, headers: Any, path: str = "") -> None:
    """Records whether /v1/models wants a key. Its first refusal, and a refused detected key, ask for an early
    detection pass, without a wait after a lost connection; the refused detected key is dropped."""
    global _needs_key, _found_key, _refused_key, _early_due, _early_last, _after_loss, _refused_since, _answered
    global _recheck_first, _recheck_since
    denied, configured = status in (401, 403), _configured_key()
    held = not headers and _key_held(getattr(_require_ctx().config, "VLLM_API_URL", "") or "")
    with _settings_lock:
        if denied and _after_loss and _permission_lost and _recheck_since is None:
            _recheck_first = _recheck_since = time.monotonic()
        if path == _MODELS_PATH:
            if denied and not _needs_key and (not configured or held):
                _early_due, _early_last = True, None if _after_loss else _early_last
            if denied:
                _after_loss = False
                _refused_since = time.monotonic() if _refused_since is None else _refused_since
            _needs_key = denied
        _answered = _answered or bool(headers and status == 200)
        found = _found_key
        if not denied or not found or configured or headers.get("Authorization") != f"Bearer {found.key}":
            return
        if path == _MODELS_PATH:
            _refused_key = found.source()
        _found_key, _early_due = None, True


def api_request(method: str, path: str, timeout: float, **kw: Any) -> Any:
    """One request made for a user to the configured vLLM address, after a re-check that is waiting."""
    _await_recheck()
    return _send(method, path, timeout, **kw)


def _send(method: str, path: str, timeout: float, **kw: Any) -> Any:
    """One request to the configured vLLM address, with its key and certificate rule."""
    base = _require_ctx().config.VLLM_API_URL.rstrip("/")
    headers = auth_headers(base)
    if headers:
        kw.update(headers=headers, **_shared.key_args(headers, _is_here(base)))
    try:
        r = getattr(_get_session(), method)(f"{base}{path}", timeout=timeout, **kw, **tls_args(base))
    except Exception as e:
        note_error(e)
        if hide_secrets(str(e)) != str(e):
            raise RuntimeError(hide_secrets(str(e))) from None
        raise
    note_answer(getattr(r, "status_code", None), headers, path)
    return r


def _connection_lost(e: BaseException) -> bool:
    """True when a request could not connect, a connect timeout included, or was cut off; False for a read timeout."""
    if type(e) is RuntimeError and e.__context__:
        e = e.__context__
    lost = getattr(getattr(requests, "exceptions", None), "ConnectionError", ConnectionError)
    slow = bool(e.args) and type(e.args[0]).__name__ == "ReadTimeoutError"
    return isinstance(e, (ConnectionError, lost)) and not slow


def note_error(e: BaseException) -> None:
    """Records a failed request to vLLM; after a lost connection the key waits for the next detection pass."""
    if _connection_lost(e):
        _note_loss()


def hide_secrets(text: str) -> str:
    """The text with secret flags' and variables' values and the key in use replaced, line by line."""
    for key in sorted({k for k in (_configured_key(), *tuple(_seen_keys)) if k}, key=len, reverse=True):
        if len(key) >= _MIN_HIDDEN:
            text = text.replace(key, "***")
        elif key in text:
            text = re.sub(rf"(?<![\w-]){re.escape(key)}(?![\w-])", "***", text)
    return "".join(run_conditions.redact_line(line) for line in text.splitlines(keepends=True))


def _read_key(d: Any) -> Optional[_FoundKey]:
    """The key of a detected, running server that holds its address; None when there is none to use."""
    if _configured_key() or not (d.found and d.running and d.api_url and d.holds_port):
        return None
    try:
        key = _detect_module().read_key(d) or ""
        _remember_key(key)
        key = _header_key(key)
    except Exception as e:
        log.debug("vllm key lookup: %s", _shared.err_kind(e))
        return None
    return _FoundKey(key, d.pid, _facts_of(d)) if key else None


# ── Metrics collector (called from _build_metric_sample in main) ───────

# Last scrape's token counters ({mono, gen, prompt}); empty = no previous sample.
_vllm_rate_state: dict[str, Any] = {}


def _parse_prom_families(text: str) -> "dict[str, list[float]]":
    """Prometheus text → {family_name: [sample values]}; drops comments,
    non-finite values, and optional trailing timestamps."""
    out: dict[str, list[float]] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "}" in line:
            head, _, rest = line.partition("}")
            name = head.split("{", 1)[0].strip()
            fields = rest.split()
        else:
            fields = line.split()
            name = fields[0] if fields else ""
            fields = fields[1:]
        if not name or not fields:
            continue
        try:
            v = float(fields[0])
        except ValueError:
            continue
        if math.isnan(v) or math.isinf(v):
            continue
        out.setdefault(name, []).append(v)
    return out


def _fam_sum(fams: dict, name: str) -> Optional[float]:
    vals = fams.get(name)
    return sum(vals) if vals else None


def _derive_vllm_fields(fams: dict, prev: Optional[dict], now_mono: float) -> dict:
    gen = _fam_sum(fams, "vllm:generation_tokens_total")
    prompt = _fam_sum(fams, "vllm:prompt_tokens_total")
    # Family name varies by vLLM version: gpu_cache_usage_perc vs kv_cache_usage_perc.
    kv_vals = fams.get("vllm:gpu_cache_usage_perc") or fams.get("vllm:kv_cache_usage_perc")
    tps = pps = None
    if prev and gen is not None and prev.get("gen") is not None:
        dt = now_mono - prev["mono"]
        if dt > 0 and gen >= prev["gen"]:
            tps = round((gen - prev["gen"]) / dt, 2)
        if dt > 0 and prompt is not None and prev.get("prompt") is not None and prompt >= prev["prompt"]:
            pps = round((prompt - prev["prompt"]) / dt, 2)
    run = _fam_sum(fams, "vllm:num_requests_running")
    wait = _fam_sum(fams, "vllm:num_requests_waiting")
    return {
        "requests_running": int(run) if run is not None else None,
        "requests_waiting": int(wait) if wait is not None else None,
        "kv_cache_usage_pct": round(max(kv_vals) * 100.0, 1) if kv_vals else None,
        "tokens_per_second": tps,
        "prompt_tokens_per_second": pps,
        "total_tokens_generated": int(gen) if gen is not None else None,
        "total_tokens_prompted": int(prompt) if prompt is not None else None,
    }


def _note_loss() -> None:
    """Takes the detected key and the trust away after a lost connection, until a detection pass confirms the server."""
    global _found_key, _adopted, _needs_key, _refused_since, _early_due, _after_loss, _losses, _answered
    global _early_last, _recheck_first, _recheck_since, _permission_lost
    with _settings_lock:
        now, allowed = time.monotonic(), bool(auth_headers())
        _early_due = bool(_early_due or _api_ok or _answered)
        _adopted = _adopted and _adopted._replace(trusted=False)
        _found_key, _needs_key, _refused_since = None, False, None
        if allowed and not auth_headers():
            _permission_lost, _recheck_first, _recheck_since = True, now, now
            _early_last = None if _answered else _early_last
        elif _recheck_since is not None:
            under_way = now - _recheck_since < _RECHECK_FOR_S and now - _recheck_first < _RECHECK_MOST_S
            _recheck_since = now if under_way else None
        _after_loss, _losses, _answered = True, _losses + 1, False


def _note_sample(answers: bool) -> None:
    """Folds one /v1/models sample into the state that detection uses."""
    global _api_ok, _answered, _early_due, _early_last, _after_loss, _refused_since
    held = _key_held(getattr(_require_ctx().config, "VLLM_API_URL", "") or "")
    with _settings_lock:
        if answers:
            # A server that was still loading in the last pass, or lost its trust, is read again without a wait.
            again = held or bool(_last_det.get("running") and not _last_det.get("holds_port"))
            _early_last = None if again and _after_loss else _early_last
            _early_due = again and (_early_due or _after_loss)
            _after_loss, _refused_since, _answered = False, None, True
        else:
            _early_due = _early_due or _api_ok is True
        _api_ok = answers


def collect_vllm_for_metrics() -> dict[str, Any]:
    """Per-poll snapshot for the metric sample + provider-state push. {} when disabled."""
    global _served_model, _needs_key
    ctx = _require_ctx()
    if not ctx.config.VLLM_ENABLED:
        return {}
    now = time.monotonic()
    out: dict[str, Any] = {"state": "down", "model": None, "models": []}
    base = ctx.config.VLLM_API_URL.rstrip("/")
    port = api_port(base)
    if port:
        out["port"] = port
    try:
        r = _send("get", _MODELS_PATH, 3)
        if r.ok:
            data = r.json().get("data") or []
            ids = [m.get("id") for m in data if m.get("id")]
            out["state"] = "running"
            out["models"] = ids
            out["model"] = ids[0] if ids else None
            first = next((m for m in data if m.get("id")), None)
            mml = first.get("max_model_len") if first else None
            out["max_model_len"] = int(mml) if isinstance(mml, (int, float)) else None
    except Exception as e:
        _needs_key = False
        log.debug("vllm /v1/models unreachable: %s", e)
    _note_sample(out["state"] == "running")
    _served_model = str(out["model"] or "")
    if not _api_ok:
        out["state"] = "running" if _needs_key else _silent_state()
    if out["state"] == "running":
        _note_start()
        try:
            m = _send("get", "/metrics", 3)
            if m.ok:
                fams = _parse_prom_families(m.text)
                out.update(_derive_vllm_fields(fams, _vllm_rate_state, now))
                _vllm_rate_state.update(
                    mono=now,
                    gen=_fam_sum(fams, "vllm:generation_tokens_total"),
                    prompt=_fam_sum(fams, "vllm:prompt_tokens_total"),
                )
        except Exception as e:
            log.debug("vllm /metrics scrape failed: %s", e)
    else:
        _vllm_rate_state.clear()
    models_list, server = residency.vllm_models_from_api(
        out["models"] if out["state"] == "running" else None, time.time())
    _residency_inputs.update({"models": models_list, "server": server})
    return out


def residency_inputs() -> "tuple[list[dict], str]":
    """(model entries, server state) from the last /v1/models probe."""
    return list(_residency_inputs["models"]), str(_residency_inputs["server"])


# ── systemd lifecycle ──────────────────────────────────────────────────

_NO_UNIT = "No vLLM service was found on this computer."
_IN_CONTAINER = "vLLM runs in a container. Start and stop it with Docker."


def _granted_unit(unit: str) -> str:
    """The service name in the old sudo rule when it is this unit, else ''."""
    baked = os.path.basename(_shared.wrapper_baked_unit_path(_VLLM_SVCCONFIG_WRAPPER) or "")
    return baked if unit and with_suffix(baked) == unit else ""


def _install_type() -> str:
    """How this agent was installed: script, package or binary."""
    from . import llama as _llama
    cmd = _root_update_cmd()
    if cmd == _llama._MANUAL_BINARY_HELP:
        return "binary"
    return "script" if cmd == _llama._ROOT_UPDATE_CMD else "package"


def _root_update_reason(unit: str) -> str:
    """The one-time root update this unit needs, with how the agent was installed."""
    baked = with_suffix(os.path.basename(_shared.wrapper_baked_unit_path(_VLLM_SVCCONFIG_WRAPPER) or ""))
    start = f"The root helper on this computer is baked for {baked}. " if baked else ""
    how = {"script": " (this agent was installed with the install script)",
           "package": " (this agent was installed from a package)"}.get(_install_type(), "")
    return f"{start}Controlling {unit} needs a one-time root update on this computer{how}: {_root_update_cmd()}"


def _launches_vllm(unit: str, info: "dict[str, Any]") -> bool:
    """True when the root helper accepts the unit's start command."""
    return _direct_launch((info.get("exec_start") or "").split() or read_exec(unit)["tokens"])


def _refusal(unit: str, info: "dict[str, Any]") -> str:
    """Why the agent can't start and stop vLLM on this computer, "" when it can."""
    state = info.get("load_state") or ""
    if _det_facts(info).get("container") and not (_unit_state(info) == "active" and _granted_unit(unit)):
        return _IN_CONTAINER
    if not unit or state not in ("", "loaded"):
        return _NO_UNIT
    if _granted_unit(unit):
        return ""
    if not state:
        return "The agent can't ask systemd about the vLLM service."
    if _shared.wrapper_version(_SVCCONFIG_WRAPPER) < 3:
        return _root_update_reason(unit)
    if _launches_vllm(unit, info):
        return ""
    return f"{unit} does not run vLLM directly, so the agent can't start or stop it. Use systemctl on this computer."


def control_state(info: "Optional[dict[str, Any]]" = None) -> dict[str, Any]:
    """{controllable, reason}: whether the agent can start, stop and change the vLLM service."""
    unit = unit_name()
    if info is None:
        info = _unit_info(unit) if unit else {}
    reason = _refusal(unit, info)
    return {"controllable": not reason, "reason": reason}


def edit_refusal(cur: "dict[str, Any]") -> str:
    """Why the start command read by read_exec can't be changed, "" when it can."""
    reason = control_state()["reason"]
    return reason if cur["editable"] or reason in (_IN_CONTAINER, _NO_UNIT) else cur["reason"]


_SILENT_EVERY_S = 10.0
# Automatic restarts without an answer from the API that count as a start that keeps failing.
_FAILING_RESTARTS = 2
# The service last seen starting, its automatic restarts at that time, and whether it keeps restarting.
_NO_START: "tuple[str, int, bool]" = ("", 0, False)
_start_seen = _NO_START
_start_lock = threading.Lock()


def _restart_count(unit: str) -> Optional[int]:
    """How often systemd restarted the unit by itself; None when it can't say."""
    try:
        r = subprocess.run(["systemctl", "show", unit, "-p", "NRestarts", "--value"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        log.debug("vllm restart count: %s", e)
        return None
    out = (r.stdout or "").strip()
    return int(out) if r.returncode == 0 and out.isdigit() else None


def _note_start(unit: str = "") -> None:
    """Notes a service that is starting, and whether systemd keeps restarting it; no unit forgets it."""
    global _start_seen
    seen = _start_seen
    if not unit:
        with _start_lock:
            _start_seen = _NO_START
        return
    count = _restart_count(unit)
    if count is None:
        return
    base = seen[1] if seen[0] == unit and count >= seen[1] else count
    with _start_lock:
        if _start_seen is seen:
            _start_seen = (unit, base, count - base >= _FAILING_RESTARTS)


def _silent_state() -> str:
    """The server state while the API doesn't answer: starting, stopping, stopped or down; systemd's part is
    at most 10 s old, and never an old one while the agent starts, stops or restarts the service."""
    global _silent_seen
    unit, now = unit_name(), time.monotonic()
    try:
        fresh = not _actions and _silent_seen[0] == unit and now - _silent_seen[1] < _SILENT_EVERY_S
        info = (_unit_cached(unit) if fresh else _unit_info(unit)) if unit else {}
        if not fresh:
            _silent_seen = (unit, now)
            if info.get("active_state") != "deactivating":
                _note_start(unit if _unit_state(info) == "active" else "")
        if info.get("active_state") == "deactivating":
            return "stopping"
        facts = _det_facts(info)
        if facts.get("container") and _unit_state(info) != "active":
            return "starting" if facts["running"] else "down"
    except Exception as e:
        log.debug("vllm unit state: %s", e)
        return "down"
    return {"active": "starting", "inactive": "stopped", "failed": "stopped"}.get(_unit_state(info), "down")


# Seconds the agent waits for a vLLM service to start, stop or restart.
RESTART_TIMEOUT_S = 180


def _late(action: str, timeout: int) -> str:
    """What the page shows when the service takes too long."""
    return f"vLLM did not {action} within {timeout} seconds. See the server log."


@contextlib.contextmanager
def _service_action() -> Any:
    """Marks a start, stop or restart by the agent; what systemd said before and during it is dropped at the end."""
    global _actions
    with _settings_lock:
        _actions += 1
    try:
        yield
    finally:
        with _settings_lock:
            _actions -= 1
        _unit_info_invalidate()


def _vllm_systemctl(action: str, timeout: int = RESTART_TIMEOUT_S) -> dict[str, Any]:
    """Runs start/stop/restart through the v3 root helper, falling back to the sudo rule when it refuses."""
    late = _late(action, timeout)
    unit = unit_name()
    refused = None
    if not unit:
        return {"ok": False, "error": _NO_UNIT}
    with _service_action():
        try:
            if _shared.wrapper_version(_SVCCONFIG_WRAPPER) >= 3:
                res = _shared.svcconfig_op(_SVCCONFIG_WRAPPER, action, unit, timeout=timeout)
                log.info("vllm %s via wrapper: %s", action, res)
                if res.get("ok"):
                    return res
                if res.get("timed_out"):
                    return {"ok": False, "error": late}
                refused = res.get("error") or f"{action} refused"
            r = subprocess.run(
                ["sudo", "-n", "/usr/bin/systemctl", action, _granted_unit(unit) or unit],
                capture_output=True, text=True, timeout=timeout,
            )
            log.info("vllm %s: rc=%s %s", action, r.returncode, r.stderr.strip())
            err = r.stderr.strip() or None
            if r.returncode != 0 and err and "password is required" in err:
                err = refused or _root_update_reason(unit)
            return {"ok": r.returncode == 0, "error": err}
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": late}
        except Exception as e:
            return {"ok": False, "error": str(e)}


def vllm_server_status_endpoint(
    authorization: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization)
    _vllm_check_enabled()
    unit = unit_name()
    if not unit:
        return {"ok": True, "output": _NO_UNIT}
    try:
        r = subprocess.run(
            ["systemctl", "status", unit, "--no-pager", "-l"],
            capture_output=True, text=True, timeout=10,
        )
        return {"ok": True, "output": hide_secrets(r.stdout + r.stderr)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def reconcile_now() -> None:
    """Ask the collector for an early residency tick; lazy import keeps the provider cycle out."""
    from . import llama as _llama
    _llama.reconcile_now()


def _control(action: str) -> dict[str, Any]:
    """Start, stop or restart, or the reason the agent can't; success makes the next collector tick detect again."""
    global _redetect_last
    state = control_state()
    if not state["controllable"]:
        return {"ok": False, "error": state["reason"]}
    out = _vllm_systemctl(action)
    if out.get("ok"):
        _redetect_last = None
    reconcile_now()
    return out


def vllm_server_start_endpoint(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _vllm_check_enabled()
    return _control("start")


def vllm_server_stop_endpoint(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _vllm_check_enabled()
    return _control("stop")


def vllm_server_restart_endpoint(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _vllm_check_enabled()
    return _control("restart")


# ── Journal log tail + SSE stream ──────────────────────────────────────

_log_state = _shared.LogStream()
_NO_CONTAINER_LOG = "Container logs are not available here."
_NO_ENTRIES = "-- No entries --"


def _agent_user() -> str:
    """The user the agent runs as."""
    try:
        return pwd.getpwuid(os.geteuid()).pw_name
    except KeyError:
        return getattr(_require_ctx().config, "AGENT_USER", "") or str(os.geteuid())


def _log_grant_hint() -> str:
    return (f"The agent can't read this service's log in the systemd journal. Run "
            f"sudo usermod -aG systemd-journal {_agent_user()} on this computer, then restart the agent.")


def _journal_blocked(r: Any) -> bool:
    """True when journalctl failed, or showed nothing and says other users' messages are hidden."""
    seen = [l for l in (r.stdout or "").splitlines() if l.strip() and l.strip() != _NO_ENTRIES]
    return r.returncode != 0 or (not seen and "not seeing messages" in (r.stderr or ""))


def _log_in_container() -> bool:
    """True when the server is a container the agent can't control, whose log the journal doesn't have."""
    if not _last_det.get("container"):
        return False
    unit = unit_name()
    return _refusal(unit, _unit_cached(unit) if unit else {}) == _IN_CONTAINER


def vllm_log_tail(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    """Last 100 journal lines for the vLLM unit (no streaming)."""
    _require_ctx().check_bearer(authorization); _vllm_check_enabled()
    try:
        if _log_in_container():
            return {"ok": False, "error": _NO_CONTAINER_LOG}
        unit = unit_name()
        if not unit:
            return {"ok": False, "error": _NO_UNIT}
        r = subprocess.run(
            ["journalctl", "-u", unit,
             "-n", "100", "--no-pager", "-o", "cat"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception as e:
        return {"ok": False, "error": str(e)}
    if _journal_blocked(r):
        log.debug("vllm journal: rc=%s %s", r.returncode, r.stderr.strip())
        return {"ok": False, "error": _log_grant_hint()}
    return {"ok": True, "lines": [hide_secrets(l) for l in r.stdout.splitlines() if l.strip()]}


def _vllm_log_streamer() -> None:
    """journalctl -f → subscribers; each queue evicts oldest when full. A hint first when the log can't be read."""
    unit = unit_name()
    try:
        if _log_in_container() or not unit:
            _log_state.publish(_NO_CONTAINER_LOG if _last_det.get("container") else _NO_UNIT)
            with _log_state.lock:
                _log_state.streaming = False
            return
        if _journal_blocked(subprocess.run(["journalctl", "-u", unit, "-n", "1", "--no-pager", "-o", "cat"],
                                           capture_output=True, text=True, timeout=5)):
            _log_state.publish(_log_grant_hint())
    except Exception as e:
        log.debug("vllm log check: %s", e)
    _log_state.pump(["journalctl", "-u", unit, "-n", "100", "-f", "-o", "cat"], clean=hide_secrets)


def vllm_log_stream(
    authorization: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
) -> StreamingResponse:
    """SSE stream of vLLM journal lines (bearer header OR ?token= stream auth)."""
    _require_ctx().check_stream_auth(authorization, token, "/vllm/log/stream")
    _vllm_check_enabled()
    return _log_state.sse_response(_vllm_log_streamer)


# ── Models ─────────────────────────────────────────────────────────────

def vllm_models_endpoint(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _vllm_check_enabled()
    try:
        r = api_request("get", _MODELS_PATH, 5)
        if r.ok:
            return {"data": r.json().get("data", []) or []}
        return {"data": [], "error": (key_note() or NEEDS_KEY) if r.status_code in (401, 403) else f"vllm /v1/models HTTP {r.status_code}"}
    except Exception as e:
        return {"data": [], "error": str(e)}


# ── svcconfig (ExecStart editing via the root-owned baked wrapper) ─────

_VLLM_SVCCONFIG_WRAPPER = "/usr/local/sbin/llm-vllm-svcconfig-apply"
_SVCCONFIG_WRAPPER = "/usr/local/sbin/llm-svcconfig-apply"
_UNIT_ETC = "/etc/systemd/system"
_AGENT_DROPIN = "50-llm-systems-agent.conf"
_NO_EXECSTART = "ExecStart line not found in service file"
_BY_HAND = " Edit the service file by hand."
_MASK_LEFT = (f"The start command has a hidden value ({run_conditions.SECRET_MASK}) that doesn't match a stored one. "
              "Type the value again, or edit the service file by hand.")

_WS = " \t\n\r"
_WS_OR_END = ("", *_WS)
_EXEC_PREFIXES = "-@:+!"
_ESCAPE_RE = re.compile(r"""\\(?:([abfnrtvs\\"'])|x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8})|([0-7]{3}))""")
_ESCAPE_CHARS = {"a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "s": " "}
# On/off flags: split_exec never pairs them with the next token.
_SWITCH_RE = re.compile(r"--(?:(?:enable|disable|no)-.*|trust-remote-code)", re.S)


def _vllm_svc_file_path() -> str:
    return f"/etc/systemd/system/{unit_name()}"


def _unit_info(unit: str) -> dict[str, Any]:
    """Fresh systemd facts for the unit."""
    from . import llama as _llama
    return _llama._unit_show(unit, force=True)


def _unit_cached(unit: str) -> dict[str, Any]:
    """Systemd facts for the unit, at most 30 s old."""
    from . import llama as _llama
    return _llama._unit_show(unit)


def _unit_info_invalidate() -> None:
    """Drops cached systemd facts and the count of failed starts."""
    global _silent_seen
    from . import llama as _llama
    _silent_seen = ("", 0.0)
    _note_start()
    _llama._unit_info_invalidate()


def _root_update_cmd() -> str:
    """The one-time root update command for this install."""
    from . import llama as _llama
    return _llama._root_update_cmd()


def _unit_lines(text: str) -> "list[tuple[str, bool]]":
    """Unit file text → (line, was it continued) with comments dropped and continuations joined."""
    out: "list[tuple[str, bool]]" = []
    held, continued = "", False
    for raw in text.split("\n"):
        line = raw.lstrip(_WS)
        if line[:1] in ("#", ";"):
            continue
        if (len(line) - len(line.rstrip("\\"))) % 2:
            held, continued = held + line[:-1] + " ", True
            continue
        out.append(((held + line).strip(_WS), continued))
        held, continued = "", False
    if continued:
        out.append((held.strip(_WS), True))
    return out


def _unescape(text: str, at: int) -> "tuple[bytes, int]":
    """The bytes for the backslash sequence at text[at] and its length; unknown ones stay as written."""
    m = _ESCAPE_RE.match(text, at)
    if m:
        char, hex2, hex4, hex8, octal = m.groups()
        if char:
            return _ESCAPE_CHARS.get(char, char).encode(), len(m.group(0))
        code = int(octal, 8) if octal else int(hex2 or hex4 or hex8, 16)
        if hex4 or hex8:
            return chr(code).encode(), len(m.group(0))
        if 0 < code < 256:
            return bytes([code]), len(m.group(0))
    return text[at:at + 2].encode(), 2


def _split_commands(value: str) -> "list[list[str]]":
    """ExecStart value → one token list per command, using systemd's quoting rules.
    Raises ValueError on an unclosed quote or invalid text."""
    cmds: "list[list[str]]" = [[]]
    i, n = 0, len(value)
    while i < n:
        if value[i] in _WS:
            i += 1
            continue
        if value[i] == ";" and value[i + 1:i + 2] in _WS_OR_END:
            cmds.append([])
            i += 1
            continue
        if value.startswith("\\;", i) and value[i + 2:i + 3] in _WS_OR_END:
            cmds[-1].append(";")
            i += 2
            continue
        word, quote = bytearray(), ""
        while i < n and (quote or value[i] not in _WS):
            c = value[i]
            if c == "\\":
                raw, used = _unescape(value, i)
                word += raw
                i += used
                continue
            if quote and c == quote:
                quote = ""
            elif not quote and c in "\"'":
                quote = c
            else:
                word += c.encode()
            i += 1
        if quote:
            raise ValueError("unclosed quote")
        cmds[-1].append(word.decode())
    return [c for c in cmds if c]


def _exec_commands(texts: "list[str]") -> "list[tuple[list[str], bool, int]]":
    """Effective start commands over a unit file and its drop-ins, as (tokens, continued, index of the file)."""
    found: "list[tuple[str, bool, int]]" = []
    for n, text in enumerate(texts):
        in_service = True
        for line, continued in _unit_lines(text):
            if line.startswith("["):
                in_service = line == "[Service]"
                continue
            key, sep, value = line.partition("=")
            if not (in_service and sep and key.rstrip(_WS) == "ExecStart"):
                continue
            value = value.strip(_WS)
            if value:
                found.append((value, continued, n))
            else:
                found = []
    return [(tokens, continued, n) for value, continued, n in found for tokens in _split_commands(value)]


def _is_python(tokens: "list[str]") -> bool:
    return bool(tokens and re.fullmatch(r"python[0-9.]*", tokens[0].rsplit("/", 1)[-1]))


def split_exec(tokens: "list[str]") -> "tuple[list[str], list[dict]]":
    """Start command → (head incl. positionals, arg rows); joined again they give the same tokens.
    A flag followed by a non-flag token takes it, unless it is an on/off flag or has its value after "="."""
    i = 1 if tokens else 0
    if _is_python(tokens) and tokens[1:2] == ["-m"]:
        i = min(3, len(tokens))
    while i < len(tokens) and not tokens[i].startswith("-"):
        i += 1
    head, args = list(tokens[:i]), []
    while i < len(tokens):
        t = tokens[i]
        paired = (t.startswith("-") and "=" not in t and not _SWITCH_RE.fullmatch(t.replace("_", "-"))
                  and i + 1 < len(tokens) and not tokens[i + 1].startswith("-"))
        args.append({"flag": t, "value": tokens[i + 1] if paired else None, "bool": not paired})
        i += 2 if paired else 1
    return head, args


def _strip_prefix(tokens: "list[str]") -> "list[str]":
    """Tokens without systemd's special characters in front of the program."""
    return [tokens[0].lstrip(_EXEC_PREFIXES)] + tokens[1:]


def _join_head(head: "list[str]") -> str:
    """Head tokens as one string that shlex.split turns back into them; only quotes what needs it."""
    return " ".join(t if t and not re.search(r"""[\s"'\\]""", t) else shlex.quote(t) for t in head)


def _render_exec(tokens: "list[str]") -> str:
    """The ExecStart value the root helper writes for these tokens."""
    return " ".join('"' + t.replace("\\", "\\\\").replace('"', '\\"') + '"' if re.search(r'[\s"\\]', t) else t
                    for t in tokens)


def _dropin_text(tokens: "list[str]") -> str:
    """The drop-in file the root helper writes for these tokens."""
    return f"[Service]\nExecStart=\nExecStart={_render_exec(tokens)}\n"


def _writable(tokens: "list[str]") -> bool:
    """True when the root helper accepts the tokens and systemd reads its line back as the same ones."""
    if not tokens or not tokens[0].startswith("/") or re.search(r'[\s"\\]', tokens[0]):
        return False
    if any(unicodedata.category(c) == "Cc" for t in tokens for c in t):
        return False
    try:
        return _split_commands(_render_exec(tokens)) == [tokens]
    except ValueError:
        return False


def _direct_launch(tokens: "list[str]") -> bool:
    """The root helper's rule for a vLLM program: vllm itself, or a python whose first argument runs it."""
    if tokens and tokens[0].rsplit("/", 1)[-1] == "vllm":
        return True
    first, second = (tokens[1:3] + ["", ""])[:2]
    return _is_python(tokens) and (first.endswith("/vllm") or (
        first == "-m" and (second == "vllm" or second.startswith("vllm."))))


def _edit_takes_effect(texts: "list[str]", names: "list[str]", in_place: bool, tokens: "list[str]") -> bool:
    """Tries the root helper's edit on the file texts and checks that systemd would run the new command."""
    probe = tokens + ["--probe"]
    if in_place:
        lines = texts[0].split("\n")
        at = next((i for i, l in enumerate(lines) if l.lstrip().startswith("ExecStart=")), None)
        if at is None:
            return False
        lines[at] = "ExecStart=" + _render_exec(probe)
        after = ["\n".join(lines)] + texts[1:]
    else:
        files = [(n, t) for n, t in zip(names, texts[1:]) if n != _AGENT_DROPIN]
        at = sum(1 for n, _t in files if n < _AGENT_DROPIN)
        files.insert(at, (_AGENT_DROPIN, _dropin_text(probe)))
        after = [texts[0]] + [t for _n, t in files]
    return [c[0] for c in _exec_commands(after)] == [probe]


def _host_block(info: "dict[str, Any]", in_place: bool) -> str:
    """Why this host can't change the unit: systemd can't be asked, or the root helper would refuse; "" when it can."""
    state, user = info.get("load_state") or "", info.get("unit_user") or ""
    if not state:
        return "The agent can't ask systemd about this service." + _BY_HAND
    if _shared.wrapper_version(_SVCCONFIG_WRAPPER) < 3:
        return "" if in_place else f"Changing this service needs a one-time root update on this computer: {_root_update_cmd()}"
    if state != "loaded":
        return "The service is not loaded by systemd." + _BY_HAND
    if user in ("", "root"):
        return "The service runs as root." + _BY_HAND
    agent_user = pwd.getpwuid(os.geteuid()).pw_name
    return "" if user == agent_user else f"The service runs as {user}, but the agent runs as {agent_user}." + _BY_HAND


def read_exec(unit: str) -> "dict[str, Any]":
    """The unit's effective start command from its file and drop-ins, and whether the agent can rewrite it."""
    out: "dict[str, Any]" = {"ok": False, "tokens": [], "path": "", "editable": False, "reason": ""}
    info = _unit_info(unit)
    fragment = info.get("unit_path") or ""
    dropins = list(info.get("drop_ins") or []) if fragment else []
    out["path"] = fragment or str(Path(_vllm_svc_file_path()).with_name(unit))
    in_place = not fragment or fragment.startswith(_UNIT_ETC + "/")
    texts: "list[str]" = []
    for path in [out["path"], *dropins]:
        try:
            texts.append(Path(path).read_text())
        except (OSError, UnicodeDecodeError) as e:
            out["reason"] = f"The agent can't read the service file {path} ({_shared.err_kind(e)})."
            return out
    try:
        cmds = _exec_commands(texts)
    except ValueError:
        out["reason"] = "The start command has an unclosed quote or invalid text." + _BY_HAND
        return out
    if not cmds:
        out["reason"] = _NO_EXECSTART
        return out
    raw, continued, source = cmds[0]
    tokens = _strip_prefix(raw)
    out.update(ok=True, tokens=tokens)
    if continued:
        why = "The start command is split over several lines."
    elif len(cmds) > 1:
        why = "The service has more than one start command."
    elif tokens != raw:
        why = f"The start command begins with a special character ({raw[0][:len(raw[0]) - len(tokens[0])]})."
    elif source and in_place:
        why = f"The start command is set in another file, {dropins[source - 1]}."
    elif not _direct_launch(tokens):
        why = "The agent can only change a start command that runs vLLM directly."
    elif not _writable(tokens) or _shared.build_svcconfig_tokens(*split_exec(tokens)) != tokens:
        why = "The start command has a part the agent can't write back unchanged."
    elif not _edit_takes_effect(texts, [Path(d).name for d in dropins], in_place, tokens):
        why = f"The start command is set in a place the agent can't change ({([out['path']] + dropins)[source]})."
    else:
        out["reason"] = _host_block(info, in_place)
        out["editable"] = not out["reason"]
        return out
    out["reason"] = why + _BY_HAND
    return out


def _parse_vllm_execstart(content: str) -> "tuple[Optional[str], list[dict]]":
    """ExecStart → (command head incl. positionals, arg rows)."""
    cmds = _exec_commands([content])
    if not cmds:
        return None, []
    head, args = split_exec(_strip_prefix(cmds[0][0]))
    return _join_head(head), args


def _svcconfig_tokens(head: str, args_list: list) -> "Optional[list[str]]":
    return _shared.build_svcconfig_tokens(shlex.split(head or ""), args_list)


def vllm_svcconfig_get(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _vllm_check_enabled()
    cur = read_exec(unit_name())
    if not cur["ok"]:
        return {"ok": False, "error": cur["reason"]}
    head, args = split_exec(run_conditions.mask_tokens(cur["tokens"]))
    args = [a if a["flag"].startswith("-") else {**a, "positional": True} for a in args]
    return {"ok": True, "binary": _join_head(head), "args": args,
            "editable": cur["editable"], "reason": cur["reason"]}


def _svcconfig_write(head_tokens: list, args: list, restart: bool = False,
                     restart_timeout: int = RESTART_TIMEOUT_S) -> dict[str, Any]:
    """Token build + checks + wrapper apply, optionally restarting the unit."""
    tokens = _shared.build_svcconfig_tokens(head_tokens, args)
    if not tokens:
        return {"ok": False, "error": "invalid ExecStart token (newline or non-string)"}
    if any(run_conditions.SECRET_MASK in t for t in tokens):
        return {"ok": False, "error": _MASK_LEFT}
    if not _writable(tokens):
        return {"ok": False, "error": "The new start command has a part that can't be written to the service file."}
    unit = unit_name()
    restart_unit = unit if restart else None
    with _service_action() if restart else contextlib.nullcontext():
        if _shared.wrapper_version(_SVCCONFIG_WRAPPER) >= 3:
            path = _unit_info(unit).get("unit_path") or _vllm_svc_file_path()
            return _shared.svcconfig_apply(
                _SVCCONFIG_WRAPPER, path, tokens, sudoers_hint="llm-svcconfig-apply",
                restart_unit=restart_unit, restart_timeout=restart_timeout, unit=unit)
        return _shared.svcconfig_apply(
            _VLLM_SVCCONFIG_WRAPPER, _vllm_svc_file_path(), tokens,
            sudoers_hint="llm-vllm-svcconfig-apply",
            restart_unit=restart_unit, restart_timeout=restart_timeout)


def _agent_dropin(unit: str) -> str:
    return f"{_UNIT_ETC}/{unit}.d/{_AGENT_DROPIN}"


def no_agent_dropin(unit: str) -> bool:
    """True for a unit file outside /etc that has no drop-in written by the root helper."""
    path = _unit_info(unit).get("unit_path") or ""
    return bool(path) and not path.startswith(_UNIT_ETC + "/") and not os.path.lexists(_agent_dropin(unit))


def agent_dropin_is(unit: str, tokens: "list[str]") -> bool:
    """True when the unit's agent drop-in holds exactly what the root helper writes for these tokens."""
    try:
        return Path(_agent_dropin(unit)).read_text() == _dropin_text(tokens)
    except (OSError, UnicodeDecodeError):
        return False


def remove_agent_dropin(unit: str) -> bool:
    """Runs the root helper's restore, at most 3 times, until its drop-in is gone.
    True when it is gone and every restore succeeded."""
    for _ in range(3):
        if not os.path.lexists(_agent_dropin(unit)):
            break
        res = _shared.svcconfig_op(_SVCCONFIG_WRAPPER, "restore", unit)
        if not res.get("ok"):
            log.warning("vllm drop-in restore failed: %s", res.get("error"))
            return False
    return not os.path.lexists(_agent_dropin(unit))


class _Service(NamedTuple):
    """Digests of a service without its start command: by file (None = unreadable), whether each EnvironmentFile
    is there (None = unreadable), and its environment."""
    files: dict
    env_files: dict
    env: str


def _digest(value: Any) -> str:
    return hashlib.sha256(repr(value).encode()).hexdigest()


def _env_file_there(path: str) -> Optional[bool]:
    """Whether an EnvironmentFile is there and readable; None when it can't be read."""
    try:
        os.stat(path)
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return None
    return True if os.access(path, os.R_OK) else None


def service_snapshot(unit: str) -> Optional[_Service]:
    """What the service is made of besides its start command and the agent's own drop-in; None when systemd can't say."""
    info = _unit_info(unit)
    if not info.get("unit_path"):
        return None
    files: dict[str, Optional[str]] = {}
    env_files: "list[str]" = []
    for path in [info["unit_path"], *(info.get("drop_ins") or [])]:
        if path == _agent_dropin(unit):
            continue
        try:
            text = Path(path).read_text()
        except (OSError, UnicodeDecodeError):
            files[path] = None
            continue
        lines = [(key.rstrip(_WS), value.strip(_WS)) for key, _sep, value in (
            line.partition("=") for line, _continued in _unit_lines(text) if line)]
        files[path] = _digest([line for line in lines if line[0] != "ExecStart"])
        env_files += [value.lstrip("-") for key, value in lines if key == "EnvironmentFile"]
    return _Service(files, {p: _env_file_there(p) for p in env_files},
                    _digest(sorted((info.get("environment") or {}).items())))


def service_changed(before: Optional[_Service], unit: str) -> bool:
    """True when the service differs from the snapshot; a part that can't be read in either one doesn't count."""
    now = service_snapshot(unit) if before else None
    if not before or not now:
        return False
    unknown = {path for s in (before, now) for path, digest in s.files.items() if digest is None}
    then_files, now_files = ({p: d for p, d in s.files.items() if p not in unknown} for s in (before, now))
    if then_files != now_files:
        return True
    pairs = [(before.env_files.get(p), now.env_files.get(p)) for p in {*before.env_files, *now.env_files}]
    if any(None not in pair and pair[0] != pair[1] for pair in pairs):
        return True
    return all(then == there for then, there in pairs) and before.env != now.env


def vllm_svcconfig_post(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    """Saves the start command, optionally with a restart; the next collector tick then detects again."""
    global _redetect_last
    _require_ctx().check_bearer(authorization); _vllm_check_enabled()
    cur = read_exec(unit_name())
    refused = edit_refusal(cur)
    if refused:
        return {"ok": False, "error": refused}
    head = shlex.split(body.get("binary", "") or "")
    if not _direct_launch(head):
        return {"ok": False, "error": "The new start command would no longer run vLLM."}
    args, tokens = body.get("args", []), _shared.build_svcconfig_tokens(head, body.get("args", []))
    if tokens and any(run_conditions.SECRET_MASK in t for t in tokens):
        restored = run_conditions.restore_tokens(tokens, cur["tokens"])
        if restored is None:
            return {"ok": False, "error": _MASK_LEFT}
        head, args = split_exec(restored)
    restart = bool(body.get("restart"))
    try:
        res = _svcconfig_write(head, args, restart=restart)
    finally:
        _unit_info_invalidate()
        _redetect_last = None
    if restart and res.get("timed_out") and str(res.get("error")).startswith("restart failed"):
        return {"ok": False, "error": f"The start command was saved, but {_late('restart', RESTART_TIMEOUT_S)}"}
    return res


# ── OpenAI passthrough (shared with providers/llama.py #214) ───────────

async def _vllm_openai_forward(sub: str, request: Request,
                               authorization: "Optional[str]"):
    """Narrow OpenAI passthrough to vLLM /v1/<sub>."""
    ctx = _require_ctx()
    ctx.check_bearer(authorization)
    _vllm_check_enabled()
    if rechecking():
        await asyncio.to_thread(_await_recheck)
    url = ctx.config.VLLM_API_URL
    headers = auth_headers(url)
    key_args: "dict[str, Any]" = {"extra_headers": headers, "direct": _is_here(url)} if headers else {}
    try:
        out = await _shared.openai_forward(sub, request, url, **key_args, **tls_args(url))
    except Exception as e:
        note_error(e.__context__ or e)
        raise
    note_answer(getattr(out, "status_code", None), headers)
    return out


async def vllm_openai_chat(request: Request,
                           authorization: Optional[str] = Header(default=None)):
    return await _vllm_openai_forward("chat/completions", request, authorization)


async def vllm_openai_completions(request: Request,
                                  authorization: Optional[str] = Header(default=None)):
    return await _vllm_openai_forward("completions", request, authorization)


# ── Run-time detection and saved settings (#1421) ─────────────────────

_DEFAULTS = {"VLLM_API_URL": "http://localhost:8000", "VLLM_SYSTEMD_UNIT": "vllm.service"}
_REDETECT_EVERY_S = 300.0
_EARLY_EVERY_S = 30.0
# How long after the first refusal the early passes go on while there is no key to send.
_REFUSED_FOR_S = 600.0
_auto_enabled = False
# One detection pass at a time; a second one is skipped, never waited for.
_pass_lock = threading.Lock()
# When the last pass took the lock.
_pass_since = 0.0


def _detect_module() -> Any:
    """The installer's detect_vllm module, from the folder llama's loader puts on sys.path."""
    from . import llama as _llama
    _llama._detect_module()
    import detect_vllm  # type: ignore[import-not-found]
    return detect_vllm


def _same_url(a: str, b: str) -> bool:
    from . import llama as _llama
    return _llama._norm_url(a or "") == _llama._norm_url(b or "")


def _facts_of(d: Any) -> dict[str, Any]:
    """The parts of a detection the agent keeps."""
    return {"found": bool(d.found), "running": bool(d.running), "container": bool(d.container),
            "unit": d.unit or "", "api_url": d.api_url or "", "model": d.model or "",
            "config_file": d.config_file or "", "needs_key": bool(d.needs_key),
            "listen": d.listen or ("" if d.container else d.host) or "", "holds_port": bool(d.holds_port)}


def _still_refused(now: float) -> bool:
    """True for a while after the first refusal, as long as no key is known that may go to the server."""
    return bool(_needs_key and _refused_since is not None and now - _refused_since < _REFUSED_FOR_S and not _found_key
                and (not _configured_key() or _key_held(getattr(_require_ctx().config, "VLLM_API_URL", "") or "")))


def _run_detect(cfg) -> Any:
    """One detector pass; remembers its facts for control, logs and the settings block while cfg is the config in use."""
    global _last_det, _redetect_last, _here_url, _early_due, _early_last, _found_key, _adopted, _pass_losses
    global _recheck_since, _permission_lost
    url = getattr(cfg, "VLLM_API_URL", "") or ""
    with _settings_lock:
        now, _pass_losses, responded = time.monotonic(), _losses, not _after_loss
        if cfg is _require_ctx().config:
            _redetect_last = now
            if _early_due or _still_refused(now):
                _early_due, _early_last = False, now
    here = "" if _is_elsewhere(url) else url
    with _settings_lock:
        if cfg is _require_ctx().config:
            _here_url = here
    d = _detect_module().detect(port_hint=api_port(url), unit_hint=unit_name(),
                                 unit_given="VLLM_SYSTEMD_UNIT" not in _detected)
    facts, found = _facts_of(d), _read_key(d)
    with _settings_lock:
        if cfg is not _require_ctx().config:
            return d
        kept = _pass_losses == _losses
        _last_det = facts
        _found_key = found if found and kept and found.source() != _refused_key else None
        if _adopted:
            _adopted = _adopted._replace(trusted=kept and _trusts(d, _adopted.url))
        if _found_key or (_adopted and _adopted.trusted) or (kept and (responded or d.identified)):
            _recheck_since, _permission_lost = None, False
        elif not d.running and d.unit_state != "activating":
            _recheck_since = None
    return d


def _det_facts(info: "dict[str, Any]") -> dict[str, Any]:
    """The last detection when it describes the configured server, else {}."""
    d, url = _last_det, getattr(_require_ctx().config, "VLLM_API_URL", "") or ""
    if not d.get("found"):
        return {}
    if d["api_url"]:
        return d if _shows_same(d["api_url"], url) else {}
    if d["unit"]:
        fits = d["unit"] == unit_name()
    else:
        fits = (_unit_state(info) != "active" and _leaves_unit(_require_ctx().config, info)) if d["container"] \
            else info.get("load_state") != "loaded"
    return d if fits and (_is_here(url) or (_unstable_url and _same_url(url, _unstable_url))) else {}


def _unit_state(info: "dict[str, Any]") -> str:
    """active, inactive, failed or none (not loaded); a unit on its way up counts as active."""
    if info.get("load_state") != "loaded":
        return "none"
    state = info.get("active_state") or ""
    if state in ("active", "activating", "reloading"):
        return "active"
    return "failed" if state == "failed" else "inactive"


def _is_open(cfg, key: str) -> bool:
    """True when detection may set the value: blank, detected before, or a default nobody saved."""
    cur = (getattr(cfg, key, "") or "").strip()
    if not cur or key in _detected:
        return True
    if key == "VLLM_API_URL" and _unstable_url and _same_url(cur, _unstable_url):
        return True
    saved = key in _saved_keys or key in getattr(cfg, "_explicit_keys", ())
    return not saved and (_same_url(cur, _DEFAULTS[key]) or with_suffix(cur) == _DEFAULTS[key])


def _saved_elsewhere(cfg, detected_url: str) -> bool:
    """True when the configured API address is a saved one on another computer."""
    url = getattr(cfg, "VLLM_API_URL", "") or ""
    return not _is_open(cfg, "VLLM_API_URL") and not _same_url(detected_url, url) and not _is_here(url)


def _leaves_unit(cfg, info: "dict[str, Any]") -> bool:
    """True unless the configured service is a saved one that is stopped."""
    return _is_open(cfg, "VLLM_SYSTEMD_UNIT") or _unit_state(info) not in ("inactive", "failed")


def _takes_url(cfg, d: Any, info: "dict[str, Any]") -> bool:
    """True when the detected server's address may be used: the service in use, or a container or a server outside
    any service unless a saved service is idle."""
    if d.unit and not d.container:
        return d.unit == unit_name()
    return (d.running or d.container) and _leaves_unit(cfg, info)


def _use_unit(cfg, d: Any, state: str) -> None:
    """Takes the detected service in memory: over one that isn't loaded, or an open one when the server runs."""
    if not d.unit or d.unit == unit_name():
        return
    gone = state not in ("", "loaded")
    if not gone and not (_is_open(cfg, "VLLM_SYSTEMD_UNIT") and (d.running or state != "loaded")):
        return
    cfg.VLLM_SYSTEMD_UNIT = d.unit
    _detected.pop("VLLM_SYSTEMD_UNIT", None)
    if gone or d.unit != _DEFAULTS["VLLM_SYSTEMD_UNIT"]:
        _detected["VLLM_SYSTEMD_UNIT"] = d.unit


def _use_url(cfg, d: Any) -> None:
    """Takes the detected API address in memory when the configured one is open to it."""
    global _unstable_url, _adopted
    if not d.api_url or not _is_open(cfg, "VLLM_API_URL"):
        return
    if not _same_url(d.api_url, cfg.VLLM_API_URL):
        given = _adopted.given if _adopted else cfg.VLLM_API_URL or ""
        _adopted = _Adopted(given, d.api_url, _pass_losses == _losses and _trusts(d, d.api_url))
        cfg.VLLM_API_URL = d.api_url
    _detected.pop("VLLM_API_URL", None)
    _unstable_url = "" if d.stable_url else d.api_url
    if d.stable_url and not _same_url(d.api_url, _DEFAULTS["VLLM_API_URL"]):
        _detected["VLLM_API_URL"] = d.api_url


def _apply_detection(cfg, d: Any) -> None:
    """Puts the detected service and API address into CONFIG in memory; a saved address elsewhere gets no service."""
    if not d.found:
        return
    unit = unit_name()
    info = _unit_info(unit) if unit else {"load_state": "not-found"}
    elsewhere = bool(d.unit and d.unit != unit and _saved_elsewhere(cfg, d.api_url))
    with _settings_lock:
        if cfg is not _require_ctx().config:
            return
        if not elsewhere:
            _use_unit(cfg, d, info.get("load_state") or "")
        if _takes_url(cfg, d, info):
            _use_url(cfg, d)


def _detect_pass() -> None:
    """One detection pass; the caller holds _pass_lock."""
    cfg = _require_ctx().config
    try:
        if cfg.VLLM_ENABLED:
            _apply_detection(cfg, _run_detect(cfg))
    except Exception as e:
        log.warning("vLLM detection unavailable: %s", e)


def _take_pass() -> bool:
    """Takes _pass_lock for a new pass; False while another one runs."""
    global _pass_since
    if not _pass_lock.acquire(blocking=False):
        return False
    _pass_since = time.monotonic()
    return True


def vllm_startup_detect() -> None:
    """Finds the vLLM server and uses its address and service where none was saved."""
    if _require_ctx().config.VLLM_ENABLED and _take_pass():
        try:
            _detect_pass()
        finally:
            _pass_lock.release()


def _detect_due() -> bool:
    """True every 300 s, and at most every 30 s once the API stopped answering or while it refuses requests."""
    now = time.monotonic()
    if (_early_due or _still_refused(now)) and (_early_last is None or now - _early_last >= _EARLY_EVERY_S):
        return True
    return _redetect_last is None or now - _redetect_last >= _REDETECT_EVERY_S


def _in_background(run: Any) -> bool:
    """Starts one detection pass in its own thread; always False."""
    threading.Thread(target=run, name="vllm-detect", daemon=True).start()
    return False


def _start_pass(run: Any, wanted: Any = lambda: True) -> bool:
    """Starts run in the background with _pass_lock held until it ends, unless a pass runs or wanted() is false by then."""
    def locked() -> bool:
        try:
            return bool(run())
        finally:
            _pass_lock.release()

    if not _take_pass():
        return False
    started = False
    try:
        if wanted():
            started = True
            return _in_background(locked)
        return False
    except RuntimeError:
        started = False
        raise
    finally:
        if not started:
            _pass_lock.release()


def vllm_redetect_tick() -> None:
    """Collector hook every 300 s: detection until the API answers from a server seen outside a container,
    and for as long as a key goes to an address that detection chose, or is held back from it."""
    if _pass_lock.locked() or not _detect_due() or (
            _api_ok and not _early_due and _last_det.get("running") and not _last_det.get("container")
            and not _key_to_detected() and not _key_held(getattr(_require_ctx().config, "VLLM_API_URL", "") or "")):
        return
    _start_pass(_detect_pass)


def mark_auto_enabled() -> None:
    """Records that detection turned vLLM on; Save then writes VLLM_ENABLED too."""
    global _auto_enabled
    _auto_enabled = True


def vllm_auto_enable_tick() -> bool:
    """Collector hook for role=auto hosts with vLLM off: starts a pass that enables it when a server or its service appears."""
    cfg = _require_ctx().config
    if cfg.VLLM_ENABLED:
        _settle_role(cfg)
    if not _may_auto_enable(cfg) or _pass_lock.locked() or not _detect_due():
        return False
    return _start_pass(_auto_enable_pass)


def _settle_role(cfg) -> None:
    """Makes a detected role mixed when another provider was turned on while the pass turned vLLM on."""
    others = getattr(cfg, "LLAMA_ENABLED", False) or getattr(cfg, "LMS_ENABLED", False)
    if others and getattr(cfg, "_auto_role", False) and str(cfg.AGENT_ROLE).endswith("_host"):
        cfg.AGENT_ROLE = "mixed"


def _may_auto_enable(cfg) -> bool:
    return not cfg.VLLM_ENABLED and getattr(cfg, "_auto_role", False) and getattr(cfg, "VLLM_AUTODETECT", True)


def _auto_enable_pass() -> bool:
    """One auto-enable pass; True when vLLM was turned on. The caller holds _pass_lock."""
    try:
        cfg = _require_ctx().config
        return _may_auto_enable(cfg) and _auto_enable(cfg)
    except Exception as e:
        log.debug("vLLM auto-enable failed: %s", e)
        return False


def _auto_enable(cfg) -> bool:
    """Runs the detector, else looks for the configured service by name; sets address and service, then turns vLLM on."""
    unit, d = unit_name(), None
    try:
        d = _run_detect(cfg)
    except Exception as e:
        log.debug("vLLM auto-enable probe failed: %s", e)
    found = bool(d and d.found)
    if not found and not (unit and _unit_info(unit).get("load_state") == "loaded"):
        return False
    if found:
        try:
            _apply_detection(cfg, d)
        except Exception as e:
            log.debug("vLLM auto-enable detection failed: %s", e)
    with _settings_lock:
        if cfg is not _require_ctx().config:
            return False
        mark_auto_enabled()
        others = getattr(cfg, "LLAMA_ENABLED", False) or getattr(cfg, "LMS_ENABLED", False)
        cfg.AGENT_ROLE = "mixed" if others else "vllm_host"
        cfg.VLLM_ENABLED = True
    log.warning("vLLM found (service %s, port %s): vLLM support enabled; save the settings on the dashboard",
                (found and d.unit) or unit or "none", (found and d.port) or "?")
    return True


def _settings_source() -> str:
    """detected (Save has something to write), saved or default."""
    if _detected or _auto_enabled:
        return "detected"
    cfg = _require_ctx().config
    return "saved" if _saved_keys or not all(_is_open(cfg, k) for k in _DEFAULTS) else "default"


def _values_to_save(cfg, loaded_unit: str) -> dict[str, Any]:
    """What Save writes: detected values and, after an auto-enable, VLLM_ENABLED with the confirmed address and service."""
    values: dict[str, Any] = dict(_detected)
    if not _auto_enabled:
        return values
    url = (getattr(cfg, "VLLM_API_URL", "") or "").strip()
    if url and _same_url(url, _last_det.get("api_url", "")) and not _unstable_url:
        values["VLLM_API_URL"] = url
    if loaded_unit and loaded_unit == unit_name() and not _last_det.get("container"):
        values["VLLM_SYSTEMD_UNIT"] = unit_name()
    values["VLLM_ENABLED"] = True
    return values


def vllm_settings_block() -> dict[str, Any]:
    """The `vllm.settings` block of a sample: the server's address, service and what the agent can do with it."""
    cfg, unit = _require_ctx().config, unit_name()
    info = _unit_cached(unit) if unit else {}
    facts, control = _det_facts(info), control_state(info)
    container, loaded = bool(facts.get("container")), info.get("load_state") == "loaded"
    return {
        "settings_source": _settings_source(), "api_url": getattr(cfg, "VLLM_API_URL", "") or "",
        "unit": unit if loaded else "", "unit_state": _unit_state(info), "start_failing": _start_seen[2],
        "model": _served_model or facts.get("model", ""), "container": container,
        "controllable": control["controllable"], "control_reason": control["reason"],
        "needs_key": bool(facts.get("needs_key")) if _needs_key is None else _needs_key,
        "key_set": bool(auth_headers()), "key_note": key_note(),
        **({"rechecking": True} if rechecking() else {}), "config_file": facts.get("config_file", ""),
        "unit_user": (info.get("unit_user") or "root") if loaded else "",
        "agent_user": getattr(cfg, "AGENT_USER", "") or _agent_user(),
        "helper_update": (loaded and not container and not _granted_unit(unit)
                          and _shared.wrapper_version(_SVCCONFIG_WRAPPER) < 3),
        "root_update_cmd": _root_update_cmd(), "install_type": _install_type(),
    }


def vllm_settings_save(body: Optional[dict] = None, authorization: Optional[str] = Header(default=None)) -> Any:
    """Writes the detected vLLM settings into agent_config.yaml and marks them saved."""
    global _auto_enabled, _adopted
    from . import llama as _llama
    _require_ctx().check_bearer(authorization); _vllm_check_enabled()
    cfg, unit = _require_ctx().config, unit_name()
    loaded_unit = unit if unit and _unit_cached(unit).get("load_state") == "loaded" else ""
    if loaded_unit and _auto_enabled and _saved_elsewhere(cfg, _last_det.get("api_url", "")):
        loaded_unit = ""
    with _settings_lock:
        if _settings_source() != "detected":
            return _llama._json_reply(409, {"reason": "not-detected",
                                            "detail": "There are no detected settings to save."})
        path = getattr(cfg, "_loaded_from", None)
        if not path:
            return _llama._json_reply(500, {"error": "no agent_config.yaml is loaded"})
        values = _values_to_save(cfg, loaded_unit)
        try:
            llama_inventory.set_yaml_keys(path, values)
        except OSError as e:
            log.warning("vLLM settings save: %s", e)
            return _llama._json_reply(500, {"error": f"could not write the agent config ({_shared.err_kind(e)})"})
        for k, v in values.items():
            if _detected.get(k) == v:
                del _detected[k]
        _saved_keys.update(values)
        if "VLLM_API_URL" in values:
            _adopted = _Adopted(values["VLLM_API_URL"], "", False)
        _auto_enabled = False
        return {"ok": True, "saved": values, "settings_source": _settings_source()}


# ── LoRA adapters (opt-in; vLLM exposes these in trusted envs only) ────

def _vllm_lora_guard() -> None:
    if not getattr(_require_ctx().config, "VLLM_LORA_ENABLED", False):
        raise HTTPException(status_code=503,
                            detail="vllm LoRA endpoints not enabled (VLLM_LORA_ENABLED)")


def vllm_lora_load(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    ctx = _require_ctx()
    ctx.check_bearer(authorization); _vllm_check_enabled(); _vllm_lora_guard()
    name, path = body.get("lora_name"), body.get("lora_path")
    if not (name and path):
        raise HTTPException(status_code=400, detail="lora_name and lora_path required")
    try:
        r = api_request("post", "/v1/load_lora_adapter", 60, json={"lora_name": name, "lora_path": path})
        reconcile_now()
        return {"ok": r.ok, "status": r.status_code, "output": hide_secrets(r.text[:500])}
    except Exception as e:
        reconcile_now()
        return {"ok": False, "error": str(e)}


def vllm_lora_unload(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    ctx = _require_ctx()
    ctx.check_bearer(authorization); _vllm_check_enabled(); _vllm_lora_guard()
    name = body.get("lora_name")
    if not name:
        raise HTTPException(status_code=400, detail="lora_name required")
    try:
        r = api_request("post", "/v1/unload_lora_adapter", 60, json={"lora_name": name})
        reconcile_now()
        return {"ok": r.ok, "status": r.status_code, "output": hide_secrets(r.text[:500])}
    except Exception as e:
        reconcile_now()
        return {"ok": False, "error": str(e)}


# ── Route registration ─────────────────────────────────────────────────

_ROUTES: tuple = (
    # (method, path, handler)
    ("GET",  "/vllm/server/status",  vllm_server_status_endpoint),
    ("POST", "/vllm/server/start",   vllm_server_start_endpoint),
    ("POST", "/vllm/server/stop",    vllm_server_stop_endpoint),
    ("POST", "/vllm/server/restart", vllm_server_restart_endpoint),
    ("GET",  "/vllm/server/svcconfig", vllm_svcconfig_get),
    ("POST", "/vllm/server/svcconfig", vllm_svcconfig_post),
    ("GET",  "/vllm/log/tail",       vllm_log_tail),
    ("GET",  "/vllm/log/stream",     vllm_log_stream),
    ("GET",  "/vllm/models",         vllm_models_endpoint),
    ("POST", "/vllm/openai/chat/completions", vllm_openai_chat),
    ("POST", "/vllm/openai/completions",      vllm_openai_completions),
    ("POST", "/vllm/lora/load",      vllm_lora_load),
    ("POST", "/vllm/lora/unload",    vllm_lora_unload),
    ("POST", "/vllm/settings/save",  vllm_settings_save),
)


def register_routes(app) -> None:
    for method, path, handler in _ROUTES:
        app.add_api_route(path, handler, methods=[method])
