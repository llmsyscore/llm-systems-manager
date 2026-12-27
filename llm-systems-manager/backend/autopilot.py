"""Model autopilot (#472): state, observer, executors, reconciler, routes."""
from __future__ import annotations

import logging
import re
import shlex
import sqlite3
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path

import agent_registry  # type: ignore[import-not-found]  # sibling
import autopilot_planner as pl  # type: ignore[import-not-found]  # sibling
import forecast_wiring  # type: ignore[import-not-found]  # sibling; #1031 counters
import manager_db  # type: ignore[import-not-found]  # sibling
import providers        # type: ignore[import-not-found]  # sibling
import tower_tools      # type: ignore[import-not-found]  # sibling

log = logging.getLogger("llm-systems-manager.autopilot")

_PROVIDERS = ("llama", "vllm", "lms")
_RANK_BY = ("speed", "energy", "capacity")
_AUTOSCALE_DEFAULTS = {"target_saturation": 0.75, "up_window_s": 120,
                       "down_window_s": 900}
_AUTOSCALE_WINDOW_MIN_S, _AUTOSCALE_WINDOW_MAX_S = 30, 1200
_TICK_PERIOD_S = 30


def _default_state() -> dict:
    return {"enabled": False, "protect_unmanaged": False, "entries": [],
            "hosts": {}, "speed_max_age_days": pl.SPEED_MAX_AGE_DAYS}


def _coerce_int(val, field: str) -> int:
    """int(val) but non-numeric input (list/dict/str-garbage) raises
    ValueError naming the field, not a TypeError the PUT route can't catch."""
    try:
        return int(val)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"bad {field} {val!r}")


def _autoscale_value(field: str, val) -> "int | float":
    """One autoscale setting: target_saturation in (0, 1], a window in 30..1200 s."""
    if isinstance(val, bool):
        raise ValueError(f"bad {field} {val!r}")
    if field == "target_saturation":
        try:
            num = float(val)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"bad {field} {val!r}")
        if not 0 < num <= 1:
            raise ValueError(f"{field} must be above 0 and at most 1, got {val!r}")
        return num
    secs = _coerce_int(val, field)
    if isinstance(val, float) and val != secs:
        raise ValueError(f"{field} must be a whole number, got {val!r}")
    if not _AUTOSCALE_WINDOW_MIN_S <= secs <= _AUTOSCALE_WINDOW_MAX_S:
        raise ValueError(f"{field} must be {_AUTOSCALE_WINDOW_MIN_S}..{_AUTOSCALE_WINDOW_MAX_S}, got {val!r}")
    return secs


_repairs_logged: set = set()


def _log_repair(entry: str, field: str, val, used) -> None:
    """One warning per entry, field and unusable saved value."""
    seen = (entry, field, repr(val))
    if seen not in _repairs_logged:
        _repairs_logged.add(seen)
        log.warning("autopilot: %s: saved %s %r is not usable; using %s", entry, field, val, used)


def _repaired_autoscale(raw, entry: str) -> dict:
    """Saved autoscale settings with each unusable value replaced by its default."""
    if not isinstance(raw, dict):
        _log_repair(entry, "autoscale", raw, _AUTOSCALE_DEFAULTS)
        return dict(_AUTOSCALE_DEFAULTS)
    out = {}
    for field, default in _AUTOSCALE_DEFAULTS.items():
        try:
            out[field] = _autoscale_value(field, raw.get(field, default))
        except ValueError:
            out[field] = default
            _log_repair(entry, field, raw[field], default)
    return out


def _validate_placement(val) -> str:
    """"auto" or a non-empty, non-structured-data string (agent id)."""
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"bad placement {val!r}")
    return val.strip()


