"""OpenAI-compatible inference gateway (#214, vllm #125, multi-pool #493).
/v1/models merges every gateway provider's pool; /v1/chat|completions resolve
the owning provider per model (pin > model index > llama), then route within
it: pin > ?agent= picker > least busy > pool RR > default. Completion
responses for _USAGE_COUNTED_PROVIDERS also feed gateway_usage token counters
(#496); the stream usage probe (#649, #1069) applies to every provider."""
from __future__ import annotations

import hashlib
import json
import logging
import queue
import threading
import time
from collections import OrderedDict
from typing import Callable

import requests
from flask import Response, jsonify, request as flask_request

import agent_registry
import auth
import energy
import forecast_wiring
import gateway_usage
import lms_native
import provider_state
import providers
import proxies
import stream_pool
from config.unified_config import settings

log = logging.getLogger("llm-systems-manager.gateway")

# Providers whose tokens are counted from proxied response usage (#496).
_USAGE_COUNTED_PROVIDERS = ("lms",)

# Upstream statuses that advance failover to the next candidate; every other
# status (incl. 500/504) is relayed verbatim to the client (#630).
_FAILOVER_STATUSES = (502, 503)

# Client hint on stream-pool 503s; slots normally drain within seconds (#628).
_POOL_RETRY_AFTER_S = 5

_POOL_READ_WARN_INTERVAL_S = 60.0
_pool_read_warn = {"ts": 0.0}
_pool_read_warn_lock = threading.Lock()


def _warn_pool_read_failed(e: Exception) -> None:
    """Rate-limited warning for pool-id read failures in _candidates (#632)."""
    with _pool_read_warn_lock:
        now = time.monotonic()
        if now - _pool_read_warn["ts"] < _POOL_READ_WARN_INTERVAL_S:
            return
        _pool_read_warn["ts"] = now
    log.warning("gateway: pool id read failed (%s: %s); treating pool as empty",
                type(e).__name__, e)


# Per-provider gateway sub-path -> agent passthrough route (allowlist), for
# every gateway_enabled spec. The Flask routes stay per-provider (bottom).
# Built once at import; a gateway_enabled change takes effect on restart (#651).
# Label handed to dashboard-session callers (no bearer presented).
GATEWAY_SESSION_LABEL = "session"

_GATEWAY_SUBS = ("chat/completions", "completions")
_GATEWAY_PROVIDERS = tuple(
    p for p in providers.names()
    if getattr(providers.get(p), "gateway_enabled", False))
_AGENT_PATHS = {p: {s: f"/{p}/openai/{s}" for s in _GATEWAY_SUBS}
                for p in _GATEWAY_PROVIDERS}
_MODELS_PATHS = {p: f"/{p}/models" for p in _GATEWAY_PROVIDERS}
NATIVE_CHAT_PATH = "/lms/native/chat"


def _gw_cfg():
    return getattr(settings.manager, "gateway", None)


def _gw_enabled() -> bool:
    return bool(getattr(_gw_cfg(), "enabled", True))


def _read_timeout_s() -> float:
    return float(getattr(_gw_cfg(), "read_timeout_s", 600.0) or 600.0)


def _cooldown_s() -> float:
    return float(getattr(_gw_cfg(), "cooldown_s", 30.0))


def _stall_timeout_s() -> float:
    return float(getattr(_gw_cfg(), "stall_timeout_s", 60.0) or 60.0)


def _first_token_timeout_s() -> float:
    return float(getattr(_gw_cfg(), "first_token_timeout_s", 120.0) or 120.0)


# agent_id -> time.monotonic() until which a failed host is routed last (#1487).
_cooldown: "dict[str, float]" = {}
_cooldown_lock = threading.Lock()


def _note_failed(aid) -> None:
    """Puts a host that just failed at the back of the line for cooldown_s;
    drops expired entries of other hosts."""
    secs = _cooldown_s()
    if not aid or secs <= 0:
        return
    with _cooldown_lock:
        now = time.monotonic()
        for k in [k for k, until in _cooldown.items() if until <= now]:
            del _cooldown[k]
        _cooldown[aid] = now + secs


def _note_ok(aid) -> None:
    """Ends a host's cooldown after a successful answer."""
    if aid:
        with _cooldown_lock:
            _cooldown.pop(aid, None)


def _cooling(aid) -> bool:
    """True while a host's cooldown runs; drops an expired entry."""
    if not aid:
        return False
    with _cooldown_lock:
        until = _cooldown.get(aid)
        if until is None:
            return False
        if time.monotonic() < until:
            return True
        _cooldown.pop(aid, None)
        return False


_AFFINITY_TTL_S = 30 * 60
_AFFINITY_MAX = 2048
# (provider, model_id, conversation key) -> (agent_id, time.monotonic()) of the last serve (#1489).
_affinity: "OrderedDict[tuple, tuple]" = OrderedDict()
_affinity_lock = threading.Lock()


def _affinity_key(body, label="") -> "str | None":
    """Hash of the caller label plus a chat body's messages up to and including the first
    user message; None without one or when the messages are not JSON-serialisable."""
    msgs = body.get("messages") if isinstance(body, dict) else None
    if not isinstance(msgs, list):
        return None
    for i, m in enumerate(msgs):
        if isinstance(m, dict) and m.get("role") == "user":
            try:
                blob = json.dumps([label or "", msgs[:i + 1]], sort_keys=True, ensure_ascii=False)
            except (TypeError, ValueError):
                return None
            return hashlib.sha256(blob.encode("utf-8")).hexdigest()
    return None


class _AffinityKey:
    """Conversation key computed on the first call; `value` stays None until then."""
    __slots__ = ("_body", "_label", "_done", "value")

    def __init__(self, body, label=""):
        self._body, self._label, self._done, self.value = body, label, False, None

    def __call__(self) -> "str | None":
        if not self._done:
            self._done = True
            self.value = _affinity_key(self._body, self._label)
        return self.value


def _affinity_note(provider, model_id, affinity, aid) -> None:
    """Remembers the host that served a conversation when its key was computed;
    evicts the oldest past _AFFINITY_MAX."""
    key = getattr(affinity, "value", None)
    if not key or not aid:
        return
    with _affinity_lock:
        _affinity[(provider, model_id, key)] = (aid, time.monotonic())
        _affinity.move_to_end((provider, model_id, key))
        while len(_affinity) > _AFFINITY_MAX:
            _affinity.popitem(last=False)


def _affinity_get(provider, model_id, key) -> "str | None":
    """Host remembered for a conversation within _AFFINITY_TTL_S; drops an expired entry."""
    if not key:
        return None
    with _affinity_lock:
        hit = _affinity.get((provider, model_id, key))
        if hit is None:
            return None
        if time.monotonic() - hit[1] > _AFFINITY_TTL_S:
            _affinity.pop((provider, model_id, key), None)
            return None
        return hit[0]


def _oai_error(message: str, status: int, err_type: str = "unavailable") -> Response:
    body = {"error": {"message": message, "type": err_type, "code": status}}
    return Response(json.dumps(body), status=status, mimetype="application/json")


def _label(agent: dict) -> str:
    return f"{(agent.get('agent_id') or '')[:8]}@{agent.get('hostname') or '?'}"


def _client_identity() -> "tuple[str, str]":
    """(label, ip) for the caller: its api-key label, else the session label."""
    label = auth.gateway_key_label() or GATEWAY_SESSION_LABEL
    return label, (flask_request.remote_addr or "")


def _proxied_to_header(agent: dict) -> dict:
    """X-Proxied-To header dict, or {} when gateway.expose_proxied_to
    is off (#631)."""
    if bool(getattr(_gw_cfg(), "expose_proxied_to", True)):
        return {"X-Proxied-To": _label(agent)}
    return {}


def _candidates(model_id, agent_id, provider="llama", advance_rr=True, affinity=None,
                include_held=False) -> list:
    """Failover list: pin/picker (unless cooling), live hosts serving model_id, other live, non-live;
    hosts on hold are left out unless include_held.
    With advance_rr, cooling hosts go last within their group, then least busy (RR breaks ties),
    and the conversation's host (affinity() -> key) follows the pin/picker when healthy and no
    busier; advance_rr=False resolves pin/picker but never advances pool RR (#625, #652)."""
    ordered, seen = [], set()

    def _add(agent):
        aid = (agent or {}).get("agent_id")
        if agent and aid and aid not in seen and (include_held or agent_registry.hold_until(agent) is None):
            seen.add(aid)
            ordered.append(agent)

    primary = None
    if advance_rr or model_id or agent_id:
        try:
            primary, override = proxies._resolve_target(provider, model_id,
                                                        agent_id,
                                                        allow_pool=advance_rr)
            if override == "pin":
                log.info("gateway: model pin overrode ?agent=%s for model %s",
                         (agent_id or "")[:8], model_id)
        except Exception as e:
            log.warning("gateway: resolve failed: %s", e)
            primary = None
    _add(primary)
    ids: list = []
    spec = providers.get(provider)
    if spec and spec.default_picker == "pool":
        try:
            data = agent_registry.load_agents()
            ids = list((data.get("global") or {}).get(f"{provider}_pool") or [])
        except Exception as e:
            _warn_pool_read_failed(e)
            ids = []
    did = agent_registry.default_agent_id_for(provider)
    if did:
        ids.append(did)
    cap = spec.capability_key if spec else provider
    for aid in ids:
        agent = agent_registry.resolve_agent_by_id(aid, capability=cap)
        _add(agent)
    # Order live backends first, non-live after as failover — so a stale/down
    # agent (incl. an explicit ?agent= pick) never jumps ahead but stays reachable.
    live, rest = [], []
    for a in ordered:
        (live if agent_registry.agent_liveness(a) == "live" else rest).append(a)
    srv = _serving_agent_ids(provider, model_id) if model_id else set()
    if (model_id and not include_held and _held_placed(provider, model_id)
            and not any(a.get("agent_id") in srv for a in ordered)):
        return []
    explicit = (_explicit_primary_id(primary, agent_id, provider, model_id)
                if primary else None)
    # Stable sort: non-cooling explicit primary, serving hosts, not cooling, least busy
    # (cooling and busy on routing calls only, advance_rr=True); ties keep RR order.
    busy_sort = advance_rr
    cool = {a.get("agent_id"): _cooling(a.get("agent_id")) for a in live} if busy_sort else {}
    busy = {a.get("agent_id"): _busy(provider, a) for a in live} if busy_sort else {}
    live.sort(key=lambda a: (a.get("agent_id") != explicit or cool.get(a.get("agent_id"), False),
                             bool(srv) and a.get("agent_id") not in srv,
                             cool.get(a.get("agent_id"), False),
                             busy.get(a.get("agent_id"), 0)))
    if busy_sort and affinity and len(live) > 1:
        _promote_affinity(live, _affinity_get(provider, model_id, affinity()),
                          explicit, srv, cool, busy)
    return live + rest


def _promote_affinity(live, sticky, explicit, srv, cool, busy) -> None:
    """Moves the remembered host (in place) to right after a non-cooling explicit primary, when it is
    live, not cooling, serving, and no busier than any other serving non-cooling non-explicit host."""
    if not sticky or sticky == explicit or cool.get(sticky) or (srv and sticky not in srv):
        return
    idx = next((i for i, a in enumerate(live) if a.get("agent_id") == sticky), None)
    if idx is None:
        return
    others = [busy.get(a.get("agent_id"), 0) for a in live
              if a.get("agent_id") not in (sticky, explicit) and not cool.get(a.get("agent_id"))
              and (not srv or a.get("agent_id") in srv)]
    if others and busy.get(sticky, 0) > min(others):
        return
    host = live.pop(idx)
    head = 1 if (live and explicit and live[0].get("agent_id") == explicit
                 and not cool.get(explicit)) else 0
    live.insert(head, host)


def _busy(provider, agent) -> int:
    """Requests in progress on a host: max of gateway in-flight and provider-reported busy."""
    aid = (agent or {}).get("agent_id")
    n = 0
    try:
        n = gateway_usage.inflight(aid) if aid else 0
        wrap = provider_state.STORE.get(provider, aid) or {}
        sample = wrap.get("sample") if isinstance(wrap.get("sample"), dict) else {}
        return max(n, _host_busy(provider, sample))
    except Exception as e:
        log.debug("gateway: busy lookup failed for %s: %s", (aid or "")[:8], type(e).__name__)
        return n


def _explicit_primary_id(primary, agent_id, provider, model_id) -> "str | None":
    """agent_id of the resolved primary when it came from a model pin or an
    explicit ?agent= pick; None for RR/default picks."""
    pid = (primary or {}).get("agent_id")
    if not pid:
        return None
    if agent_id and pid == agent_id:
        return pid
    try:
        pinned = agent_registry.pinned_agent(provider, model_id)
    except Exception:
        return None
    return pid if (pinned and pinned.get("agent_id") == pid) else None


def _forward_json(agent: dict, path: str, body: dict):
    r, _tried, err = agent_registry.agent_request(
        "POST", agent, path, json=body,
        headers={"Authorization": f"Bearer {agent.get('token') or ''}"},
        timeout=(4, _read_timeout_s()))
    return (r, None) if r is not None else (None, err)


_TIMED_OUT = object()  # _dial_stream result: every URL hit the caller's read timeout


def _dial_stream(agent: dict, path: str, body: dict, read_timeout: "float | None" = None):
    """Opens the upstream stream on the first callback URL that answers; None when none did.
    With read_timeout set, returns _TIMED_OUT when a read timeout was the only failure."""
    token = agent.get("token") or ""
    timed_out = False
    for base in agent_registry.agent_callback_urls(agent):
        url = f"{base}{path}"
        try:
            r = agent_registry.agent_http(agent).post(
                url, json=body, stream=True,
                headers={"Authorization": f"Bearer {token}"},
                timeout=(5, read_timeout or _read_timeout_s()),
                **agent_registry.agent_tls_kwargs(url))
            agent_registry.note_dial_result(agent, base, True)
            return r
        except requests.exceptions.RequestException as e:
            timed_out |= bool(read_timeout) and isinstance(e, requests.exceptions.ReadTimeout)
            agent_registry.note_dial_error(agent, base, e)
            log.debug("gateway dial %s failed: %s", url, type(e).__name__)
    return _TIMED_OUT if timed_out else None


_END = object()  # _Drain: the upstream ended cleanly