def validate_state(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("body must be an object")
    out = {"enabled": bool(raw.get("enabled")),
           "protect_unmanaged": bool(raw.get("protect_unmanaged")),
           "entries": [], "hosts": {}}
    age = raw.get("speed_max_age_days")
    age = pl.SPEED_MAX_AGE_DAYS if age in (None, "") else _coerce_int(age, "speed_max_age_days")
    if age < 1:
        raise ValueError(f"speed_max_age_days must be >= 1, got {age}")
    out["speed_max_age_days"] = age
    seen = set()
    entries = raw.get("entries") or []
    if not isinstance(entries, list):
        raise ValueError("entries must be a list")
    for e in entries:
        if not isinstance(e, dict):
            raise ValueError("each entry must be an object")
        model = e.get("model") or ""
        if not isinstance(model, str):
            raise ValueError(f"bad model {model!r}")
        model = model.strip()
        prov = e.get("provider")
        if not model:
            raise ValueError("entry missing model")
        if prov not in _PROVIDERS:
            raise ValueError(f"unknown provider {prov!r}")
        if (model, prov) in seen:
            raise ValueError(f"duplicate entry {model}/{prov}")
        seen.add((model, prov))
        fo = e.get("failover", "semi")
        if fo not in ("semi", "auto"):
            raise ValueError(f"bad failover {fo!r}")
        mn = _coerce_int(e.get("min_replicas", 1), "min_replicas")
        mx = _coerce_int(e.get("max_replicas", mn), "max_replicas")
        if mn < 1 or mx < mn:
            raise ValueError(f"bad replica range {mn}..{mx}")
        rb = e.get("rank_by") or "speed"
        if rb not in _RANK_BY:
            raise ValueError(f"bad rank_by {rb!r}")
        ne = {"model": model, "provider": prov,
              "placement": _validate_placement(e.get("placement", "auto")),
              "failover": fo,
              "priority": _coerce_int(e.get("priority", 100), "priority"),
              "min_replicas": mn, "max_replicas": mx, "rank_by": rb}
        sv = e.get("size_mb")
        if sv not in (None, ""):
            mb = _coerce_int(sv, "size_mb")
            if mb < 1:
                raise ValueError(f"size_mb must be >= 1, got {mb}")
            ne["size_mb"] = mb
        if mx > mn:
            asc = e.get("autoscale")
            if asc is not None and not isinstance(asc, dict):
                raise ValueError(f"bad autoscale {asc!r}")
            ne["autoscale"] = {f: _autoscale_value(f, (asc or {}).get(f, d))
                               for f, d in _AUTOSCALE_DEFAULTS.items()}
        out["entries"].append(ne)
    # Any submitted hosts config is ignored (idle sleep is llama-server's
    # own --sleep-idle-seconds).
    return out


def get_state() -> dict:
    data = agent_registry.load_agents()
    state = (data.get("global") or {}).get("autopilot")
    if not state or not isinstance(state, dict):
        return _default_state()
    return {**state, "entries": [
        {**e, "autoscale": _repaired_autoscale(e["autoscale"], f"{e.get('model')}/{e.get('provider')}")}
        if "autoscale" in e else e
        for e in state.get("entries") or [] if isinstance(e, dict)]}


def set_state(state: dict) -> None:
    with agent_registry.agents_lock:
        data = agent_registry.load_agents()
        data.setdefault("global", {})["autopilot"] = state
        agent_registry.save_agents(data)


# ── Observer: agents.json + provider samples -> plan() contract ──────

def _clean_llama_model(raw) -> "str | None":
    """Strip llama's ' (sleeping)' display suffix; keep the bare model id."""
    if not isinstance(raw, str):
        return None
    return raw.replace(" (sleeping)", "").strip() or None


def _llama_residency(sample: dict) -> "dict | None":
    res = (sample.get("llama") or {}).get("residency")
    return res if isinstance(res, dict) and res.get("aggregate") else None


def _llama_loaded(sample: dict) -> "list[str]":
    """Resident llama models; residency wins over the legacy state+model pair."""
    res = _llama_residency(sample)
    if res is not None:
        return [m["model_id"] for m in res.get("models") or []
                if m.get("provider") == "llama" and m.get("status") in ("loaded", "sleeping", "loading")]
    # legacy branch: a sleeping model is still resident (counts as placed);
    # '(unloaded)' or unknown state means nothing is really loaded.
    llama = sample.get("llama") or {}
    if llama.get("state") not in ("awake", "sleeping"):
        return []
    raw = llama.get("model")
    if isinstance(raw, str) and raw.endswith(" (unloaded)"):
        return []
    m = _clean_llama_model(raw)
    return [m] if m else []


def _vllm_loaded(sample: dict) -> "list[str]":
    v = sample.get("vllm") or {}
    m = v.get("model")
    return [m] if v.get("state") == "running" and m else []


def _lms_loaded(sample: dict) -> "list[str]":
    # ps = loaded instances (per lms_get_ps); STOPPED rows are unloaded.
    ps = sample.get("ps") or []
    return [p.get("model") for p in ps
            if p.get("model") and str(p.get("status") or "").upper() != "STOPPED"]


_LOADED_BY_PROVIDER = {"llama": _llama_loaded, "vllm": _vllm_loaded, "lms": _lms_loaded}


def _llama_answered(sample: dict) -> bool:
    res = _llama_residency(sample)
    if res is not None:
        return res["aggregate"] != "unknown"
    return (sample.get("llama") or {}).get("state") in ("awake", "sleeping")


def _llama_server_state(sample: dict) -> "str | None":
    """awake/sleeping/None derived from residency when present, else legacy state."""
    res = _llama_residency(sample)
    if res is not None:
        agg = res["aggregate"]
        if agg == "sleeping":
            return "sleeping"
        if agg in ("active", "loading", "idle"):
            return "awake"
        return None
    st = (sample.get("llama") or {}).get("state")
    return st if st in ("awake", "sleeping") else None


def _vllm_answered(sample: dict) -> bool:
    # A server that refuses the agent's requests for want of an API key names no models.
    v = sample.get("vllm") or {}
    return v.get("state") == "running" and not (v.get("settings") or {}).get("needs_key")


def _lms_answered(sample: dict) -> bool:
    # Samples without ps_ok (older agents) never count as answered.
    return sample.get("ps_ok") is True


# True when the provider itself reported for that sample.
_ANSWERED_BY_PROVIDER = {"llama": _llama_answered, "vllm": _vllm_answered, "lms": _lms_answered}


def _llama_detail(sample: dict) -> str:
    return f"state={(sample.get('llama') or {}).get('state')}"


def _vllm_detail(sample: dict) -> str:
    return f"state={(sample.get('vllm') or {}).get('state')}"


def _lms_detail(sample: dict) -> str:
    if sample.get("ps_ok") is True:
        return "ps ok"
    return f"ps unreadable: {sample.get('ps_error') or 'no ps_ok in sample'}"


# One-line "why answered/unanswered" per provider for the log.
_SAMPLE_DETAIL_BY_PROVIDER = {"llama": _llama_detail, "vllm": _vllm_detail, "lms": _lms_detail}


def _sample_detail(agent: dict, provider: str) -> str:
    return (agent.get("sample_detail") or {}).get(provider) or "no detail"


def _sample_gpu(sample: dict) -> dict:
    # llama pushes gpu flat at top level; vllm/lms nest it under "system".
    return sample.get("gpu") or (sample.get("system") or {}).get("gpu") or {}


def _sample_ram(sample: dict) -> dict:
    # llama pushes ram flat at top level; vllm/lms nest it under "system".
    return sample.get("ram") or (sample.get("system") or {}).get("ram") or {}


def loaded_now(agent_id: str, caps: dict) -> "dict[str, list]":
    """Models each capable provider's latest sample shows loaded on the agent."""
    import provider_state  # type: ignore[import-not-found]  # sibling
    out: "dict[str, list]" = {}
    for prov in _PROVIDERS:
        if caps.get(prov):
            sample = (provider_state.STORE.get(prov, agent_id) or {}).get("sample") or {}
            out[prov] = _LOADED_BY_PROVIDER[prov](sample)
    return out


def build_observed(deps: dict) -> dict:
    """Snapshot agents.json + per-provider STORE samples into the agent
    dict shape autopilot_planner.plan() consumes."""
    import provider_state  # type: ignore[import-not-found]  # sibling
    data = deps["agents"]() or {}
    agents_map = data.get("agents") or {}
    out: "dict[str, dict]" = {}
    held: "dict[str, dict]" = {}
    for aid, agent in agents_map.items():
        until = agent_registry.hold_until(agent)
        if until is not None:
            # A held host is left out: no placement, no count, no failover onto it.
            caps = agent.get("capabilities") or {}
            held[aid] = {"until": until, "reason": agent.get("hold_reason") or "",
                         "caps": [p for p in _PROVIDERS if caps.get(p)],
                         "loaded": agent.get("hold_loaded") if isinstance(agent.get("hold_loaded"), dict) else {}}
            continue
        caps = agent.get("capabilities") or {}
        provider_caps = [p for p in _PROVIDERS if caps.get(p)]
        loaded: "dict[str, list]" = {}
        answered: "dict[str, bool]" = {}
        detail: "dict[str, str]" = {}
        saturation: "dict[str, float | None]" = {}
        server_state = None
        llama_build = ""
        gpu: dict = {}
        ram: dict = {}
        any_stale = False
        llama_stale = False
        for prov in provider_caps:
            snap = deps["provider_snapshot"](prov, aid) or {}
            sample = snap.get("sample") or {}
            loaded[prov] = _LOADED_BY_PROVIDER[prov](sample)
            answered[prov] = _ANSWERED_BY_PROVIDER[prov](sample)
            detail[prov] = _SAMPLE_DETAIL_BY_PROVIDER[prov](sample)
            if not gpu:
                gpu = _sample_gpu(sample)
            if not ram:
                ram = _sample_ram(sample)
            sat = deps["saturation"](prov, aid) or {}
            saturation[prov] = sat.get("value")
            last_seen = snap.get("last_seen")
            age = time.time() - float(last_seen) if last_seen else None
            stale = age is None or age > provider_state.STALE_AFTER_S
            any_stale = any_stale or stale
            if prov == "llama":
                server_state = _llama_server_state(sample)
                llama_build = str((sample.get("llama") or {}).get("build") or "")[:64]
                llama_stale = stale
        if llama_stale and "llama" in answered:
            answered["llama"] = False
        total_mb = round((gpu.get("vram_total_bytes") or 0) / 1_048_576)
        used_mb = gpu.get("vram_used_mb") or 0
        # available_bytes (not total-used) already excludes reclaimable
        # cache/buffers — psutil's own definition of "free for new work".
        ram_free_mb = round((ram.get("available_bytes") or 0) / 1_048_576)
        liveness = deps["liveness"](agent)
        out[aid] = {
            "provider_caps": provider_caps,
            "live": liveness == "live",
            "liveness": liveness,
            "vram_total_mb": total_mb,
            "vram_free_mb": max(total_mb - used_mb, 0),
            "ram_free_mb": ram_free_mb,
            "loaded": loaded,
            "answered": answered,
            "sample_detail": detail,
            "server_state": server_state,
            "llama_build": llama_build,
            "saturation": saturation,
            "stale": any_stale,
        }
    # Entry-declared size_mb overrides win over discovered sizes (#474).
    sizes = dict(deps["model_sizes"]() or {})
    ov = deps.get("size_overrides")
    sizes.update((ov() if ov else None) or {})
    glob = data.get("global") or {}
    route_pins = {p: (glob.get(sp.pin_dict_key) if isinstance(glob.get(sp.pin_dict_key), dict) else {})
                  for p, sp in providers.PROVIDERS.items() if sp.pin_dict_key}
    return {"agents": out, "held": held, "model_sizes_mb": sizes,
            "model_gpu_layers": deps["model_gpu_layers"]() or {},
            "route_pins": route_pins,
            "speed": _speed_tables(deps.get("speed"), glob, agents_map)}


def _speed_tables(speed_dep, glob: dict, agents_map: dict) -> dict:
    """"llama:<model>" -> per-agent newest live-bench run (#907), for every
    managed llama entry; rows for agents not in the registry are dropped."""
    out: "dict[str, dict]" = {}
    if not speed_dep:
        return out
    for e in ((glob.get("autopilot") or {}).get("entries") or []):
        if e.get("provider") != "llama" or not e.get("model"):
            continue
        key = f"llama:{e['model']}"
        if key in out:
            continue
        per: "dict[str, dict]" = {}
        try:
            rows = speed_dep(e["model"]) or []
        except Exception as exc:
            log.debug("speed table %s: %s", e["model"], exc)
            rows = []
        for r in rows:
            aid = r.get("agent_id")
            if aid not in agents_map:
                continue
            per[aid] = {"gen_tps": r.get("gen_tps"), "latency_s": r.get("latency_s"),
                        "wh_per_ktok": r.get("wh_per_ktok"), "ts": tower_tools.parse_ts(r.get("ts")),
                        "llama_build": str(r.get("llama_build") or ""), "run_id": r.get("run_id"),
                        "hostname": agents_map[aid].get("hostname") or str(aid)[:8]}
        out[key] = per
    return out


_SIZES_CACHE_TTL_S = 600.0
_sizes_cache: "dict[str, float | dict | bool]" = {"ts": 0.0, "sizes": {},
                                                  "layers": {}, "refreshing": False}
_sizes_lock = threading.Lock()
# Llama agents the last refresh left out as down, reassigned whole; one coming back makes a refresh due.
_sizes_skipped: "set[str]" = set()
# Clear only between start_thread() and the end of the first refresh.
_sizes_ready = threading.Event()
_sizes_ready.set()


def _llama_agent_sizes_and_layers(agent: dict) -> "tuple[dict, dict]":
    """(size_mb, gpu_layers) per model_id from one agent's /llama/models/sizes;
    ({}, {}) on any failure (unreachable, old agent, bad JSON) — isolated."""
    r, _tried, err = agent_registry.agent_request(
        "GET", agent, "/llama/models/sizes",
        headers={"Authorization": f"Bearer {agent.get('token') or ''}"},
        timeout=5)
    if r is None or not r.ok:
        if err:
            log.debug("model-size fan-out: llama agent %s: %s", agent.get("hostname"), err)
        return {}, {}
    try:
        body = r.json() or {}
    except Exception:
        return {}, {}
    sizes: "dict[str, int]" = {}
    for mid, size_bytes in (body.get("sizes") or {}).items():
        try:
            mb = round(int(size_bytes) / 1_048_576)
        except (TypeError, ValueError):
            continue
        if mb:
            sizes[mid] = mb
    # meta is absent from old agents — a missing/malformed entry just means
    # gpu_layers unknown for that model, never a hard failure.
    layers: "dict[str, int | None]" = {}
    for mid, meta in (body.get("meta") or {}).items():
        if not isinstance(meta, dict):
            continue
        gl = meta.get("gpu_layers")
        layers[mid] = int(gl) if isinstance(gl, (int, float)) else None
    return sizes, layers


_LMS_SIZE_RE = re.compile(r"^([\d.]+)\s*([KMGT]?B)$", re.IGNORECASE)
_LMS_SIZE_MULT = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4}