class _Drain:
    """Reads source() on a daemon thread into a bounded queue, then _END or the exception
    that ended it; get() returns None when nothing came within its timeout."""

    def __init__(self, source, upstream, what: str):
        self._q: "queue.Queue" = queue.Queue(maxsize=64)
        self._stop, self._done = threading.Event(), threading.Event()
        self._closing = threading.Lock()
        self._upstream, self._what = upstream, what
        threading.Thread(target=self._run, args=(source,), name="gw-drain", daemon=True).start()

    def _put(self, item) -> None:
        while not self._stop.is_set():
            try:
                self._q.put(item, timeout=1.0)
                return
            except queue.Full:
                continue

    def _run(self, source) -> None:
        end = _END
        try:
            for chunk in source():
                if self._stop.is_set():
                    break
                if chunk != b"" and chunk != "":
                    self._put(chunk)
        except Exception as e:
            if not self._stop.is_set():
                end = e
                log.debug("gateway %s read ended: %s", self._what, type(e).__name__)
        finally:
            self._done.set()
            self._put(end)

    def get(self, timeout: float):
        try:
            return self._q.get(timeout=max(0.0, timeout))
        except queue.Empty:
            return None

    def close(self) -> None:
        """Stops the thread, unblocks a read still in progress, and closes the upstream; runs once."""
        if not self._closing.acquire(blocking=False):
            return
        self._stop.set()
        if not self._done.is_set():
            shutdown = getattr(getattr(self._upstream, "raw", None), "shutdown", None)
            if callable(shutdown):
                try:
                    shutdown()
                except Exception as e:
                    log.debug("gateway %s read shutdown failed: %s", self._what, type(e).__name__)
        try:
            self._upstream.close()
        except Exception as e:
            log.debug("gateway %s close failed: %s", self._what, type(e).__name__)


_ANSWER_DELTA_KEYS = ("content", "reasoning_content", "reasoning", "tool_calls")
_FIRST_LINE_MAX = 1 << 20


def _starts_answer(obj) -> bool:
    """False only for a chunk whose choices carry no content, reasoning, tool call, text or
    finish_reason (a role-only delta); errors, usage-only and other shapes count."""
    if not isinstance(obj, dict) or "error" in obj:
        return True
    choices = obj.get("choices")
    if not isinstance(choices, list) or not choices:
        return True
    for c in choices:
        if not isinstance(c, dict) or c.get("finish_reason") or c.get("text"):
            return True
        delta = c.get("delta")
        if isinstance(delta, dict):
            if any(delta.get(k) for k in _ANSWER_DELTA_KEYS):
                return True
        elif "text" not in c:
            return True
    return False


def _line_starts_answer(line: bytes) -> bool:
    """True for a `data:` line whose payload starts the answer; non-JSON payloads count."""
    if not line.startswith(b"data:"):
        return False
    try:
        return _starts_answer(json.loads(line[5:].strip()))
    except ValueError:
        return True


def _await_first_data(drain: _Drain, timeout: float) -> "tuple[list, str]":
    """Reads the drain until a complete `data:` line starts the answer, the upstream ends or
    fails, or timeout passes; returns (chunks read, "data" | "end" | "dropped" | "timeout")."""
    head: list = []
    line = b""
    deadline = time.monotonic() + timeout
    while True:
        item = drain.get(deadline - time.monotonic())
        if item is None:
            return head, "timeout"
        if item is _END:
            return head, "end"
        if isinstance(item, BaseException):
            return head, "dropped"
        head.append(item)
        parts = (line + item).split(b"\n")
        line = parts.pop()
        if any(_line_starts_answer(p.rstrip(b"\r")) for p in parts) or len(line) > _FIRST_LINE_MAX:
            return head, "data"


def _cut_event(message: str, tail: bytes) -> bytes:
    """OpenAI-style error event, after a line break when the relayed bytes ended mid-event."""
    sep = b"" if (not tail or tail.endswith(b"\n\n")) else (b"\n" if tail.endswith(b"\n") else b"\n\n")
    ev = {"error": {"message": message, "type": "upstream", "code": 502}}
    return sep + b"data: " + json.dumps(ev).encode() + b"\n\n"


def _relay(drain: _Drain, head: list, host: str):
    """Yields head, then upstream chunks with a keepalive comment on idle (between lines only) until
    the upstream ends; a stall, a read failure or the lifetime cap ends it with one error event."""
    stall = _stall_timeout_s()
    keepalive = proxies._STREAM_KEEPALIVE_S
    deadline = time.monotonic() + proxies._STREAM_OP_MAX_LIFETIME_S
    tail = b""
    try:
        for chunk in head:
            tail = (tail + chunk)[-2:]
            yield chunk
        last = time.monotonic()
        while True:
            now = time.monotonic()
            if now >= deadline:
                cut = "stream lifetime exceeded"
            else:
                item = drain.get(min(keepalive, last + stall - now, deadline - now))
                if item is None:
                    if time.monotonic() >= deadline:
                        continue
                    if time.monotonic() - last < stall:
                        if tail == b"\n\n":
                            yield b": ka\n\n"
                            tail = b"\n\n"
                        continue
                    cut = "upstream stalled"
                elif item is _END:
                    return
                elif isinstance(item, BaseException):
                    cut = "upstream dropped"
                else:
                    last = time.monotonic()
                    tail = (tail + item)[-2:]
                    yield item
                    continue
            log.info("gateway stream from %s ended: %s", host, cut)
            gateway_usage.record_error()
            yield _cut_event(cut, tail)
            return
    finally:
        drain.close()


def _with_usage_probe(body: dict) -> "tuple[dict, bool]":
    """Copy with stream_options.include_usage when the client sent none."""
    if "stream_options" in body:
        return body, False
    return {**body, "stream_options": {"include_usage": True}}, True


class GatewayError(RuntimeError):
    """Completion could not be served; status/err_type mirror _oai_error."""
    def __init__(self, message: str, status: int = 503, err_type: str = "unavailable"):
        super().__init__(message)
        self.status, self.err_type = status, err_type


_BAD_MODEL = "model must be a string"


def _model_ok(body: dict) -> bool:
    """True when `model` is absent, null or a string."""
    return isinstance(body.get("model"), (str, type(None)))


def _resolve(body: dict, provider):
    if not _gw_enabled():
        raise GatewayError("gateway disabled", 503, "disabled")
    if not _model_ok(body):
        raise GatewayError(_BAD_MODEL, 400, "invalid_request_error")
    model_id = body.get("model") or None
    return model_id, (provider or _provider_for_model(model_id))


def _held_placed(provider: str, model_id: str) -> bool:
    """True when a host on hold had model_id loaded when its hold began."""
    try:
        agents = (agent_registry.load_agents().get("agents") or {}).values()
    except Exception as e:
        _warn_pool_read_failed(e)
        return False
    return any(agent_registry.hold_until(a) is not None
               and model_id in (((a or {}).get("hold_loaded") or {}).get(provider) or [])
               for a in agents)


def _hold_emptied(provider: str, model_id) -> bool:
    """True when hosts on hold are why no candidate is left."""
    try:
        return bool(_candidates(model_id, None, provider, advance_rr=False, include_held=True))
    except Exception as e:
        log.warning("gateway: hold check failed: %s", e)
        return False


def _no_backend(provider: str, errors: list, model_id=None) -> GatewayError:
    if not errors and _hold_emptied(provider, model_id):
        return GatewayError(f"every {provider} backend is on hold", 503)
    if not errors:
        return GatewayError(f"no {provider} backend registered", 404, "no_backend")
    return GatewayError(f"no {provider} backend available", 503)


def _finish_of(obj) -> str:
    """finish_reason of the first choice, or "-"."""
    try:
        return str((obj.get("choices") or [{}])[0].get("finish_reason") or "-")
    except Exception:
        return "-"