def _parse_lms_size_mb(val) -> "int | None":
    """`lms ps --json` 'size' is raw bytes or a formatted string ('8.03 GB');
    best-effort either way, None (not a hard fail) when it's neither."""
    if isinstance(val, (int, float)) and val > 0:
        return round(val / 1_048_576) or None
    if not isinstance(val, str):
        return None
    m = _LMS_SIZE_RE.match(val.strip())
    if not m:
        return None
    try:
        b = float(m.group(1)) * _LMS_SIZE_MULT[m.group(2).upper()]
    except (ValueError, KeyError):
        return None
    return round(b / 1_048_576) or None


def _lms_agent_sizes(agents_map: dict) -> dict:
    """model_id -> size_mb from each lms agent's already-pushed 'ps' sample
    (provider_state.STORE) — no network I/O, so not part of the TTL cache."""
    import provider_state  # type: ignore[import-not-found]  # sibling
    out: "dict[str, int]" = {}
    for aid, agent in agents_map.items():
        if agent.get("status") != "approved":
            continue
        if not (agent.get("capabilities") or {}).get("lms"):
            continue
        snap = provider_state.STORE.get("lms", aid) or {}
        for row in (snap.get("sample") or {}).get("ps") or []:
            if not isinstance(row, dict):
                continue
            try:
                model = row.get("model")
                mb = _parse_lms_size_mb(row.get("size"))
            except Exception:
                continue
            if model and mb:
                out[model] = max(mb, out.get(model, 0))
    return out


def _refresh_model_sizes() -> "tuple[dict, dict]":
    """Fan out to every approved llama agent + merge pushed lms sizes: sizes
    take the agent-max per model, gpu_layers keeps the first value seen."""
    data = agent_registry.load_agents()
    agents_map = data.get("agents") or {}
    sizes_merged: "dict[str, int]" = {}
    layers_merged: "dict[str, int | None]" = {}
    for agent in agents_map.values():
        if agent.get("status") != "approved":
            continue
        if not (agent.get("capabilities") or {}).get("llama"):
            continue
        if agent_registry.agent_liveness(agent) == "down":
            continue
        a_sizes, a_layers = _llama_agent_sizes_and_layers(agent)
        for mid, mb in a_sizes.items():
            key = f"llama:{mid}"
            sizes_merged[key] = max(mb, sizes_merged.get(key, 0))
        for mid, gl in a_layers.items():
            key = f"llama:{mid}"
            layers_merged.setdefault(key, gl)
    for model, mb in _lms_agent_sizes(agents_map).items():
        key = f"lms:{model}"
        sizes_merged[key] = max(mb, sizes_merged.get(key, 0))
    return sizes_merged, layers_merged


def _down_llama_agents() -> "set[str]":
    agents_map = agent_registry.load_agents().get("agents") or {}
    return {aid for aid, a in agents_map.items()
            if a.get("status") == "approved" and (a.get("capabilities") or {}).get("llama")
            and agent_registry.agent_liveness(a) == "down"}


def _skipped_agent_is_back() -> bool:
    """True when an agent the last refresh left out is live or stale again; False on a failed read."""
    skipped = _sizes_skipped
    if not skipped:
        return False
    try:
        agents_map = agent_registry.load_agents().get("agents") or {}
        return any(aid in agents_map and agent_registry.agent_liveness(agents_map[aid]) in ("live", "stale")
                   for aid in skipped)
    except Exception as e:
        log.warning("model-size check for returning agents failed: %s", e)
        return False


def wait_model_sizes(timeout_s: float) -> bool:
    """True once the first size refresh after startup has ended."""
    return _sizes_ready.wait(timeout_s)