def complete_json(body: dict, *, label: str, provider=None) -> dict:
    """In-process non-streaming completion with pool failover; usage under `label`."""
    model_id, provider = _resolve(body, provider)
    path = _AGENT_PATHS[provider]["chat/completions"]
    akey = _AffinityKey(body, label)
    client = gateway_usage.client_begin(label, "", model=model_id)
    errors: list = []
    timed_out = False
    t0 = time.perf_counter()
    _dbg = log.isEnabledFor(logging.DEBUG)
    try:
        cands = _candidates(model_id, None, provider, affinity=akey)
        if cands:
            forecast_wiring.count_gateway(model_id, "requests")
        if _dbg:
            log.debug("gateway completion label=%s model=%s provider=%s stream=%s candidates=%d",
                      label, model_id or "-", provider, False, len(cands))
        for agent in cands:
            aid = agent.get("agent_id")
            gateway_usage.begin(aid)
            try:
                r, err = _forward_json(agent, path, {**body, "stream": False})
            finally:
                gateway_usage.end(aid)
            if r is None:
                _note_failed(aid)
                hit_timeout = bool(getattr(err, "timed_out", False))
                timed_out |= hit_timeout
                forecast_wiring.count_gateway(model_id, "timeouts" if hit_timeout else "failovers")
                errors.append(f"{_label(agent)}: {'timeout' if hit_timeout else err}")
                if _dbg:
                    log.debug("gateway candidate skipped host=%s reason=%s", _label(agent),
                              "timeout" if hit_timeout else "unreachable")
                continue
            if r.status_code in _FAILOVER_STATUSES or (timed_out and r.status_code >= 400):
                # An earlier timeout keeps failover alive past a sibling's 4xx.
                if r.status_code in _FAILOVER_STATUSES:
                    _note_failed(aid)
                forecast_wiring.count_gateway(model_id, "failovers")
                errors.append(f"{_label(agent)}: {r.status_code}")
                if _dbg:
                    log.debug("gateway candidate skipped host=%s reason=status %d", _label(agent), r.status_code)
                continue
            if not (200 <= r.status_code < 300):
                gateway_usage.record_error()
                forecast_wiring.count_gateway(model_id, "errors")
                if _dbg:
                    log.debug("gateway completion failed label=%s reason=upstream %d errors=%s",
                              label, r.status_code, "; ".join(errors) or "-")
                raise GatewayError(f"upstream {r.status_code}", r.status_code, "upstream")
            _note_ok(aid)
            _affinity_note(provider, model_id, akey, aid)
            if _dbg:
                log.debug("gateway serving host=%s status=%d", _label(agent), r.status_code)
            u = gateway_usage.completion_usage_from_json_bytes(r.content)
            if u:
                gateway_usage.client_record(client, *u)
                if provider in _USAGE_COUNTED_PROVIDERS:
                    gateway_usage.record(aid, *u, model=model_id)
            out = r.json()
            if _dbg:
                log.debug("gateway completion end label=%s host=%s total_ms=%d prompt_tokens=%s completion_tokens=%s "
                          "finish=%s", label, _label(agent), int((time.perf_counter() - t0) * 1000),
                          (u or ("-", "-"))[0], (u or ("-", "-"))[1], _finish_of(out))
            return out
        gateway_usage.record_error()
        forecast_wiring.count_gateway(model_id, "errors")
        if _dbg:
            log.debug("gateway completion failed label=%s reason=%s errors=%s",
                      label, "timeout" if timed_out else "no_backend", "; ".join(errors) or "-")
        if timed_out:
            raise GatewayError("upstream timeout", 504, "timeout")
        raise _no_backend(provider, errors, model_id)
    finally:
        gateway_usage.client_end(client)


def _stream_lines(upstream, waiting_first, first_wait_s=None):
    """iter_lines read on a drain thread, failures mapped to GatewayError: timeout before the first
    token (read error or no line within first_wait_s); dropped, or stalled past stall_timeout_s, after it."""
    drain = _Drain(lambda: upstream.iter_lines(decode_unicode=True), upstream, "in-process stream")
    first_wait, stall = (first_wait_s or _read_timeout_s()), _stall_timeout_s()
    try:
        while True:
            item = drain.get(first_wait if waiting_first() else stall)
            if item is _END:
                return
            if item is None:
                if waiting_first():
                    raise GatewayError("upstream timeout", 504, "timeout")
                gateway_usage.record_error()
                raise GatewayError("upstream stalled", 502, "upstream")
            if isinstance(item, requests.exceptions.RequestException):
                if waiting_first():
                    raise GatewayError("upstream timeout", 504, "timeout") from item
                gateway_usage.record_error()
                raise GatewayError("upstream dropped", 502, "upstream") from item
            if isinstance(item, BaseException):
                raise item
            yield item
    finally:
        drain.close()


def _oai_usage(chunk: dict) -> "tuple[int, int] | None":
    u = chunk.get("usage")
    return (u.get("prompt_tokens") or 0, u.get("completion_tokens") or 0) if isinstance(u, dict) else None


def _native_usage(event: dict) -> "tuple[int, int] | None":
    if event.get("type") != "chat.end":
        return None
    stats = (event.get("result") or {}).get("stats") or {}
    return int(stats.get("input_tokens") or 0), int(stats.get("total_output_tokens") or 0)


def _native_last(event: dict) -> bool:
    return event.get("type") == "chat.end"


def complete_stream(body: dict, *, label: str, provider=None, read_timeout: "float | None" = None):
    """In-process streaming completion; yields parsed `data:` chunks until [DONE]. read_timeout bounds
    each wait until the first token, stall_timeout_s each gap after it; a miss raises GatewayError."""
    model_id, provider = _resolve(body, provider)
    akey = _AffinityKey(body, label)
    stream_body = {**body, "stream": True}
    if bool(getattr(_gw_cfg(), "usage_probe", True)):
        stream_body, _ = _with_usage_probe(stream_body)
    yield from _stream_chunks(model_id, provider, _AGENT_PATHS[provider]["chat/completions"], stream_body,
                              label=label, read_timeout=read_timeout, usage_of=_oai_usage, last=lambda c: False,
                              affinity=akey)


def native_chat_stream(body: dict, *, label: str, read_timeout: "float | None" = None):
    """LM Studio native chat over the agent (#910); yields the typed SSE events up to chat.end."""
    model_id, provider = _resolve(body, "lms")
    yield from _stream_chunks(model_id, provider, NATIVE_CHAT_PATH, {**body, "stream": True},
                              label=label, read_timeout=read_timeout, usage_of=_native_usage, last=_native_last)


def _stream_chunks(model_id, provider: str, path: str, stream_body: dict, *, label: str, read_timeout,
                   usage_of: Callable[[dict], "tuple[int, int] | None"], last: Callable[[dict], bool],
                   affinity=None):
    """Failover loop shared by the streaming completions: dials each candidate agent in turn and yields
    every parsed `data:` object until [DONE] or `last` says the stream is over."""
    counted = provider in _USAGE_COUNTED_PROVIDERS
    client = gateway_usage.client_begin(label, "", model=model_id)
    t0 = time.perf_counter()
    errors: list = []
    timed_out = False
    p_tok = g_tok = "-"
    finish = "-"
    _dbg = log.isEnabledFor(logging.DEBUG)
    try:
        cands = _candidates(model_id, None, provider, affinity=affinity)
        if cands:
            forecast_wiring.count_gateway(model_id, "requests")
        if _dbg:
            log.debug("gateway completion label=%s model=%s provider=%s stream=%s candidates=%d",
                      label, model_id or "-", provider, True, len(cands))
        for agent in cands:
            upstream = _dial_stream(agent, path, stream_body, read_timeout)
            if upstream is None or upstream is _TIMED_OUT:
                _note_failed(agent.get("agent_id"))
                timed_out |= upstream is _TIMED_OUT
                forecast_wiring.count_gateway(model_id, "timeouts" if upstream is _TIMED_OUT else "failovers")
                reason = "timeout" if upstream is _TIMED_OUT else "unreachable"
                errors.append(f"{_label(agent)}: {reason}")
                if _dbg:
                    log.debug("gateway candidate skipped host=%s reason=%s", _label(agent), reason)
                continue
            if upstream.status_code in _FAILOVER_STATUSES:
                upstream.close()
                _note_failed(agent.get("agent_id"))
                forecast_wiring.count_gateway(model_id, "failovers")
                errors.append(f"{_label(agent)}: {upstream.status_code}")
                if _dbg:
                    log.debug("gateway candidate skipped host=%s reason=status %d",
                              _label(agent), upstream.status_code)
                continue
            ctype = (upstream.headers.get("content-type") or "").lower()
            if "text/event-stream" not in ctype or upstream.status_code >= 400:
                status = upstream.status_code
                upstream.close()
                if timed_out:
                    # An earlier timeout keeps failover alive past a sibling's 4xx.
                    forecast_wiring.count_gateway(model_id, "failovers")
                    errors.append(f"{_label(agent)}: {status}")
                    if _dbg:
                        log.debug("gateway candidate skipped host=%s reason=status %d", _label(agent), status)
                    continue
                gateway_usage.record_error()
                forecast_wiring.count_gateway(model_id, "errors")
                if _dbg:
                    log.debug("gateway completion failed label=%s reason=upstream %d errors=%s",
                              label, status, "; ".join(errors) or "-")
                raise GatewayError(f"upstream {status}", status, "upstream")
            aid = agent.get("agent_id")
            gateway_usage.begin(aid)
            if _dbg:
                log.debug("gateway serving host=%s status=%d", _label(agent), upstream.status_code)
            first = True  # nothing yielded yet
            started = False  # first token seen
            try:
                for line in _stream_lines(upstream, lambda: not started, read_timeout):
                    if not line or not line.startswith("data: "):
                        continue
                    data = line[6:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    first = False
                    if not started and _starts_answer(chunk):
                        started = True
                        _note_ok(aid)
                        _affinity_note(provider, model_id, affinity, aid)
                        ms = (time.perf_counter() - t0) * 1000.0
                        gateway_usage.record_latency(ms)
                        if _dbg:
                            log.debug("gateway first_token_ms=%d host=%s", int(ms), _label(agent))
                    u = usage_of(chunk)
                    if u is not None:
                        p_tok, g_tok = u
                        gateway_usage.client_record(client, p_tok, g_tok)
                        if counted:
                            gateway_usage.record(aid, p_tok, g_tok, model=model_id)
                    if _dbg and (f := _finish_of(chunk)) != "-":
                        finish = f
                    yield chunk
                    if last(chunk):
                        break
                if _dbg:
                    log.debug("gateway completion end label=%s host=%s total_ms=%d prompt_tokens=%s "
                              "completion_tokens=%s finish=%s", label, _label(agent),
                              int((time.perf_counter() - t0) * 1000), p_tok, g_tok, finish)
                return
            except GatewayError as e:
                # A first-token timeout on this host tries the next one; a drop mid-answer does not.
                if e.err_type != "timeout":
                    raise
                if not first:
                    # Timed out after a role-only chunk went to the caller: no failover.
                    _note_failed(aid)
                    gateway_usage.record_error()
                    raise
                timed_out = True
                _note_failed(aid)
                forecast_wiring.count_gateway(model_id, "timeouts")
                errors.append(f"{_label(agent)}: timeout")
                if _dbg:
                    log.debug("gateway candidate skipped host=%s reason=timeout", _label(agent))
            finally:
                gateway_usage.end(aid)
                upstream.close()
        gateway_usage.record_error()
        forecast_wiring.count_gateway(model_id, "errors")
        if _dbg:
            log.debug("gateway completion failed label=%s reason=%s errors=%s",
                      label, "timeout" if timed_out else "no_backend", "; ".join(errors) or "-")
        if timed_out:
            raise GatewayError("upstream timeout", 504, "timeout")
        raise _no_backend(provider, errors, model_id)
    finally:
        gateway_usage.client_end(client)


def _handle_completion(sub: str, provider=None) -> Response:
    if not _gw_enabled():
        return _oai_error("gateway disabled", 503, "disabled")
    body = flask_request.get_json(silent=True)
    if not isinstance(body, dict):
        return _oai_error("invalid JSON body", 400, "invalid_request_error")
    if not _model_ok(body):
        return _oai_error(_BAD_MODEL, 400, "invalid_request_error")
    model_id = body.get("model") or None
    if provider is None:
        provider = _provider_for_model(model_id)
    agent_id = flask_request.args.get("agent") or None
    wants_stream = bool(body.get("stream"))
    path = _AGENT_PATHS[provider][sub]
    errors = []
    stream_body, injected = body, False
    if wants_stream and bool(getattr(_gw_cfg(), "usage_probe", True)):
        stream_body, injected = _with_usage_probe(body)
    label = _client_identity()[0]
    akey = _AffinityKey(body, label) if sub == "chat/completions" else None
    # key labels are logged as a kind only
    caller = "session" if label == GATEWAY_SESSION_LABEL else "api-key"
    client = gateway_usage.client_begin(*_client_identity(), model=model_id)
    t0 = time.perf_counter()
    # A relayed stream closes the client entry and the pool slot itself.
    stream_owns_client = False
    slot_held = False
    timeouts = 0
    _dbg = log.isEnabledFor(logging.DEBUG)
    try:
        cands = _candidates(model_id, agent_id, provider, affinity=akey)
        if cands:
            forecast_wiring.count_gateway(model_id, "requests")
        if _dbg:
            log.debug("gateway completion caller=%s model=%s provider=%s stream=%s candidates=%d",
                      caller, model_id or "-", provider, wants_stream, len(cands))
        if cands:
            slot_held = stream_pool.POOL.try_acquire()
            if not slot_held:
                log.warning("gateway: stream pool at capacity, rejecting %s: %s", sub, stream_pool.POOL.stats())
                gateway_usage.record_error()
                resp = _oai_error("manager at stream capacity; retry shortly", 503)
                resp.headers["Retry-After"] = str(_POOL_RETRY_AFTER_S)
                return resp
        for i, agent in enumerate(cands):
            if wants_stream:
                resp = _stream_from(agent, path, stream_body, errors, provider,
                                    injected=injected, client=client, t0=t0, label=caller,
                                    model_id=model_id, affinity=akey, last=i == len(cands) - 1)
                if resp is _TIMED_OUT:
                    timeouts += 1
                    forecast_wiring.count_gateway(model_id, "timeouts")
                    continue
                if resp is not None:
                    stream_owns_client = getattr(resp, "gw_client_owned", False)
                    return resp
                forecast_wiring.count_gateway(model_id, "failovers")
                continue
            aid = agent.get("agent_id")
            gateway_usage.begin(aid)
            try:
                r, err = _forward_json(agent, path, body)
            finally:
                gateway_usage.end(aid)
            if r is None:
                _note_failed(aid)
                forecast_wiring.count_gateway(model_id, "failovers")
                errors.append(f"{_label(agent)}: {err}")
                if _dbg:
                    log.debug("gateway candidate skipped host=%s reason=unreachable", _label(agent))
                continue
            if r.status_code in _FAILOVER_STATUSES:
                _note_failed(aid)
                forecast_wiring.count_gateway(model_id, "failovers")
                errors.append(f"{_label(agent)}: {r.status_code}")
                if _dbg:
                    log.debug("gateway candidate skipped host=%s reason=status %d", _label(agent), r.status_code)
                continue
            gateway_usage.record_latency((time.perf_counter() - t0) * 1000.0)
            if _dbg:
                log.debug("gateway serving host=%s status=%d", _label(agent), r.status_code)
            u = None
            if 200 <= r.status_code < 300:
                _note_ok(aid)
                _affinity_note(provider, model_id, akey, aid)
                u = gateway_usage.completion_usage_from_json_bytes(r.content)
                if u:
                    gateway_usage.client_record(client, *u)
                    if provider in _USAGE_COUNTED_PROVIDERS:
                        gateway_usage.record(aid, *u, model=model_id)
            else:
                gateway_usage.record_error()
                forecast_wiring.count_gateway(model_id, "errors")
            if _dbg:
                log.debug("gateway completion end caller=%s host=%s total_ms=%d prompt_tokens=%s "
                          "completion_tokens=%s finish=%s", caller, _label(agent),
                          int((time.perf_counter() - t0) * 1000),
                          (u or ("-", "-"))[0], (u or ("-", "-"))[1], "-")
            return Response(r.content, status=r.status_code,
                            mimetype=proxies.agent_reply_ctype(r.headers.get("content-type")),
                            headers=_proxied_to_header(agent))
        log.warning("gateway %s: no usable %s agent (%s)",
                    sub, provider, "; ".join(errors) or "no candidates")
        if _dbg:
            log.debug("gateway completion failed caller=%s reason=no_backend errors=%s",
                      caller, "; ".join(errors) or "-")
        gateway_usage.record_error()
        forecast_wiring.count_gateway(model_id, "errors")
        if not errors and _hold_emptied(provider, model_id):
            return _oai_error(f"every {provider} backend is on hold", 503)
        if not errors:
            # Zero candidates = nothing registered/configured for the provider —
            # a config state, not transient: non-retryable status + distinct type.
            return _oai_error(
                f"no {provider} backend registered — register an agent or set a "
                f"default/pool", 404, "no_backend")
        if timeouts and timeouts == len(errors):
            return _oai_error("upstream timeout", 504, "timeout")
        return _oai_error(f"no {provider} backend available", 503)
    finally:
        if not stream_owns_client:
            gateway_usage.client_end(client)
            if slot_held:
                stream_pool.POOL.release()


def _stream_from(agent: dict, path: str, body: dict, errors: list,
                 provider: str = "llama", injected: bool = False,
                 client=None, t0=None, label: str = "-", model_id=None, affinity=None, last=False):
    """One streaming attempt; None means try the next candidate, _TIMED_OUT the same after no first
    token within first_token_timeout_s (read_timeout_s for the last candidate). The caller holds the
    pool slot; a returned stream (gw_client_owned) releases it on close."""
    _dbg = log.isEnabledFor(logging.DEBUG)
    upstream = _dial_stream(agent, path, body)
    if upstream is None:
        _note_failed(agent.get("agent_id"))
        errors.append(f"{_label(agent)}: unreachable")
        if _dbg:
            log.debug("gateway candidate skipped host=%s reason=unreachable", _label(agent))
        return None
    if upstream.status_code in _FAILOVER_STATUSES:
        upstream.close()
        _note_failed(agent.get("agent_id"))
        errors.append(f"{_label(agent)}: {upstream.status_code}")
        if _dbg:
            log.debug("gateway candidate skipped host=%s reason=status %d", _label(agent), upstream.status_code)
        return None

    def _first_byte():
        if t0 is not None:
            gateway_usage.record_latency((time.perf_counter() - t0) * 1000.0)
            if _dbg:
                log.debug("gateway first_token_ms=%d host=%s", int((time.perf_counter() - t0) * 1000), _label(agent))

    ctype = (upstream.headers.get("content-type") or "").lower()
    if "text/event-stream" not in ctype:
        _first_byte()
        # Upstream answered non-stream (e.g. 400 validation error): relay as-is.
        content, status = upstream.content, upstream.status_code
        upstream.close()
        if status == 400 and injected:
            log.warning("gateway: %s answered 400 after stream_options."
                        "include_usage injection — backend may reject "
                        "stream_options (disable gateway.usage_probe)",
                        _label(agent))
        if status >= 400:
            gateway_usage.record_error()
        elif 200 <= status < 300:
            _note_ok(agent.get("agent_id"))
            _affinity_note(provider, model_id, affinity, agent.get("agent_id"))
        return Response(content, status=status,
                        mimetype=proxies.agent_reply_ctype(ctype))
    handed_off = False
    drain = None
    tally = {"p": "-", "g": "-"}
    gw_aid = agent.get("agent_id")
    # The host is in flight from the first-token wait until the response closes.
    gateway_usage.begin(gw_aid)
    try:
        drain = _Drain(lambda: upstream.iter_content(chunk_size=None), upstream, path)
        head, got = _await_first_data(drain, _read_timeout_s() if last else _first_token_timeout_s())
        if got != "data":
            # A clean end before any data counts as dropped.
            got = "timeout" if got == "timeout" else "dropped"
            _note_failed(gw_aid)
            errors.append(f"{_label(agent)}: {got}")
            if _dbg:
                log.debug("gateway candidate skipped host=%s reason=%s", _label(agent), got)
            return _TIMED_OUT if got == "timeout" else None
        # The first data is in hand: this is the client's first byte.
        _first_byte()
        if _dbg:
            log.debug("gateway serving host=%s status=%d", _label(agent), upstream.status_code)
        pumped = _relay(drain, head, _label(agent))
        aid = agent.get("agent_id")
        counted = provider in _USAGE_COUNTED_PROVIDERS

        def _on_usage(p, g, a=aid, k=client, c=counted, m=model_id):
            tally["p"], tally["g"] = p, g
            if c:
                gateway_usage.record(a, p, g, model=m)
            gateway_usage.client_record(k, p, g)

        pumped = gateway_usage.tap_sse(
            pumped, _on_usage,
            on_chunk=(lambda a=aid: gateway_usage.stream_tokens(a)) if counted else None)
        resp = Response(
            pumped,
            status=upstream.status_code, mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                     **_proxied_to_header(agent)})
        resp.call_on_close(stream_pool.POOL.release)
        resp.call_on_close(drain.close)
        # Same lifecycle as the stream slot: a streamed request is in flight
        # until the response closes, not until this function returns.
        resp.call_on_close(lambda a=gw_aid: gateway_usage.end(a))
        # The client slot follows the same lifecycle; the caller stops
        # closing it once gw_client_owned is set.
        resp.call_on_close(lambda k=client: gateway_usage.client_end(k))
        if _dbg:
            resp.call_on_close(lambda: log.debug(
                "gateway completion end label=%s host=%s total_ms=%d prompt_tokens=%s completion_tokens=%s "
                "finish=%s", label, _label(agent),
                int((time.perf_counter() - (t0 or time.perf_counter())) * 1000), tally["p"], tally["g"], "-"))
        _note_ok(gw_aid)
        _affinity_note(provider, model_id, affinity, gw_aid)
        resp.gw_client_owned = True
        handed_off = True
        return resp
    finally:
        # Failover or a construction error: close and end here.
        if not handed_off:
            (drain.close if drain is not None else upstream.close)()
            gateway_usage.end(gw_aid)