def _prod_model_sizes_and_layers() -> "tuple[dict, dict]":
    """Refreshes the cache behind _prod_model_sizes/_prod_model_gpu_layers; reconciler thread only.
    One fan-out, TTL >=600s, in-flight guard, stale-on-failure serving."""
    global _sizes_skipped
    now = time.time()
    back = _skipped_agent_is_back()
    with _sizes_lock:
        fresh = now - _sizes_cache["ts"] < _SIZES_CACHE_TTL_S and not back
        if fresh or _sizes_cache["refreshing"]:
            return dict(_sizes_cache["sizes"]), dict(_sizes_cache["layers"])
        _sizes_cache["refreshing"] = True
    down: "set[str]" = set()
    try:
        down = _down_llama_agents()
        sizes, layers = _refresh_model_sizes()
    except Exception as e:
        log.warning("model-size refresh failed, serving stale cache: %s", e)
        with _sizes_lock:
            # Advance ts even on failure — a bad refresh backs off for a full
            # TTL window instead of re-fanning-out on every subsequent call.
            _sizes_cache["ts"] = time.time()
            _sizes_cache["refreshing"] = False
            _sizes_skipped = down
        return dict(_sizes_cache["sizes"]), dict(_sizes_cache["layers"])
    with _sizes_lock:
        _sizes_cache["ts"] = time.time()
        _sizes_cache["sizes"] = sizes
        _sizes_cache["layers"] = layers
        _sizes_cache["refreshing"] = False
        _sizes_skipped = down
    return dict(sizes), dict(layers)


def _prod_model_sizes() -> dict:
    """Fleet-wide {provider}:{model} -> size_mb map, read from the cache; never calls an agent."""
    with _sizes_lock:
        return dict(_sizes_cache["sizes"])


def _prod_model_gpu_layers() -> dict:
    """Fleet-wide {provider}:{model} -> gpu_layers (int|None), read from the same cache."""
    with _sizes_lock:
        return dict(_sizes_cache["layers"])


def _state_size_overrides() -> dict:
    """Entry-declared size_mb values from the autopilot state, keyed
    {provider}:{model} (#474); non-int/absent entries are skipped."""
    out: "dict[str, int]" = {}
    for e in get_state().get("entries") or []:
        mb = e.get("size_mb")
        if isinstance(mb, int) and mb > 0:
            out[f"{e['provider']}:{e['model']}"] = mb
    return out


def _prod_saturation(provider: str, agent_id: str) -> dict:
    """Best-effort 0..1 saturation from whatever the provider already
    reports; {"value": None} where no comparable signal exists."""
    import provider_state  # type: ignore[import-not-found]  # sibling
    snap = provider_state.STORE.get(provider, agent_id) or {}
    sample = snap.get("sample") or {}
    if provider == "llama":
        ratio = (sample.get("llama") or {}).get("kv_cache_usage_ratio")
        return {"value": float(ratio) if isinstance(ratio, (int, float)) else None}
    if provider == "vllm":
        pct = (sample.get("vllm") or {}).get("kv_cache_usage_pct")
        return {"value": float(pct) / 100.0 if isinstance(pct, (int, float)) else None}
    return {"value": None}  # lms has no comparable saturation signal today


# Manager-installed: model_id -> live-bench rows (bench_live.speed_table).
speed_source = None


def _prod_deps() -> dict:
    import provider_state  # type: ignore[import-not-found]  # sibling
    return {
        "speed": speed_source,
        "agents": agent_registry.load_agents,
        "liveness": agent_registry.agent_liveness,
        "provider_snapshot": provider_state.STORE.get,
        "model_sizes": _prod_model_sizes,
        "model_gpu_layers": _prod_model_gpu_layers,
        "size_overrides": _state_size_overrides,
        "saturation": _prod_saturation,
    }


# ── Reconciler: observe -> plan -> execute/propose, with a ledger ────

_SAT_HISTORY_WINDOW_S = _AUTOSCALE_WINDOW_MAX_S + 1.5 * _TICK_PERIOD_S
_UNLOAD_KINDS = ("scale_down", "unload")
# A confirmed placement survives blank provider samples this long.
BLANK_GRACE_S = 90.0


def _empty_ledger() -> dict:
    return {"last_action_ts": {}, "placed_at": {}, "in_flight_migrations": 0,
            "backoff_until": {}, "unload_backoff": {}, "confirmed": {},
            "blank_since": {}}


def _sample_blank(agent: dict, provider: str) -> bool:
    """True when the provider block lists nothing loaded AND the provider did
    not answer (agent["answered"]; legacy shape: llama server_state only)."""
    if agent["loaded"].get(provider):
        return False
    answered = agent.get("answered")
    if isinstance(answered, dict) and provider in answered:
        return not answered[provider]
    return provider != "llama" or agent.get("server_state") is None


def _copy_nested(d: dict) -> dict:
    """Shallow copy of a {key: dict} map, one level down."""
    return {k: dict(v) for k, v in d.items()}


def route_sync_writes(desired: dict, observed: dict, glob: dict,
                      ledger: "dict | None" = None,
                      now: "float | None" = None,
                      busy: "set[str] | None" = None) -> "list[tuple]":
    """Routing writes converging pins/pools to current placements
    (observed samples + fresh in-flight ledger placements):
    ("pin", provider, model, agent_id) and ("pool_add", provider, agent_id).
    Hosts in busy (a Tools run in flight, #779) receive no new traffic."""
    writes: "list[tuple]" = []
    busy = busy or set()
    if not desired.get("enabled"):
        return writes
    for e in desired.get("entries") or []:
        prov, model = e["provider"], e["model"]
        multi = int(e.get("max_replicas", 1)) > 1
        placed = pl._effective_placements(e, pl._key(e), observed, ledger, now)
        if not placed:
            continue
        if multi:
            pool = glob.get(f"{prov}_pool") or []
            writes.extend(("pool_add", prov, aid) for aid in placed
                          if aid not in pool and aid not in busy)
        spec = providers.get(prov)
        pin_key = getattr(spec, "pin_dict_key", None)
        if not pin_key:
            continue
        cur = (glob.get(pin_key) or {}).get(model)
        if multi and len(placed) > 1:
            # 2+ replicas serving: pool RR governs; a pin would defeat it.
            if cur is not None:
                writes.append(("pin", prov, model, None))
            continue
        # placed already contains live agents only.
        if cur in placed:
            continue
        target = next((aid for aid in placed if aid not in busy), None)
        if target is not None:
            writes.append(("pin", prov, model, target))
    return writes


# How long a request waits for a running pass before it is refused.
_REQUEST_LOCK_WAIT_S = 2.0
_BUSY_MSG = "Autopilot is busy, for example loading a model. Try again shortly."


class ReconcilerBusy(RuntimeError):
    """The reconciler lock stayed taken for the caller's whole wait."""