def _entry_resident(m) -> bool:
    """False for llama-router catalog entries whose status marks the model
    not resident on that host; entries without a status dict count."""
    st = (m or {}).get("status")
    if isinstance(st, dict):
        return st.get("value") in ("loaded", "loading", "sleeping")
    return True


def lms_load_status(agent_id: str, model_id: str) -> dict:
    """Load state of one LM Studio catalogue entry, from the host's polled ps rows (#951)."""
    import autopilot
    sample = (provider_state.STORE.get("lms", agent_id) or {}).get("sample") or {}
    return {"value": "loaded" if model_id in autopilot._lms_loaded(sample) else "unloaded"}


def _fetch_provider_models(provider: str, serving: "dict | None" = None,
                           catalog: "dict | None" = None) -> list:
    """Provider-tagged model entries merged from every candidate agent.
    serving accumulates model_id -> [agent_ids] of resident entries; catalog every listed entry."""
    merged, seen = [], {}
    for agent in _candidates(None, None, provider, advance_rr=False, include_held=True):
        r, _tried, _err = agent_registry.agent_request(
            "GET", agent, _MODELS_PATHS[provider],
            headers={"Authorization": f"Bearer {agent.get('token') or ''}"},
            timeout=(4, 15))
        if r is None or r.status_code != 200:
            continue
        try:
            data = (r.json() or {}).get("data") or []
        except ValueError:
            continue
        for m in data:
            mid = (m or {}).get("id")
            if not mid:
                continue
            if provider == "lms" and not isinstance(m.get("status"), dict):
                m = {**m, "status": lms_load_status(agent.get("agent_id"), mid)}
            if catalog is not None:
                catalog.setdefault(f"{provider}:{mid}", []).append(agent.get("agent_id"))
            resident = _entry_resident(m)
            if serving is not None and resident:
                serving.setdefault(f"{provider}:{mid}", []).append(
                    agent.get("agent_id"))
            if mid not in seen:
                seen[mid] = {**m, "provider": provider}
                merged.append(seen[mid])
            elif resident and not _entry_resident(seen[mid]):
                # A later host serving the model outranks the first host's unloaded copy.
                seen[mid]["status"] = m.get("status")
    return merged