class Reconciler:
    def __init__(self, get_state, build_observed, executor, route_sync=None,
                 busy_agents=None, is_held=None):
        self._get_state = get_state
        self._observe = build_observed
        self._exec = executor
        self._route_sync = route_sync
        self._busy_agents = busy_agents
        self._is_held = is_held
        self._proposals: "dict[str, dict]" = {}
        self._unanswered_seen: "set[tuple[str, str]]" = set()
        self._sat_history: "dict[str, list]" = {}
        self._grace_expired: "set[tuple[str, str]]" = set()
        self.ledger = _empty_ledger()
        # Coarse reentrant lock: serializes the background tick against
        # route-triggered apply/dismiss/tick calls (#472 Task 7).
        self._lock = threading.RLock()
        self.last_plan_ts: "float | None" = None
        # Lock-free read snapshots, reassigned whole after each mutation;
        # proposals()/ledger_view read these instead of taking self._lock.
        self._snapshot: "list[dict]" = []
        self.ledger_view: dict = _empty_ledger()

    @contextmanager
    def _locked(self, wait_s: "float | None"):
        """Holds the lock; raises ReconcilerBusy after wait_s (None waits without limit)."""
        if not self._lock.acquire(timeout=-1 if wait_s is None else wait_s):
            raise ReconcilerBusy(_BUSY_MSG)
        try:
            yield
        finally:
            self._lock.release()

    def tick(self, now: float, wait_s: "float | None" = None) -> dict:
        with self._locked(wait_s):
            desired = self._get_state()
            observed = self._observe()
            self._log_unanswered(observed)
            self._prune_stale_keys(desired, observed)
            self._debounce_blank(observed, now, record=True)
            self._prune_placed_at(observed, now)
            self._refresh_sat_history(desired, observed, now)
            actions = pl.plan(desired, observed, self.ledger, now)
            if log.isEnabledFor(logging.DEBUG):
                self._log_tick(desired, observed, actions, now)
            sig = lambda a: (a.kind, a.provider, a.model, a.agent_id)
            current = {sig(a) for a in actions}
            self._proposals = {pid: p for pid, p in self._proposals.items()
                               if tuple(p["sig"]) in current}
            for a in actions:
                if a.auto:
                    ok = self._run(a, now)
                    agent_obs = observed["agents"].get(a.agent_id)
                    if ok and a.kind in _UNLOAD_KINDS and agent_obs is not None:
                        # Drop the unloaded copy from this tick's snapshot.
                        loaded = agent_obs.setdefault("loaded", {})
                        loaded[a.provider] = [m for m in (loaded.get(a.provider) or [])
                                              if m != a.model]
                elif not any(tuple(p["sig"]) == sig(a)
                             for p in self._proposals.values()):
                    pid = uuid.uuid4().hex[:12]
                    self._proposals[pid] = {"id": pid, "sig": list(sig(a)),
                                            "action": asdict(a), "created": now,
                                            "reason": a.reason}
            if self._route_sync:
                try:
                    busy = self._busy_agents() if self._busy_agents else set()
                    self._route_sync(desired, observed, self.ledger, now, busy)
                except Exception as e:
                    log.warning("autopilot route sync failed: %s", e)
            self.last_plan_ts = now
            self._refresh_snapshot()
            return {"actions": [asdict(a) for a in actions],
                    "proposals": self._snapshot,
                    "entry_status": pl.entry_status(desired, observed,
                                                    self.ledger, now)}

    def _log_unanswered(self, observed: dict) -> None:
        """One INFO line when a capable agent's provider sample turns stale or unknown, one when it reports again (#967)."""
        now_set = {(aid, prov) for aid, a in observed["agents"].items()
                   for prov in a.get("provider_caps") or [] if pl._unanswered(a, prov)}
        held = observed.get("held") or {}
        now_set |= {(aid, prov) for aid, prov in self._unanswered_seen if aid in held}
        for aid, prov in sorted(now_set - self._unanswered_seen):
            log.info("autopilot: agent:%s %s sample stale or unknown (%s) — skipping placement until it reports again",
                     aid[:8], prov, _sample_detail(observed["agents"][aid], prov))
        for aid, prov in sorted(self._unanswered_seen - now_set):
            log.info("autopilot: agent:%s %s sample fresh again", aid[:8], prov)
        self._unanswered_seen = now_set

    def _log_tick(self, desired: dict, observed: dict, actions: list, now: float) -> None:
        for aid, a in observed["agents"].items():
            log.debug("autopilot tick: agent:%s liveness=%s loaded=%s answered=%s detail=%s "
                      "last_action=%s", aid[:8], a.get("liveness"), a.get("loaded"),
                      a.get("answered"), a.get("sample_detail"),
                      f"{now - self.ledger['last_action_ts'][aid]:.0f}s ago"
                      if aid in self.ledger["last_action_ts"] else "never")
        for k, st in pl.entry_status(desired, observed, self.ledger, now).items():
            log.debug("autopilot tick: %s placed=%s want=%s blocked=%s confirmed=%s "
                      "blank_since=%s backoff=%s", k, st.get("placed"), st.get("want"),
                      st.get("blocked"), sorted(a[:8] for a in self.ledger["confirmed"].get(k, ())),
                      {a[:8]: f"{now - t:.0f}s" for a, t in self.ledger["blank_since"].get(k, {}).items()},
                      f"{self.ledger['backoff_until'][k] - now:.0f}s"
                      if self.ledger["backoff_until"].get(k, 0) > now else None)
        log.debug("autopilot tick: %d action(s): %s", len(actions),
                  [(a.kind, a.provider, a.model, (a.agent_id or "")[:8], a.reason) for a in actions])

    def _prune_stale_keys(self, desired: dict, observed: dict) -> None:
        """Drop sat-history/ledger keys for entries and agents that no
        longer exist."""
        keys = {f"{e['model']}/{e['provider']}"
                for e in desired.get("entries") or []}
        for d in (self._sat_history, self.ledger["placed_at"],
                  self.ledger["backoff_until"], self.ledger["unload_backoff"],
                  self.ledger["confirmed"], self.ledger["blank_since"]):
            for k in list(d):
                if k not in keys:
                    del d[k]
        known = set(observed["agents"]) | set(observed.get("held") or {})
        for d in (self.ledger["unload_backoff"], self.ledger["blank_since"]):
            for amap in d.values():
                for aid in list(amap):
                    if aid not in known:
                        del amap[aid]
        for aid in list(self.ledger["last_action_ts"]):
            if aid not in known:
                del self.ledger["last_action_ts"][aid]

    def _debounce_blank(self, observed: dict, now: float, record: bool) -> None:
        """Keep a confirmed placement in `observed` through BLANK_GRACE_S of blank
        samples; a sample showing another model (or a real unload) drops it at once."""
        ledger = self.ledger if record else self.ledger_view
        blank_since = ledger["blank_since"]
        inject: "list[tuple[dict, str, str]]" = []
        for k, aids in ledger["confirmed"].items():
            model, _, provider = k.rpartition("/")
            since_map = blank_since.setdefault(k, {}) if record else blank_since.get(k, {})
            for aid in aids:
                agent = observed["agents"].get(aid)
                if agent is None or not pl._reporting(agent):
                    continue
                if not _sample_blank(agent, provider):
                    if record:
                        since = since_map.pop(aid, None)
                        if model not in (agent["loaded"].get(provider) or []):
                            log.info("autopilot: %s dropped on agent:%s — %s answered with "
                                     "loaded=%s (%s)%s", k, aid[:8], provider,
                                     agent["loaded"].get(provider) or [],
                                     _sample_detail(agent, provider),
                                     f" after {now - since:.0f}s blank" if since else "")
                        elif since is not None:
                            log.info("autopilot: %s on agent:%s reported again after %.0fs blank",
                                     k, aid[:8], now - since)
                    continue
                since = since_map.get(aid)
                if since is None and record:
                    since = since_map[aid] = now
                    log.info("autopilot: %s on agent:%s — blank sample (%s); holding the "
                             "placement for %.0fs", k, aid[:8],
                             _sample_detail(agent, provider), BLANK_GRACE_S)
                if since is not None and now - since < BLANK_GRACE_S:
                    inject.append((agent, provider, model))
                elif record and since is not None and (k, aid) not in self._grace_expired:
                    self._grace_expired.add((k, aid))
                    log.info("autopilot: %s on agent:%s — blank grace expired after %.0fs; "
                             "placement dropped", k, aid[:8], now - since)
        if record:
            live = {(k, aid) for k, m in blank_since.items() for aid in m}
            self._grace_expired &= live
        # Injected after the scan; every blank check above reads the raw sample.
        for agent, provider, model in inject:
            agent["loaded"].setdefault(provider, []).append(model)

    def _prune_placed_at(self, observed: dict, now: float) -> None:
        """Confirm placed_at rows a reporting agent shows loaded; past the grace
        window drop rows a live agent no longer reports or whose agent is gone."""
        confirmed = self.ledger["confirmed"]
        held = observed.get("held") or {}
        for k, amap in list(self.ledger["placed_at"].items()):
            model, _, provider = k.rpartition("/")
            reported = set(pl._placements({"model": model, "provider": provider}, observed))
            for aid, ts in list(amap.items()):
                if aid in held:
                    continue
                agent = observed["agents"].get(aid)
                if aid in reported:
                    if aid not in confirmed.setdefault(k, set()):
                        log.info("autopilot: %s confirmed on agent:%s %.0fs after the load",
                                 k, aid[:8], now - ts)
                    confirmed[k].add(aid)
                    continue
                if now - ts < pl.PLACEMENT_FRESH_S:
                    continue
                if agent is None or agent["live"]:
                    log.info("autopilot: %s on agent:%s not reported loaded %.0fs after the "
                             "load; placement row dropped", k, aid[:8], now - ts)
                    del amap[aid]
        # confirmed never outlives its placed_at row; blank_since never outlives confirmed.
        for k in list(confirmed):
            confirmed[k] &= set(self.ledger["placed_at"].get(k, {}))
            if not confirmed[k]:
                del confirmed[k]
        blank_since = self.ledger["blank_since"]
        for k in list(blank_since):
            keep = confirmed.get(k) or set()
            for aid in list(blank_since[k]):
                if aid not in keep:
                    del blank_since[k][aid]
            if not blank_since[k]:
                del blank_since[k]

    def _refresh_sat_history(self, desired: dict, observed: dict, now: float) -> None:
        """Append (now, max saturation across placed replicas) per entry,
        trimmed to _SAT_HISTORY_WINDOW_S, feeding evaluate_autoscale."""
        cutoff = now - _SAT_HISTORY_WINDOW_S
        for e in desired.get("entries") or []:
            k = f"{e['model']}/{e['provider']}"
            placed = pl._placements(e, observed)
            vals = [s for aid in placed
                    if (s := (observed["agents"][aid].get("saturation") or {})
                        .get(e["provider"])) is not None]
            # No live placement: the ring resets so stale points can't drive autoscale.
            hist = ([pt for pt in self._sat_history.get(k, []) if pt[0] >= cutoff]
                    if placed else [])
            if vals:
                hist.append((now, max(vals)))
            self._sat_history[k] = hist
        observed["sat_history"] = self._sat_history

    def _run(self, action, now: float):
        # A Tools run (report card/benchmark/autotune) owns that host's model
        # slot; skip without backoff so the next tick retries (#776).
        if self._busy_agents and action.agent_id in self._busy_agents():
            log.info("autopilot: skip %s on agent:%s — tool run in flight",
                     action.kind, (action.agent_id or "")[:8])
            return False
        if self._is_held and self._is_held(action.agent_id):
            log.info("autopilot: skip %s on agent:%s — host on hold",
                     action.kind, (action.agent_id or "")[:8])
            return False
        # Brackets only failover-class (reason startswith "failover:") actions.
        is_migration = action.reason.startswith("failover:")
        if is_migration:
            self.ledger["in_flight_migrations"] += 1
        log.info("autopilot: %s %s/%s -> agent:%s (%s)", action.kind, action.provider,
                 action.model, (action.agent_id or "")[:8], action.reason)
        t0 = time.monotonic()
        try:
            ok = self._exec(action)
        finally:
            if is_migration:
                self.ledger["in_flight_migrations"] = max(
                    0, self.ledger["in_flight_migrations"] - 1)
        k = action.entry_key
        log.info("autopilot: %s %s/%s on agent:%s %s in %.1fs%s", action.kind, action.provider,
                 action.model, (action.agent_id or "")[:8], "ok" if ok else "FAILED",
                 time.monotonic() - t0,
                 "" if ok or action.kind == "wake" else " — entry backs off 300s")
        if ok:
            self.ledger["last_action_ts"][action.agent_id] = now
            if action.kind in ("load", "migrate", "scale_up"):
                self.ledger["placed_at"].setdefault(k, {})[action.agent_id] = now
            if action.kind in _UNLOAD_KINDS:
                self.ledger["placed_at"].get(k, {}).pop(action.agent_id, None)
            self.ledger["confirmed"].get(k, set()).discard(action.agent_id)
            since = self.ledger["blank_since"].get(k)
            if since is not None:
                since.pop(action.agent_id, None)
                if not since:
                    del self.ledger["blank_since"][k]
        elif action.kind in _UNLOAD_KINDS:
            # Unload failures back off that entry+agent pair only.
            self.ledger["unload_backoff"].setdefault(k, {})[action.agent_id] = now + 300.0
        elif action.kind != "wake":
            # A failed best-effort wake never backs the entry off.
            self.ledger["backoff_until"][k] = now + 300.0
        return ok

    def _refresh_snapshot(self) -> None:
        """Publish fresh read snapshots; caller must already hold self._lock."""
        self._snapshot = sorted(self._proposals.values(), key=lambda p: p["created"])
        self.ledger_view = {
            "last_action_ts": dict(self.ledger["last_action_ts"]),
            "placed_at": _copy_nested(self.ledger["placed_at"]),
            "in_flight_migrations": self.ledger["in_flight_migrations"],
            "backoff_until": dict(self.ledger["backoff_until"]),
            "unload_backoff": _copy_nested(self.ledger["unload_backoff"]),
            "confirmed": {k: set(v) for k, v in self.ledger["confirmed"].items()},
            "blank_since": _copy_nested(self.ledger["blank_since"]),
        }

    def proposals(self) -> "list[dict]":
        return self._snapshot

    def observe(self, now: "float | None" = None) -> dict:
        """A fresh observation with the blank-sample grace applied (ledger
        untouched) — used by GET to compute entry_status."""
        observed = self._observe()
        self._debounce_blank(observed, now if now is not None else time.time(),
                             record=False)
        return observed

    def apply(self, pid: str, now: float = None, wait_s: "float | None" = None) -> dict:
        import time as _t
        with self._locked(wait_s):
            p = self._proposals.pop(pid, None)
            if not p:
                raise KeyError(pid)
            ok = self._run(pl.Action(**p["action"]), now if now is not None
                           else _t.time())
            self._refresh_snapshot()
            return {"ok": ok, "action": p["action"]}

    def dismiss(self, pid: str, wait_s: "float | None" = None) -> None:
        with self._locked(wait_s):
            self._proposals.pop(pid, None)
            self._refresh_snapshot()