# model id -> owning provider (+ serving agent ids), rebuilt from a
# full-pool fan-out (TTL below).
_MODEL_INDEX_TTL_S = 30.0
# Longest a completion waits for an in-flight index refresh before it
# serves the llama fallback (#751, #752).
_MODEL_INDEX_WAIT_S = 5.0
_model_index_lock = threading.Lock()
_model_index_cond = threading.Condition(_model_index_lock)
_model_index: dict = {"ts": 0.0, "map": {}, "serving": {}, "catalog": {}, "entries": None,
                      "refreshing": False}
_refresh_lock = threading.Lock()


def _store_model_index(mapping: dict, serving: "dict | None" = None,
                       entries: "list | None" = None, catalog: "dict | None" = None) -> None:
    with _model_index_lock:
        _model_index["ts"] = time.time()
        _model_index["map"] = mapping
        if serving is not None:
            _model_index["serving"] = serving
        if catalog is not None:
            _model_index["catalog"] = catalog
        if entries is not None:
            _model_index["entries"] = entries


def _cached_model_entries() -> "list | None":
    """The merged entries list when the index is fresh, else None (#648)."""
    with _model_index_lock:
        fresh = (time.time() - _model_index["ts"]) < _MODEL_INDEX_TTL_S
        entries = _model_index.get("entries")
    return list(entries) if (fresh and entries is not None) else None


def _index_snapshot() -> "tuple[dict, dict] | None":
    """(catalog, serving) maps from the last full fan-out, or None before the first one (#1009)."""
    with _model_index_lock:
        if _model_index.get("entries") is None:
            return None
        return (dict(_model_index.get("catalog") or {}), dict(_model_index.get("serving") or {}))


def _serving_agent_ids(provider, model_id) -> set:
    with _model_index_lock:
        return set((_model_index["serving"] or {})
                   .get(f"{provider}:{model_id}") or ())


def _catalog_agent_ids(provider, model_id) -> set:
    """Agents whose /models listing carries the model, resident or not."""
    with _model_index_lock:
        return set((_model_index.get("catalog") or {})
                   .get(f"{provider}:{model_id}") or ())


def _refresh_model_index() -> dict:
    """Single-flight full fan-out; concurrent callers reuse the winner's map."""
    with _refresh_lock:
        with _model_index_lock:
            if (time.time() - _model_index["ts"]) < _MODEL_INDEX_TTL_S:
                return dict(_model_index["map"])
        mapping: dict = {}
        serving: dict = {}
        catalog: dict = {}
        entries: list = []
        for p in _GATEWAY_PROVIDERS:
            for m in _fetch_provider_models(p, serving=serving, catalog=catalog):
                owner = mapping.setdefault(m["id"], p)
                if owner != p:
                    log.debug("gateway: model id %s on %s shadowed by %s",
                              m["id"], p, owner)
                else:
                    entries.append(m)
        _store_model_index(mapping, serving, entries, catalog)
        return mapping


def _refresh_model_index_async() -> None:
    """Kick a background index refresh; no-op when one is already running."""
    with _model_index_lock:
        if _model_index["refreshing"]:
            return
        _model_index["refreshing"] = True

    def _run():
        try:
            _refresh_model_index()
        except Exception as e:
            log.warning("gateway: model index refresh failed: %s", e)
        finally:
            with _model_index_cond:
                _model_index["refreshing"] = False
                _model_index_cond.notify_all()

    threading.Thread(target=_run, name="gw-model-index", daemon=True).start()


def _await_model_index(timeout: float) -> "tuple[dict, bool]":
    """Wait up to timeout seconds for an in-flight refresh to finish; returns
    (model → provider map, refresh still running)."""
    deadline = time.monotonic() + timeout
    with _model_index_cond:
        while _model_index["refreshing"]:
            left = deadline - time.monotonic()
            if left <= 0 or not _model_index_cond.wait(left):
                break
        return dict(_model_index["map"]), bool(_model_index["refreshing"])


def _provider_for_model(model_id) -> str:
    """Pin > cached model index > llama fallback (#493). A stale hit is served
    as-is; a miss waits a bounded time for the refresh before falling back."""
    if not model_id:
        return "llama"
    for p in _GATEWAY_PROVIDERS:
        spec = providers.get(p)
        try:
            if spec and spec.pin_dict_key and agent_registry.pinned_agent(p, model_id):
                return p
        except Exception:
            log.debug("gateway: pin lookup failed for %s/%s", p, model_id)
    with _model_index_lock:
        fresh = (time.time() - _model_index["ts"]) < _MODEL_INDEX_TTL_S
        hit = _model_index["map"].get(model_id)
    if hit:
        if not fresh:
            _refresh_model_index_async()
        return hit
    if not fresh:
        # Miss on a never-built or stale index: kick the refresh and wait a
        # bounded time for it to land before serving the llama fallback.
        _refresh_model_index_async()
        mapping, pending = _await_model_index(_MODEL_INDEX_WAIT_S)
        hit = mapping.get(model_id)
        if hit:
            return hit
        if pending:
            log.warning("gateway: model index refresh still running after "
                        "%.0fs; routing %s to llama", _MODEL_INDEX_WAIT_S,
                        model_id)
    return "llama"


def prewarm_model_index() -> None:
    """Kick the async index build at service startup so the first completion
    doesn't pay the full fan-out (#627)."""
    _refresh_model_index_async()


def _gateway_models(provider=None) -> Response:
    """One provider's models, or (provider=None) all pools merged. The merged
    path serves the cached index, refreshing it single-flight when stale."""
    if not _gw_enabled():
        return _oai_error("gateway disabled", 503, "disabled")
    if provider is None:
        cached = _cached_model_entries()
        if cached is None:
            _refresh_model_index()
            cached = _cached_model_entries()
        return jsonify({"object": "list", "data": cached or []})
    return jsonify({"object": "list", "data": _fetch_provider_models(provider)})


# ── Admin flow snapshot (#797) ───────────────────────────────────────

GATEWAY_ENDPOINT = "/api/gateway/v1"
_FLOW_CLIENT_LIMIT = 3


def _pool_agent_ids(provider: str) -> list:
    """Pool member ids for a provider, falling back to its default agent."""
    ids: list = []
    try:
        data = agent_registry.load_agents()
        ids = [a for a in ((data.get("global") or {}).get(f"{provider}_pool")
                           or []) if a]
    except Exception as e:
        _warn_pool_read_failed(e)
    did = agent_registry.default_agent_id_for(provider)
    if did and did not in ids:
        ids.append(did)
    return ids