# ── Executors: dispatch a planned Action to provider-specific side effects ──

# Agent response fields worth one log line per action.
_RESP_LOG_KEYS = ("already_loaded", "verified", "timeout", "instances", "error", "detail")


def make_executor(deps: dict, entries_by_key):
    """Build an executor(Action) -> bool per the #472 behavior matrix.
    entries_by_key: dict[entry_key, entry] snapshot, or a zero-arg callable."""

    def _entries() -> dict:
        eb = entries_by_key() if callable(entries_by_key) else entries_by_key
        return eb or {}

    def _audit(action, outcome: str) -> None:
        deps["audit"](f"autopilot:{action.kind}",
                      f"{action.model}@{action.agent_id[:8]}", outcome,
                      {"model": action.model, "provider": action.provider,
                       "agent": action.agent_id, "reason": action.reason,
                       "auto": action.auto})

    def _route_replica(action, in_pool: bool) -> None:
        entry = _entries().get(action.entry_key) or {}
        if int(entry.get("max_replicas", 1)) > 1:
            deps["pool_update"](action.provider, action.agent_id, in_pool)
        elif in_pool:
            deps["set_pin"](action.provider, action.model, action.agent_id)
        else:
            deps["clear_pin_if"](action.provider, action.model, action.agent_id)

    def _call(provider, method, path, body=None) -> bool:
        """proxy call that also honours an ok:false body on an HTTP 2xx."""
        ok, resp = deps["proxy"](provider, method, path, body)
        ok = bool(ok) and (not isinstance(resp, dict) or resp.get("ok", True) is not False)
        summary = ({key: resp[key] for key in _RESP_LOG_KEYS if key in resp}
                   if isinstance(resp, dict) else resp)
        log.info("autopilot: agent %s %s %s -> %s %s", method, path, body or "",
                 "ok" if ok else "FAILED", summary or "")
        return ok

    def _load(action) -> bool:
        provider, model, agent_id = action.provider, action.model, action.agent_id
        if provider in ("llama", "lms"):
            ok = _call(provider, "POST", f"/{provider}/load", {"model": model})
        elif provider == "vllm":
            ok = deps["vllm_svc"](agent_id, model)
        else:
            ok = False
        if ok:
            _route_replica(action, True)
            # Clear other models' pins pointing at this now-displaced host.
            spec = providers.get(provider)
            clear = deps.get("clear_host_pins")
            if getattr(spec, "single_resident", False) and clear:
                clear(provider, agent_id, model)
        return ok

    def _unload(action) -> bool:
        ok = _call(action.provider, "POST", f"/{action.provider}/unload",
                   {"model": action.model})
        if ok:
            _route_replica(action, False)
        return ok

    def execute(action) -> bool:
        if action.kind == "download":
            _audit(action, "refused")
            return False
        if action.provider == "vllm" and action.auto:
            _audit(action, "refused")
            return False
        if action.kind in _UNLOAD_KINDS and action.provider not in pl.UNLOADABLE_PROVIDERS:
            _audit(action, "unsupported")
            return False
        if action.kind == "sleep":
            # Idle sleep is llama-server's own --sleep-idle-seconds.
            _audit(action, "unsupported")
            return False

        try:
            if action.kind in ("load", "scale_up"):
                forecast_wiring.count("model_loads")
                ok = _load(action)
            elif action.kind in _UNLOAD_KINDS:
                forecast_wiring.count("model_unloads")
                ok = _unload(action)
            elif action.kind == "wake":
                forecast_wiring.count("model_wakes")
                ok = _call(action.provider, "POST", "/llama/server/wake", {})
            else:
                ok = False
        except Exception as e:
            log.debug("autopilot executor raised on %s: %s", action.kind, e)
            _audit(action, "error")
            return False

        _audit(action, "ok" if ok else "fail")
        return ok

    return execute


# ── Production deps: wire make_executor's callables to real agent I/O ──────

_AUDIT_DB_PATH = manager_db.resolve_paths(Path(__file__).resolve().parents[2] / "data")["audit"]


def _agent_ok(r, body) -> bool:
    """HTTP 2xx and, when the body is a dict, no ok:false in it."""
    return (r is not None and r.ok
            and (not isinstance(body, dict) or body.get("ok", True) is not False))


def _prod_agent_call(agent_id: str, method: str, path: str,
                     json_body: "dict | None" = None, timeout: float = 30):
    """One HTTP hop to a specific agent id; headers match proxy_to_primary.
    Returns (Response|None, body dict)."""
    agent = agent_registry.resolve_agent_by_id(agent_id)
    if not agent or not agent.get("token"):
        return None, {}
    headers = {"Authorization": f"Bearer {agent['token']}"}
    r, _tried, _err = agent_registry.agent_request(
        method, agent, path, headers=headers, timeout=timeout, json=json_body)
    if r is None:
        return None, {}
    try:
        body = r.json()
    except Exception:
        body = {}
    return r, body


# Covers the agent's load worst case: llama scan+unload+settle+load, lms 180 s + verify.
_LOAD_TIMEOUT_S = 200.0
# Covers the agent's unload worst case: llama unload+settle, lms 60 s HTTP + 30 s CLI fallback.
_UNLOAD_TIMEOUT_S = 120.0


def _make_prod_proxy(agent_id: str):
    """proxy dep bound to one action's target agent_id; load calls get the
    longer model-load timeout."""
    def _proxy(provider, method, path, json=None):
        to = (_LOAD_TIMEOUT_S if path.endswith("/load")
              else _UNLOAD_TIMEOUT_S if path.endswith("/unload") else 30)
        r, body = _prod_agent_call(agent_id, method, path, json, timeout=to)
        return _agent_ok(r, body), body
    return _proxy


def _pin_key(provider: str) -> "str | None":
    """The provider's glob pin dict key, None for providers without pins."""
    return getattr(providers.get(provider), "pin_dict_key", None)


def _prod_mutate_pins(provider: str, mutate) -> bool:
    """Apply mutate(pins) to a copy of glob[<provider>_model_pins] under the
    registry lock; saves and returns True only when mutate returns True."""
    pin_key = _pin_key(provider)
    if not pin_key:
        return False
    with agent_registry.agents_lock:
        data = agent_registry.load_agents()
        glob = data.setdefault("global", {})
        pins = dict(glob.get(pin_key) or {})
        if not mutate(pins):
            return False
        glob[pin_key] = pins
        agent_registry.save_agents(data)
    return True


def _prod_set_pin(provider: str, model: str, agent_id: "str | None") -> None:
    """Set or drop glob[<provider>_model_pins][model]."""
    def _set(pins):
        if agent_id:
            pins[model] = agent_id
        else:
            pins.pop(model, None)
        return True
    _prod_mutate_pins(provider, _set)


def _prod_clear_pin_if(provider: str, model: str, agent_id: str) -> None:
    """Drop glob[<provider>_model_pins][model] only while it points at agent_id."""
    _prod_mutate_pins(provider, lambda pins: pins.get(model) == agent_id
                      and pins.pop(model) is not None)


def _prod_pool_update(provider: str, agent_id: str, in_pool: bool) -> bool:
    ok, _err, _pool, _hostname = agent_registry.set_pool_membership(agent_id, provider, in_pool)
    return ok


def _prod_clear_host_pins(provider: str, agent_id: str, keep_model: str) -> None:
    """Remove <provider>_model_pins entries pointing at agent_id for any
    model other than keep_model."""
    stale: "list[str]" = []
    def _clear(pins):
        stale[:] = [m for m, aid in pins.items()
                    if aid == agent_id and m != keep_model]
        for m in stale:
            del pins[m]
        return bool(stale)
    if _prod_mutate_pins(provider, _clear):
        log.info("autopilot: cleared %d stale %s pin(s) on %s after loading %s",
                 len(stale), provider, agent_id[:8], keep_model)


def _vllm_rewrite_model(cur: dict, model: str) -> "dict | None":
    """Start command with only the model changed: the positional after `serve`, else the
    value of the single `--model` arg. None for any other shape."""
    head = shlex.split(cur.get("binary", "") or "")
    args = cur.get("args") or []
    at = head.index("serve", 1) + 1 if "serve" in head[1:] else 0
    if at and len(head) == at + 1:
        head[at] = model
        return {"binary": shlex.join(head), "args": args}
    module = len(head) == 3 and head[1] == "-m" and head[2].startswith("vllm.")
    # Changes --model only for agents that send "editable".
    if "editable" not in cur or not (module or (at and len(head) == at)):
        return None
    rows = [i for i, a in enumerate(args) if str(a.get("flag") or "").split("=", 1)[0] == "--model"]
    if len(rows) != 1:
        return None
    row = args[rows[0]]
    if "=" in row["flag"]:
        new = {**row, "flag": f"--model={model}"}
    elif row.get("value"):
        new = {**row, "value": model}
    else:
        return None
    return {"binary": shlex.join(head), "args": args[:rows[0]] + [new] + args[rows[0] + 1:]}


# Longer than the agent takes to write a vLLM start command (15 s) and restart the service (180 s).
VLLM_CONTROL_TIMEOUT_S = 200