def _current_model(provider: str, sample: dict) -> "str | None":
    """First resident model id on a host, per the autopilot placement rules."""
    try:
        import autopilot
        fn = autopilot._LOADED_BY_PROVIDER.get(provider)
    except Exception:
        fn = None
    if fn is None:
        return None
    try:
        loaded = fn(sample or {})
    except Exception:
        return None
    return loaded[0] if loaded else None


def _host_rates(provider: str, agent_id: str, sample: dict,
                now: "float | None" = None) -> "tuple[float, float]":
    """(gen_tps, prompt_tps): provider telemetry, or the gateway's live
    streamed-token rate for providers that publish none."""
    block = (sample or {}).get(provider)
    if isinstance(block, dict):
        gen = block.get("tokens_per_second")
        pro = block.get("prompt_tokens_per_second")
        if isinstance(gen, (int, float)) or isinstance(pro, (int, float)):
            return (float(gen or 0.0), float(pro or 0.0))
    return (gateway_usage.live_gen_tps(agent_id, now=now), 0.0)


def _host_busy(provider: str, sample: dict) -> int:
    """Requests the host itself reports in progress, per provider telemetry."""
    s = sample or {}
    if provider == "llama":
        b = s.get("llama") or {}
        for k in ("requests_processing", "slots_processing", "active_slots"):
            if isinstance(b.get(k), (int, float)):
                return max(0, int(b[k]))
        return 0
    if provider == "vllm":
        rr = (s.get("vllm") or {}).get("requests_running")
        return max(0, int(rr)) if isinstance(rr, (int, float)) else 0
    if provider == "lms":
        return sum(1 for r in (s.get("ps") or [])
                   if any(m in str(r.get("status") or "").upper() for m in energy.LMS_BUSY_MARKERS))
    return 0


def _flow_hosts(now: "float | None" = None) -> "tuple[list, float, float, list]":
    """(host rows, gen_tps total, prompt_tps total, samples for power)."""
    rows, gen_total, pro_total, power_samples = [], 0.0, 0.0, []
    seen_power: set = set()
    for provider in _GATEWAY_PROVIDERS:
        primary = agent_registry.default_agent_id_for(provider)
        for aid in _pool_agent_ids(provider):
            agent = agent_registry.resolve_agent_by_id(aid) or {}
            wrap = provider_state.STORE.get(provider, aid) or {}
            sample = wrap.get("sample") if isinstance(wrap.get("sample"), dict) else {}
            gen, pro = _host_rates(provider, aid, sample, now=now)
            gen_total += gen
            pro_total += pro
            n_inflight = max(gateway_usage.inflight(aid), _host_busy(provider, sample))
            last_served = gateway_usage.host_last_served_s(aid, now=now)
            rows.append({
                "agent_id": aid,
                "hostname": agent.get("hostname") or aid[:8],
                "provider": provider,
                "model": _current_model(provider, sample),
                "gen_tps": round(gen, 2),
                "inflight": n_inflight,
                "last_served_s": last_served,
                "primary": aid == primary,
                "state": gateway_usage.tier(n_inflight, last_served, gen),
            })
            if sample and aid not in seen_power:
                seen_power.add(aid)
                power_samples.append(sample)
    return rows, gen_total, pro_total, power_samples


def _today_bounds(now: float) -> "tuple[int, int]":
    """UTC day containing `now`, snapped to the energy table's hour grid."""
    start = int(now // 86400) * 86400
    return start, int(now // 3600 + 1) * 3600


class _EnergyCtx:
    """Minimal ctx shim so energy._cfg_energy reads the live settings."""
    settings = settings


def _flow_energy(power_samples: list, now: float) -> dict:
    """serving_w from the live samples; today's kWh/cost/$ per Mtok from the
    energy rollup table."""
    serving_w = 0.0
    for sample in power_samples:
        watts, _src = energy.extract_power(sample)
        if watts is not None:
            serving_w += watts
    cfg = energy._cfg_energy(_EnergyCtx())
    out = {"serving_w": round(serving_w, 1), "kwh_today": None,
           "cost_today": None, "usd_per_mtok": None,
           "cloud_usd_per_mtok": cfg["cloud_price_out_per_mtok"]}
    factory = energy._conn_factory
    if factory is None:
        return out
    try:
        start, end = _today_bounds(now)
        rows = energy.query_rows(factory(), start, end)
        summary = energy.summarize(rows, max(0.0, now - start),
                                   cfg["price_kwh"],
                                   cfg["cloud_price_in_per_mtok"],
                                   cfg["cloud_price_out_per_mtok"])
    except Exception as e:
        log.debug("gateway flow: energy summary unavailable: %s", e)
        return out
    totals = summary.get("totals") or {}
    out["kwh_today"] = totals.get("kwh")
    out["cost_today"] = totals.get("cost_usd")
    out["usd_per_mtok"] = totals.get("usd_per_mtok")
    return out


def flow_payload(now: "float | None" = None) -> dict:
    """Live picture behind the Routing tab's Inference Gateway card."""
    t = time.time() if now is None else float(now)
    clients = gateway_usage.clients_snapshot(t)
    seen = {c["label"] for c in clients}
    for label, _secret in auth.gateway_key_entries():
        if label not in seen and len(clients) < _FLOW_CLIENT_LIMIT:
            clients.append({"label": label, "ip": None, "model": None, "req_per_min": 0,
                            "inflight": 0, "prompt_tokens": 0, "gen_tokens": 0,
                            "last_seen_s": None, "state": "idle"})
    clients = clients[:_FLOW_CLIENT_LIMIT]
    hosts, gen_tps, prompt_tps, power_samples = _flow_hosts(t)
    totals = gateway_usage.client_totals(t)
    totals["prompt_tps"] = round(prompt_tps, 2)
    totals["gen_tps"] = round(gen_tps, 2)
    totals["inflight"] = sum(h["inflight"] for h in hosts)
    return {
        "ok": True,
        "enabled": _gw_enabled(),
        "endpoint": GATEWAY_ENDPOINT,
        "keys": len(auth.gateway_key_entries()),
        "usage_probe": bool(getattr(_gw_cfg(), "usage_probe", True)),
        "clients": clients,
        "hosts": hosts,
        "totals": totals,
        "energy": _flow_energy(power_samples, t),
    }


def register_routes(app, ctx) -> None:
    _ = ctx  # signature parity with the sibling Tier-3 modules

    @app.route("/api/gateway/v1/chat/completions", methods=["POST"])
    def gateway_chat_completions():
        return _handle_completion("chat/completions")

    @app.route("/api/gateway/v1/completions", methods=["POST"])
    def gateway_completions():
        return _handle_completion("completions")

    @app.route("/api/gateway/v1/models", methods=["GET"])
    def gateway_models():
        return _gateway_models()

    def _completion_handler(sub, p):
        def handler():
            return _handle_completion(sub, provider=p)
        return handler

    for p in _GATEWAY_PROVIDERS:
        for sub in _GATEWAY_SUBS:
            app.add_url_rule(f"/api/gateway/{p}/v1/{sub}",
                             f"gateway_{p}_{sub.replace('/', '_')}",
                             _completion_handler(sub, p), methods=["POST"])
        app.add_url_rule(f"/api/gateway/{p}/v1/models", f"gateway_{p}_models",
                         lambda p=p: _gateway_models(provider=p), methods=["GET"])


lms_native.wire(lambda model_id: _candidates(model_id, None, "lms", advance_rr=False))