def _prod_vllm_svc(agent_id: str, model: str) -> bool:
    """Change the model in the agent's vLLM start command and restart in the same POST."""
    r, cur = _prod_agent_call(agent_id, "GET", "/vllm/server/svcconfig")
    if r is None or not r.ok or not cur.get("ok"):
        return False
    if cur.get("editable") is False:
        log.warning("autopilot: vLLM start command on %s can't be changed: %s", agent_id[:8], cur.get("reason"))
        return False
    rewritten = _vllm_rewrite_model(cur, model)
    if rewritten is None:
        return False
    body = {**rewritten, "restart": True}
    r2, body2 = _prod_agent_call(agent_id, "POST", "/vllm/server/svcconfig", body, timeout=VLLM_CONTROL_TIMEOUT_S)
    return _agent_ok(r2, body2)


# Bounds audit_log growth from this module's own inserts (separate connection).
_AUDIT_MAX_ROWS = 100000
_AUDIT_PRUNE_EVERY = 200

# Event gate for executor audit rows; replaced by the manager at wiring time.
audit_enabled = lambda: True  # noqa: E731


def _prod_audit(action_str: str, target: str, outcome: str, detail=None) -> None:
    """INSERT into the #217 audit_log table; write failures are logged,
    never raised."""
    if not audit_enabled():
        return
    try:
        with manager_db.audit_write():
            conn = sqlite3.connect(str(_AUDIT_DB_PATH), timeout=5.0)
            try:
                conn.execute("PRAGMA busy_timeout=5000")
                cur = conn.execute(
                    "INSERT INTO audit_log (ts, actor, role, ip, auth, method, path, action, target, status, outcome, detail, event)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (datetime.now(timezone.utc).isoformat(timespec="seconds"),
                     "autopilot", "system", "-", "internal", "", "", action_str, target, None, outcome,
                     json.dumps(detail, default=str) if detail else None, "autopilot.executor"))
                if cur.lastrowid and cur.lastrowid % _AUDIT_PRUNE_EVERY == 0:
                    conn.execute(
                        "DELETE FROM audit_log WHERE id <= (SELECT MAX(id) FROM audit_log) - ?",
                        (_AUDIT_MAX_ROWS,))
                conn.commit()
            finally:
                conn.close()
    except Exception as e:
        log.debug("autopilot audit write failed: %s", e)


def _prod_executor_deps(agent_id: str) -> dict:
    return {
        "proxy": _make_prod_proxy(agent_id),
        "set_pin": _prod_set_pin,
        "clear_pin_if": _prod_clear_pin_if,
        "pool_update": _prod_pool_update,
        "clear_host_pins": _prod_clear_host_pins,
        "audit": _prod_audit,
        "vllm_svc": _prod_vllm_svc,
    }


def _prod_entries_by_key() -> dict:
    return {f"{e['model']}/{e['provider']}": e for e in (get_state().get("entries") or [])}


def _prod_executor(action) -> bool:
    """Builds deps fresh per action (proxy bound to action.agent_id) and
    reads entries_by_key live from get_state(), then dispatches."""
    return make_executor(_prod_executor_deps(action.agent_id), _prod_entries_by_key)(action)


def _prod_route_sync(desired: dict, observed: dict,
                     ledger: "dict | None" = None,
                     now: "float | None" = None,
                     busy: "set[str] | None" = None) -> None:
    """Apply route_sync_writes via the same pin/pool helpers the executor
    uses; every write is logged."""
    glob = (agent_registry.load_agents().get("global") or {})
    for w in route_sync_writes(desired, observed, glob, ledger, now, busy):
        if w[0] == "pin":
            _, prov, model, aid = w
            _prod_set_pin(prov, model, aid)
            log.info("autopilot route-sync: %s %s/%s%s",
                     "pinned" if aid else "unpinned", prov, model,
                     f" -> {aid[:8]}" if aid else " (2+ replicas, pool RR)")
        else:
            _, prov, aid = w
            _prod_pool_update(prov, aid, True)
            log.info("autopilot route-sync: added %s to %s pool", aid[:8], prov)


def _prod_busy_agents() -> "set[str]":
    try:
        import tool_activity
        return tool_activity.busy_agents()
    except Exception:
        return set()


def _prod_is_held(agent_id: str) -> bool:
    """True while the agent's hold runs; False when agents.json is unreadable."""
    try:
        agent = (agent_registry.load_agents().get("agents") or {}).get(agent_id)
    except Exception:
        return False
    return agent_registry.hold_until(agent) is not None


RECONCILER = Reconciler(get_state=get_state,
                        build_observed=lambda: build_observed(_prod_deps()),
                        executor=_prod_executor,
                        route_sync=_prod_route_sync,
                        busy_agents=_prod_busy_agents,
                        is_held=_prod_is_held)


# ── Routes: mount /api/autopilot* on the manager app ──────────────────

def register_routes(app, ctx, auth) -> None:
    """Mount /api/autopilot* on `app`, each route wrapped with `auth`."""
    from flask import jsonify, request as flask_request

    @app.route("/api/autopilot")
    @auth
    def autopilot_get():
        state = get_state()
        return jsonify({"state": state, "proposals": RECONCILER.proposals(),
                        "last_plan_ts": RECONCILER.last_plan_ts,
                        "tick_period_s": _TICK_PERIOD_S,
                        "entry_status": pl.entry_status(
                            state, RECONCILER.observe(),
                            RECONCILER.ledger_view, time.time())})

    @app.route("/api/autopilot", methods=["PUT"])
    @auth
    def autopilot_put():
        body = flask_request.get_json(silent=True)
        try:
            state = validate_state(body)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        set_state(state)
        return jsonify({"ok": True, "state": state})

    @app.route("/api/autopilot/proposals/<pid>/apply", methods=["POST"])
    @auth
    def autopilot_apply(pid):
        try:
            result = RECONCILER.apply(pid, wait_s=_REQUEST_LOCK_WAIT_S)
        except KeyError:
            return jsonify({"error": "unknown proposal"}), 404
        except ReconcilerBusy:
            return jsonify({"error": _BUSY_MSG}), 409
        return jsonify(result)

    @app.route("/api/autopilot/proposals/<pid>/dismiss", methods=["POST"])
    @auth
    def autopilot_dismiss(pid):
        try:
            RECONCILER.dismiss(pid, wait_s=_REQUEST_LOCK_WAIT_S)
        except ReconcilerBusy:
            return jsonify({"error": _BUSY_MSG}), 409
        return jsonify({"ok": True})

    @app.route("/api/autopilot/tick", methods=["POST"])
    @auth
    def autopilot_tick():
        if not wait_model_sizes(_REQUEST_LOCK_WAIT_S) or _skipped_agent_is_back():
            return jsonify({"error": "Autopilot is still reading model sizes. Try again shortly."}), 409
        try:
            return jsonify(RECONCILER.tick(time.time(), wait_s=_REQUEST_LOCK_WAIT_S))
        except ReconcilerBusy:
            return jsonify({"error": _BUSY_MSG}), 409


def _background_pass() -> None:
    """One reconciler-thread pass: model sizes when due, then a tick."""
    try:
        _prod_model_sizes_and_layers()
    finally:
        _sizes_ready.set()
    RECONCILER.tick(time.time())


def start_thread(ctx=None) -> None:
    """Daemon thread ticking RECONCILER every 30s; exceptions are logged,
    never raised. ctx is reserved for future wiring; unused for now."""
    if "pytest" in sys.modules:
        return

    def _loop():
        while True:
            try:
                _background_pass()
            except Exception as e:
                log.warning("reconciler tick failed: %s", e)
            time.sleep(_TICK_PERIOD_S)

    _sizes_ready.clear()
    threading.Thread(target=_loop, name="autopilot-reconciler", daemon=True).start()
