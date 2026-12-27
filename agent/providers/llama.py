"""llama.cpp provider — 32 routes + collector + perf-controller background."""

from __future__ import annotations

import asyncio
import configparser
import contextlib
import getpass
import glob
import json
import logging
import math
import os
import pwd
import queue as _queue_lib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable, Iterator, Optional
from urllib.parse import urlparse

import requests
from fastapi import Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
import stream_pool  # type: ignore[import-not-found]  # sibling at agent root
from _best_effort import best_effort  # type: ignore[import-not-found]  # sibling at agent root
from _bench_replay import BenchReplayBuffer, AUTOTUNE_KEEP_TYPES  # type: ignore[import-not-found]  # sibling at agent root

from collectors.gpu import collect_gpu  # type: ignore
from . import _shared
from . import llama_counters
from . import llama_install
from . import llama_inventory
from . import llama_sse
from . import llama_upgrade
from . import power_arbiter
from . import residency
from . import run_conditions
from . import llama_bench_live as _bl
from . import llama_autotune as _at

# PR2: minimal spec the agent's heartbeat body emits so the manager can
# discover what this agent serves. Manager-side providers/llama.py owns the
# fleet aggregator + UI metadata; this is the agent-side counterpart.
PROVIDER_SPEC = {
    "name": "llama",
    "capability_key": "llama",
    "push_endpoint": "/api/remote/provider-state",
}

log = logging.getLogger("llm-systems-agent.providers.llama")

_ctx = None


def set_context(ctx) -> None:
    global _ctx
    _ctx = ctx


def _require_ctx():
    if _ctx is None:
        raise RuntimeError("providers.llama.set_context() not called")
    return _ctx


# ── Module state ───────────────────────────────────────────────────────

_LLAMA_METRICS_IDLE_THRESHOLD_S = 60
# Cap on the /props chat_template text carried in each heartbeat sample.
_LLAMA_CHAT_TEMPLATE_MAX_CHARS = 2000

_llama_info_cache: dict[str, Any] = {}
_llama_info_last_poll: float = 0.0
_llama_info_last_active_ts: float = 0.0
_llama_info_last_tokens_total: "int | None" = None
_llama_loaded = {"last": None}
# Per-model windowed prompt-cache / speculative counters (#1303).
_llama_counters = llama_counters.CounterWindow()
_llama_info_idle_logged: bool = False
_llama_build_last: str = ""

# Last llama /v1/models probe, folded into HostResidency by the collector tick.
_residency_inputs: dict[str, Any] = {"models": [], "server": "unknown", "ts": 0.0}
_reconcile_hook: "Optional[Callable[[], None]]" = None
# Early-tick coalescing window; a request inside it is deferred to its end.
_RECONCILE_WINDOW_S = 1.0
_reconcile_mark: dict[str, Any] = {"last": 0.0, "timer": None}
_reconcile_lock = threading.Lock()
_llama_main_pid = {"last": None}
# Startup router-mode probe of /v1/models (lifespan blocks on it).
_ROUTER_PROBE_TIMEOUT_S = 1.5
_UNIT_PID_TIMEOUT_S = 2.0

# /models/sse listener (router mode); feeds the llama_sse snapshot.
_llama_sse_listener: "Optional[llama_sse.LlamaSseListener]" = None
_llama_sse_thread: "Optional[threading.Thread]" = None
_llama_sse_session: "Optional[requests.Session]" = None

_HF_REPO_RE = re.compile(r'^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$')
_SVCCONFIG_WRAPPER = "/usr/local/sbin/llm-svcconfig-apply"
_LLAMA_LOG_IGNORE = (
    "GET /v1/models",
    "GET /metrics",
    "update_slots: all slots are idle",
)

# Download-console PTY geometry and the emit floor for progress frames.
_DL_PTY_ROWS, _DL_PTY_COLS = 32, 140
_DL_FRAME_INTERVAL_S = 1.0
# Progress-bar shaped line: "NN%|", tqdm block glyphs, or "| <size>B" — multi-
# bar redraws arrive \n-separated (cursor-up codes stripped), not just \r.
_DL_FRAME_RE = re.compile(r"\d+%\||[▏▎▍▌▋▊▉█]|\|\s*\d+(?:\.\d+)?\s*[KMGT]?i?B\b")

_dl_queue: "_queue_lib.Queue[dict[str, Any]]" = _queue_lib.Queue(maxsize=2000)
_dl_lock = threading.Lock()
_dl_active = False
_dl_proc: "Optional[subprocess.Popen]" = None
_dl_cancelled = False

_log_state = _shared.LogStream()

_LLAMA_VALUE_FLAGS = {
    "--threads", "--timeout", "--log-file", "--sleep-idle-seconds",
    "--host", "--port", "--parallel", "--models-max",
    "--models-preset", "--model",
    "--api-key", "--keep", "--ctx-size", "--batch-size",
    "--gpu-layers", "--tensor-parallel", "-t", "-c", "-ngl",
    "--mmap", "--no-mmap", "--load-mode", "-lm", "--log-disable", "--cont-batch",
    "--embedding", "--no-display", "--simple-io",
    "--chat-template", "--cors-origins", "--tools",
}

_build_queue: "_queue_lib.Queue[dict[str, Any]]" = _queue_lib.Queue(maxsize=4000)
_build_lock = threading.Lock()
_build_running = False

_bench_replay = BenchReplayBuffer(maxlen=5000)
_bench_cond = threading.Condition()
_bench_lock = threading.Lock()
_bench_active = False
_bench_proc: "Optional[subprocess.Popen]" = None
_bench_pgid: "Optional[int]" = None
_bench_cancel_event = threading.Event()
_BENCH_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

_autotune_replay = BenchReplayBuffer(maxlen=5000, keep_types=AUTOTUNE_KEEP_TYPES)
_autotune_cond = threading.Condition()
_autotune_lock = threading.Lock()
_autotune_active = False
_autotune_quality = False
_autotune_run_id = ""
_autotune_proc: "Optional[subprocess.Popen]" = None
_autotune_pgid: "Optional[int]" = None
_autotune_aux_proc: "Optional[subprocess.Popen]" = None
_autotune_aux_pgid: "Optional[int]" = None
_autotune_cancel_event = threading.Event()

def shutdown_children() -> None:
    """SIGTERM (then SIGKILL) any tracked bench/autotune process group so an
    agent restart doesn't orphan children holding VRAM or the server port."""
    _bench_cancel_event.set()
    _autotune_cancel_event.set()
    for what, proc, pgid in (("bench", _bench_proc, _bench_pgid),
                             ("autotune", _autotune_proc, _autotune_pgid),
                             ("autotune-aux", _autotune_aux_proc, _autotune_aux_pgid)):
        if proc is None or proc.poll() is not None:
            continue
        try:
            if pgid is not None:
                try:
                    os.killpg(pgid, signal.SIGTERM)
                except ProcessLookupError:
                    continue
            else:
                proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                if pgid is not None:
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    proc.kill()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    log.warning("shutdown: %s process %s survived SIGKILL", what, proc.pid)
                    continue
            log.info("shutdown: terminated %s process group (pid %s)", what, proc.pid)
        except Exception as e:
            log.warning("shutdown: %s terminate failed: %s", what, e)


_AT_NCTX_RE = re.compile(r"n_ctx_seq\s*\(\s*(\d+)\s*\)")
_AT_NCTX_FALLBACK_RE = re.compile(r"\bn_ctx\b\s*=\s*(\d+)")
_AT_MEM_RE = re.compile(
    r"common_memory_breakdown_print:\s*\|\s*-\s*(?P<label>[^|]*?)\|\s*(?P<total>\d+)\s*=\s*(?P<free>\d+)\s*\+"
)
_AT_GPU_HINT_RE = re.compile(r"(?i)vulkan|rocm|cuda|hip|metal")
_AT_MODEL_LOADED_RE = re.compile(r"(?:^|\s)(?:\w+\s*:\s*)?model loaded\b", re.IGNORECASE)
_AT_BUILD_RE = re.compile(r"\bbuild:?\s*(\d+)\s*\(([0-9a-fA-F]{6,})\)")
# Model facts come from print_info lines plus the loader's NextN key-value line.
_AT_FACT_LINE = ("print_info:", "nextn_predict_layers")
# The alloc alternative allows only a size/unit run between "alloc…" and "failed".
_AT_OOM_RE = re.compile(
    r"out of memory|failed to allocate|cudaMalloc failed|OutOfDeviceMemory|not enough (?:memory|space)"
    r"|alloc\w*\s+(?:\d[\w.]*\s+(?:\w+\s+){0,4})?failed", re.IGNORECASE)
_AT_MEM_TOTAL_SANE_MAX = 200_000


# ── Moved helpers + routes (verbatim from llm-systems-agent.py with ctx-routing) ──

def llama_get_state() -> str:
    """Legacy binary projection of the reconciled llama residency."""
    return residency.legacy_state(residency.provider_subset(_require_ctx().state.get("residency"), "llama"))


def _llama_metric_val(line: str) -> "float | None":
    # Prometheus emits +Inf/NaN for some rates; treat non-finite as no value.
    try:
        v = float(line.split()[-1])
        return v if math.isfinite(v) else None
    except Exception:
        return None


def llama_api_port(url: "str | None") -> "int | None":
    """TCP port of a llama API base URL, or None when unparseable."""
    from urllib.parse import urlsplit
    try:
        return urlsplit(str(url or "")).port
    except ValueError:
        return None


def residency_inputs() -> "tuple[list[dict[str, Any]], str]":
    """(model entries, server state) from the last /v1/models probe."""
    return list(_residency_inputs["models"]), str(_residency_inputs["server"])


def set_reconcile_hook(fn: "Optional[Callable[[], None]]") -> None:
    global _reconcile_hook
    _reconcile_hook = fn


def reconcile_now() -> None:
    """Ask the collector for an early tick; calls inside the window coalesce into one deferred tick."""
    global _llama_info_last_poll
    with _reconcile_lock:
        now = time.monotonic()
        wait = _RECONCILE_WINDOW_S - (now - _reconcile_mark["last"])
        if wait > 0:
            if _reconcile_mark["timer"] is None:
                t = threading.Timer(wait, _reconcile_deferred)
                t.daemon = True
                _reconcile_mark["timer"] = t
                t.start()
            return
        _reconcile_mark["last"] = now
    _llama_info_last_poll = 0.0
    if _reconcile_hook is not None:
        with best_effort("reconcile_now hook", log=log):
            _reconcile_hook()


def _reconcile_deferred() -> None:
    with _reconcile_lock:
        _reconcile_mark["timer"] = None
    reconcile_now()


_llama_server_args = {"pid": None, "args": None}


def _llama_server_cmdline(pid: "Optional[int]") -> "Optional[str]":
    """Joined command line of the llama-server process (by unit PID, else by name), cached per PID."""
    if pid == _llama_server_args["pid"] and _llama_server_args["args"] is not None:
        return _llama_server_args["args"]
    args = None
    try:
        import psutil  # type: ignore
        procs = [psutil.Process(pid)] if pid else psutil.process_iter(attrs=["name", "cmdline"])
        for p in procs:
            cmd = p.cmdline() if pid else list((p.info or {}).get("cmdline") or [])
            if pid or any("llama-server" in str(c) for c in cmd[:1]):
                args = " ".join(run_conditions.redact_args(cmd)) or None
                break
    except Exception:
        args = None
    _llama_server_args.update({"pid": pid, "args": args})
    return args


def _llama_unit_main_pid() -> "Optional[int]":
    """MainPID of the llama unit via systemctl show; None when unknown or not on Linux."""
    cfg = _require_ctx().config
    if getattr(cfg, "AGENT_OS", "linux") != "linux":
        return None
    try:
        r = subprocess.run(["systemctl", "show", cfg.LLAMA_SYSTEMD_UNIT, "-p", "MainPID"],
                           capture_output=True, text=True, timeout=_UNIT_PID_TIMEOUT_S)
        val = (r.stdout or "").strip().split("=", 1)[-1]
        return int(val) if val.isdigit() else None
    except Exception:
        return None


def power_snapshot(fresh: bool = False) -> dict:
    """Arbiter snapshot plus the legacy perf keys the tools UI reads."""
    snap = power_arbiter.get().snapshot()
    if snap.get("governor") is None:
        try:
            from collectors.system import read_cpu_governor  # type: ignore
            snap["governor"] = read_cpu_governor(fresh=fresh)
        except Exception as e:
            log.debug("power: cpu governor unreadable: %s", e)
    return snap


def _perf_job_set(phase: str, put, holder: str = "") -> None:
    """Take (awake) or drop (sleep) this holder's job hold on the power arbiter; emits a perf_mode event."""
    cfg = _require_ctx().config
    unit = cfg.PERF_TARGET_AWAKE if phase == "awake" else cfg.PERF_TARGET_SLEEP
    arb = power_arbiter.get()
    ev: dict[str, Any] = {"type": "perf_mode", "phase": phase, "mode": unit, "unit": unit,
                          "enabled": arb.mode != "disabled", "owner": "job"}
    if arb.mode == "disabled":
        ev.update({"ok": False, "rc": None, "skipped": True, "outcome": "skipped",
                   "error": "perf controller disabled on this agent (PERF_CONTROLLER_ENABLED)",
                   "governor": power_snapshot()["governor"]})
        put(ev)
        return
    if phase == "awake":
        res = arb.request("performance", "job", holder=holder or None)
        ok = res["outcome"] in ("verified", "applied_unverifiable", "deferred")
        ev.update({"ok": ok, "rc": 0 if ok else 1, "skipped": res["outcome"] == "skipped",
                   "outcome": res["outcome"], "error": res.get("error"), "governor": res.get("governor")})
    else:
        arb.release("job", holder=holder or None)
        ev.update({"ok": True, "rc": 0, "skipped": False, "outcome": "released",
                   "error": None, "governor": power_snapshot(fresh=True)["governor"]})
    put(ev)


def _apply_counter_window(llama: dict[str, Any], model_id: "str | None", now: float,
                          metrics_text: "str | None") -> None:
    """Raw cache/speculative counters plus windowed derived blocks; text None = poll skipped."""
    if metrics_text is not None:
        _llama_counters.observe(model_id, now, llama_counters.parse_counters(metrics_text))
    polled = metrics_text is not None
    raw = _llama_counters.latest() if _llama_counters.model == model_id else {}
    for key, name in (("prompt_cached", "prompt_tokens_cached_total"),
                      ("spec_drafted", "spec_draft_tokens_total"),
                      ("spec_accepted", "spec_accepted_tokens_total"),
                      ("spec_drafts", "spec_drafts_total")):
        llama[name] = raw.get(key)
    if not raw:
        llama["cache_reuse"] = llama["spec_accept"] = None
        return
    llama["cache_reuse"] = _llama_counters.cache_reuse(now, polled=polled)
    llama["spec_accept"] = _llama_counters.spec_accept(now, polled=polled)


def collect_llama_for_metrics() -> dict[str, Any]:
    """Agent-side rich llama snapshot; skips /metrics + /slots when sleeping or token-idle."""
    if not _require_ctx().config.LLAMA_ENABLED:
        return {}

    global _llama_info_cache, _llama_info_last_poll
    global _llama_info_last_active_ts, _llama_info_last_tokens_total
    global _llama_info_idle_logged, _llama_build_last

    now = time.time()
    interval = max(2.0, _require_ctx().config.POLL_INTERVAL_S)

    if now - _llama_info_last_poll < interval:
        return dict(_llama_info_cache) if _llama_info_cache else {}
    _llama_info_last_poll = now

    pid = _llama_unit_main_pid()
    if pid != _llama_main_pid["last"]:
        if _llama_main_pid["last"] is not None:
            log.info("llama unit MainPID %s -> %s; re-probing", _llama_main_pid["last"], pid)
            _llama_loaded["last"] = None
            _llama_counters.reset(now)
        _llama_main_pid["last"] = pid

    api_base = _llama_effective_api_url().rstrip("/")

    llama: dict[str, Any] = {
        "state": "unknown",
        "port": llama_api_port(api_base),
        "server_args": run_conditions.redact_cmd(_llama_server_cmdline(pid)),
        "model": None,
        "sleeping": False,
        "tokens_per_second": None,
        "prompt_tokens_per_second": None,
        "total_tokens_generated": None,
        "total_tokens_prompted": None,
        "requests_processing": None,
        "requests_deferred": None,
        "active_slots": None,
        "n_decode_total": None,
        "n_busy_slots_per_decode": None,
        "n_tokens_max": None,
        "kv_cache_usage_ratio": None,
        "kv_cache_tokens": None,
        "n_remain": None,
        "sse_status": None,
        "sse_connected": False,
        "download_progress": None,
        "chat_template": None,
        "chat_template_len": None,
        "modalities": None,
        "total_slots": None,
        "is_sleeping": None,
        "n_ctx": None,
        "prompt_tokens_cached_total": None,
        "spec_draft_tokens_total": None,
        "spec_accepted_tokens_total": None,
        "spec_drafts_total": None,
        "cache_reuse": None,
        "spec_accept": None,
    }

    sse_snap = dict(_require_ctx().state.get("llama_sse") or {})
    if sse_snap:
        llama["sse_status"] = sse_snap.get("status")
        llama["download_progress"] = sse_snap.get("download_progress")
    llama["sse_connected"] = bool(_llama_sse_listener and _llama_sse_listener.connected)

    loaded_id: "str | None" = None
    model_api_sleeping = False
    props_by_id: dict[str, dict[str, Any]] = {}
    props_sleeping: dict[str, Optional[bool]] = {}

    # /v1/models is safe in all states; doesn't reset llama-server's sleep timer.
    try:
        resp = requests.get(f"{api_base}/v1/models", timeout=2)
        if resp.ok:
            models = (resp.json() or {}).get("data", []) or []
            loaded_ids = [m.get("id") for m in models
                          if isinstance(m.get("status"), dict) and m["status"].get("value") == "loaded"]
            if not any(isinstance(m.get("status"), dict) for m in models):
                loaded_ids = [m.get("id") for m in models if m.get("id")]
            for mid in loaded_ids:
                try:
                    presp = requests.get(f"{api_base}/props", timeout=2,
                                         headers={"Authorization": "Bearer no-key"},
                                         params={"model": mid, "autoload": "0"})
                    if presp.ok:
                        props = presp.json() or {}
                        if isinstance(props, dict):
                            props_by_id[mid] = props
                            props_sleeping[mid] = props.get("is_sleeping") if isinstance(props.get("is_sleeping"), bool) else None
                except Exception as e:
                    log.debug("llama /props(%s): %s", mid, e)
            entries = residency.llama_models_from_api(models, props_sleeping, now)
            _residency_inputs.update({"models": entries, "server": "up", "ts": now})
            resident = [e for e in entries if e["status"] in ("loaded", "sleeping", "loading")]
            first = next((e for e in entries if e["status"] == "loaded"), None) or (resident[0] if resident else None)
            loaded_id = first["model_id"] if first else None
            model_api_sleeping = bool(first and first["status"] == "sleeping")
            if loaded_id:
                llama["model"] = loaded_id
                if _llama_loaded["last"] != loaded_id:
                    log.info("llama model: %s → %s%s",
                             _llama_loaded["last"] or "(none)",
                             loaded_id,
                             " (sleeping)" if model_api_sleeping else "")
                _llama_loaded["last"] = loaded_id
            else:
                if _llama_loaded["last"] is not None:
                    log.info("llama model unloaded: %s", _llama_loaded["last"])
                    _llama_info_last_tokens_total = None
                    _llama_info_last_active_ts = now
                _llama_loaded["last"] = None
                if models:
                    llama["model"] = (models[0].get("id") or "") + " (unloaded)"
        elif resp.status_code == 503:
            # Single-model build answering 503 while its model loads: up + loading.
            last = _llama_loaded["last"]
            _residency_inputs.update({"models": [residency.model_entry("llama", last or "loading", "loading", now)],
                                      "server": "up", "ts": now})
            llama["model"] = f"{last} (loading)" if last else "(loading)"
        else:
            _residency_inputs.update({"models": [], "server": "unknown", "ts": now})
    except Exception as e:
        if _residency_inputs.get("server") != "down":
            log.warning("llama /v1/models unreachable: %s", e)
        _residency_inputs.update({"models": [], "server": "down", "ts": now})
        _llama_loaded["last"] = None
        llama_redetect_tick()
        llama["state"] = "unknown"
        _llama_info_cache = llama
        return dict(llama)

    # Fields from the reported model's own /props, probed above with autoload=0.
    props_cur = props_by_id.get(loaded_id or "") or {}
    if props_cur:
        tmpl = props_cur.get("chat_template")
        if isinstance(tmpl, str) and tmpl:
            llama["chat_template"] = tmpl[:_LLAMA_CHAT_TEMPLATE_MAX_CHARS]
            llama["chat_template_len"] = len(tmpl)
        mods = props_cur.get("modalities")
        if isinstance(mods, dict):
            llama["modalities"] = {k: bool(v) for k, v in mods.items()}
        n_slots = props_cur.get("total_slots")
        if isinstance(n_slots, int):
            llama["total_slots"] = n_slots
        dgs = props_cur.get("default_generation_settings") or {}
        n_ctx = dgs.get("n_ctx")
        if isinstance(n_ctx, (int, float)):
            llama["n_ctx"] = int(n_ctx)
        if isinstance(props_cur.get("is_sleeping"), bool):
            llama["is_sleeping"] = props_cur["is_sleeping"]
            if props_cur["is_sleeping"]:
                llama["sleeping"] = True
        bi = props_cur.get("build_info")
        if isinstance(bi, str) and bi.strip():
            _llama_build_last = bi.strip()[:64]

    if _llama_build_last:
        llama["build"] = _llama_build_last
    if _build_return:
        llama["build_run"] = _build_return.get("owner") or "live"

    # /metrics + /slots reset llama-server's sleep timer; skip while sleeping.
    if model_api_sleeping or llama.get("is_sleeping") is True:
        llama["sleeping"] = True
        if llama["model"] is None and _llama_loaded["last"]:
            llama["model"] = f"{_llama_loaded['last']} (sleeping)"
        # Emit 0 for rates so charts stay continuous; leave cumulative counters None.
        for k in (
            "tokens_per_second", "prompt_tokens_per_second",
            "requests_processing", "requests_deferred", "active_slots",
            "n_busy_slots_per_decode", "kv_cache_usage_ratio",
            "kv_cache_tokens", "n_remain",
        ):
            if llama.get(k) is None:
                llama[k] = 0
        _llama_info_cache = llama
        return dict(llama)

    if _llama_info_cache.get("sleeping"):
        _llama_info_last_active_ts = now

    # Awake when /props says so, or when it answered without the key at all (pre-sleep build).
    # A failed /props leaves the id out of props_by_id and skips both probes.
    known_awake = bool(loaded_id) and (
        props_sleeping.get(loaded_id) is False
        or (loaded_id in props_by_id and "is_sleeping" not in props_by_id[loaded_id]))
    if known_awake:
        idle_secs = now - _llama_info_last_active_ts
        if idle_secs < _LLAMA_METRICS_IDLE_THRESHOLD_S:
            try:
                resp = requests.get(
                    f"{api_base}/metrics",
                    timeout=2,
                    headers={"Authorization": "Bearer no-key"},
                    params={"model": loaded_id, "autoload": "0"},
                )
                if resp.ok:
                    if _llama_info_idle_logged:
                        log.info("llama /metrics polling resumed — token activity detected")
                        _llama_info_idle_logged = False
                    for line in resp.text.splitlines():
                        if line.startswith("#"):
                            continue
                        if line.startswith("llamacpp:predicted_tokens_seconds"):
                            llama["tokens_per_second"] = _llama_metric_val(line)
                        elif line.startswith("llamacpp:prompt_tokens_seconds"):
                            llama["prompt_tokens_per_second"] = _llama_metric_val(line)
                        elif line.startswith("llamacpp:tokens_predicted_total"):
                            v = _llama_metric_val(line)
                            new_total = int(v) if v is not None else None
                            llama["total_tokens_generated"] = new_total
                            if new_total is not None:
                                if (_llama_info_last_tokens_total is None
                                        or new_total > _llama_info_last_tokens_total):
                                    _llama_info_last_active_ts = now
                                    _llama_info_last_tokens_total = new_total
                                elif _llama_info_last_tokens_total - new_total > 1000:
                                    log.info(
                                        "llama.cpp token counter reset detected — resuming /metrics"
                                    )
                                    _llama_info_last_tokens_total = new_total
                                    _llama_info_last_active_ts = now
                                else:
                                    _llama_info_last_tokens_total = new_total
                        elif line.startswith("llamacpp:prompt_tokens_total"):
                            v = _llama_metric_val(line)
                            llama["total_tokens_prompted"] = int(v) if v is not None else None
                        elif line.startswith("llamacpp:requests_processing "):
                            v = _llama_metric_val(line)
                            llama["requests_processing"] = int(v) if v is not None else None
                            llama["active_slots"] = int(v) if v is not None else None
                            if v and int(v) > 0:
                                _llama_info_last_active_ts = now
                        elif line.startswith("llamacpp:requests_deferred"):
                            v = _llama_metric_val(line)
                            llama["requests_deferred"] = int(v) if v is not None else None
                        elif line.startswith("llamacpp:n_decode_total"):
                            v = _llama_metric_val(line)
                            llama["n_decode_total"] = int(v) if v is not None else None
                        elif line.startswith("llamacpp:n_busy_slots_per_decode"):
                            llama["n_busy_slots_per_decode"] = _llama_metric_val(line)
                        elif line.startswith("llamacpp:n_tokens_max"):
                            v = _llama_metric_val(line)
                            llama["n_tokens_max"] = int(v) if v is not None else None
                        elif line.startswith("llamacpp:kv_cache_usage_ratio"):
                            llama["kv_cache_usage_ratio"] = _llama_metric_val(line)
                        elif line.startswith("llamacpp:kv_cache_tokens"):
                            v = _llama_metric_val(line)
                            llama["kv_cache_tokens"] = int(v) if v is not None else None
                    _apply_counter_window(llama, loaded_id, now, resp.text)
            except Exception as e:
                log.debug("llama /metrics: %s", e)
        else:
            if _llama_info_cache:
                for k in _llama_info_cache:
                    if llama.get(k) is None:
                        llama[k] = _llama_info_cache.get(k)
            _apply_counter_window(llama, loaded_id, now, None)
            if not _llama_info_idle_logged:
                log.info(
                    "llama /metrics polling paused — no token activity for %.0fs (threshold %ds)",
                    idle_secs, _LLAMA_METRICS_IDLE_THRESHOLD_S,
                )
                _llama_info_idle_logged = True
            # Busy GPU implies inference; resume /metrics polling.
            gpu_util = (collect_gpu() or {}).get("gpu_util_percent")
            if gpu_util is not None and gpu_util > 10:
                log.info(
                    "GPU %.0f%% during llama idle — resuming /metrics polling",
                    gpu_util,
                )
                _llama_info_last_active_ts = now
                _llama_info_idle_logged = False

    if known_awake and (now - _llama_info_last_active_ts) < _LLAMA_METRICS_IDLE_THRESHOLD_S:
        try:
            slots_resp = requests.get(
                f"{api_base}/slots",
                timeout=2,
                headers={"Authorization": "Bearer no-key"},
                params={"model": loaded_id, "autoload": "0"},
            )
            if slots_resp.ok:
                slots_data = slots_resp.json() or []
                if slots_data:
                    n_ctx_slot = slots_data[0].get("n_ctx")
                    if n_ctx_slot and llama.get("n_tokens_max") is not None:
                        if llama["kv_cache_tokens"] is None:
                            llama["kv_cache_tokens"] = llama["n_tokens_max"]
                        if llama["kv_cache_usage_ratio"] is None and n_ctx_slot:
                            llama["kv_cache_usage_ratio"] = llama["kv_cache_tokens"] / n_ctx_slot
                    total_remain: "int | None" = None
                    for s in slots_data:
                        nt = s.get("next_token")
                        if isinstance(nt, list) and nt:
                            r = nt[0].get("n_remain")
                        elif isinstance(nt, dict):
                            r = nt.get("n_remain")
                        else:
                            r = None
                        if r is not None:
                            total_remain = (total_remain or 0) + r
                    llama["n_remain"] = total_remain
        except Exception as e:
            log.debug("llama /slots: %s", e)

    llama["build_method"] = getattr(_require_ctx().config, "LLAMA_BUILD_METHOD", "") or "custom_script"
    _llama_info_cache = llama
    return dict(llama)


# ---------------------------------------------------------------------------
# /models/sse push-state consumer (router mode).
# ---------------------------------------------------------------------------

def _llama_router_mode() -> bool:
    """Router mode from live /v1/models status objects; unit-file flags as fallback.

    Only a non-empty model list decides; an empty one is not evidence either way.
    """
    try:
        r = requests.get(f"{_llama_effective_api_url().rstrip('/')}/v1/models",
                         timeout=_ROUTER_PROBE_TIMEOUT_S)
        models = ((r.json() or {}).get("data") or []) if r.ok else []
        if models:
            return llama_sse.router_mode_from_models(models)
        log.debug("router-mode detect: /v1/models listed nothing; using unit file")
    except Exception as e:
        log.debug("router-mode detect: /v1/models unreachable (%s); using unit file", e)
    return _llama_router_mode_from_unit_file()


def _llama_router_mode_from_unit_file() -> bool:
    """True when the llama systemd unit launches in multi-model router mode."""
    info = llama_unit_info()
    if info["exec_start"]:
        return llama_sse.router_mode_from_flags(llama_sse.parse_exec_flags(info["exec_start"]))
    svc_path = _llama_svc_file_path()
    if not svc_path:
        log.debug("router-mode detect: no systemd unit; SSE off")
        return False
    try:
        content = Path(svc_path).read_text()
    except FileNotFoundError:
        log.debug("router-mode detect: service file absent; SSE off")
        return False
    except OSError as e:
        log.warning("router-mode detect: cannot read service file (%s); SSE off", e)
        return False
    for line in content.splitlines():
        s = line.strip()
        if s.startswith("ExecStart="):
            flags = llama_sse.parse_exec_flags(s[len("ExecStart="):].strip())
            return llama_sse.router_mode_from_flags(flags)
    return False


def _llama_sse_update_snapshot(**fields: Any) -> None:
    ctx = _require_ctx()
    with ctx.runtime_lock:
        snap = dict(ctx.state.get("llama_sse") or {})
        snap.update(fields)
        snap["connected"] = True
        snap["ts"] = ctx.now_iso()
        ctx.state["llama_sse"] = snap


def _llama_sse_apply_status(data: dict[str, Any]) -> None:
    """Fold one status event into the snapshot and residency, then trigger a reconcile."""
    status = llama_sse.status_value(data)
    model_id = llama_sse.model_id(data)
    ctx = _require_ctx()
    with ctx.runtime_lock:
        snap = dict(ctx.state.get("llama_sse") or {})
        snap.update({"status": (status or "").lower() or None, "model": model_id,
                     "connected": True, "ts": ctx.now_iso()})
        ctx.state["llama_sse"] = snap
        if model_id:
            ctx.state["residency"] = residency.apply_sse_delta(
                ctx.state.get("residency"), model_id, (status or "").lower(), time.time())
    log.info("llama /models/sse: %s -> %s", model_id, status)
    reconcile_now()


def _llama_sse_on_event(sse_event: str, data: dict[str, Any]) -> None:
    kind = llama_sse.event_kind(sse_event, data)
    if kind in ("status_change", "model_status"):
        _llama_sse_apply_status(data)
    elif kind in ("models_reload", "model_remove"):
        reconcile_now()
    elif kind == "download_progress":
        _llama_sse_update_snapshot(download_progress=llama_sse.progress_value(data))
    elif kind in ("download_finished", "download_failed"):
        _llama_sse_update_snapshot(download_progress=None)


def _llama_sse_on_disconnect() -> None:
    """Mark the SSE snapshot disconnected; residency stays collector-owned."""
    ctx = _require_ctx()
    with ctx.runtime_lock:
        snap = dict(ctx.state.get("llama_sse") or {})
        if snap:
            snap["connected"] = False
            ctx.state["llama_sse"] = snap


def _maybe_start_sse_listener() -> None:
    """Start the router-mode /models/sse listener thread when enabled."""
    global _llama_sse_listener, _llama_sse_thread, _llama_sse_session
    ctx = _require_ctx()
    if not ctx.config.LLAMA_ENABLED:
        return
    mode = (getattr(ctx.config, "LLAMA_SSE_ENABLED", "auto") or "auto").lower()
    if mode == "off":
        log.info("llama /models/sse listener disabled by config")
        return
    if mode != "on" and not _llama_router_mode():
        log.info("llama /models/sse: single-model mode; SSE listener not started")
        return
    url = f"{_llama_effective_api_url().rstrip('/')}/models/sse"
    _llama_sse_session = requests.Session()
    sess = _llama_sse_session
    _llama_sse_listener = llama_sse.LlamaSseListener(
        connect=lambda: llama_sse.requests_sse_lines(url, session=sess),
        on_event=_llama_sse_on_event,
        should_stop=lambda: bool(ctx.state.get("restart_pending")),
        on_connect=reconcile_now,
        on_disconnect=_llama_sse_on_disconnect,
        logger=log,
    )
    _llama_sse_thread = threading.Thread(
        target=_llama_sse_listener.run, name="llama-models-sse", daemon=True)
    _llama_sse_thread.start()
    log.info("llama /models/sse listener started (router mode): %s", url)


def llama_state_endpoint(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    ctx = _require_ctx()
    ctx.check_bearer(authorization)
    if not ctx.config.LLAMA_ENABLED:
        raise HTTPException(status_code=503, detail="llama not enabled on this agent")
    power = power_snapshot()
    return {
        "state": llama_get_state(),
        "port": llama_api_port(_llama_effective_api_url()),
        "perf_controller_enabled": ctx.config.PERF_CONTROLLER_ENABLED,
        "perf": power,
        "power": power,
        "residency": residency.provider_subset(ctx.state.get("residency"), "llama"),
        "host_residency": ctx.state.get("residency"),
        "last_transition": power.get("last_switch"),
        "perf_last_transition": power.get("last_switch"),
        "sse_connected": bool(_llama_sse_listener and _llama_sse_listener.connected),
        "sse": ctx.state.get("llama_sse"),
    }


def _llama_check_enabled() -> None:
    """Raise 503 when LLAMA isn't enabled."""
    if not _require_ctx().config.LLAMA_ENABLED:
        raise HTTPException(status_code=503, detail="llama not enabled on this agent")


def _llama_log_should_keep(line: str) -> bool:
    return not any(p in line for p in _LLAMA_LOG_IGNORE)


def _hf_repo_valid(repo: str) -> bool:
    return bool(_HF_REPO_RE.match(repo or ""))


def _hf_cache_root() -> Path:
    """~/.cache/huggingface/hub for AGENT_USER (not euid); falls back to Path.home()."""
    if _require_ctx().config.AGENT_USER:
        try:
            home = pwd.getpwnam(_require_ctx().config.AGENT_USER).pw_dir
            return Path(home) / ".cache" / "huggingface" / "hub"
        except KeyError:
            log.debug("HF cache: AGENT_USER %r not in passwd db; using current home", _require_ctx().config.AGENT_USER)
    return Path.home() / ".cache" / "huggingface" / "hub"


def _list_cache_ggufs(root: Path) -> list[dict]:
    """Every .gguf under <root>/models--*/snapshots/*, mmproj projectors excluded."""
    rows: list[dict] = []
    if not root.is_dir():
        return rows
    for repo_dir in root.glob("models--*"):
        repo = repo_dir.name[len("models--"):].replace("--", "/", 1)
        snaps = repo_dir / "snapshots"
        if not snaps.is_dir():
            continue
        for snap in snaps.iterdir():
            if not snap.is_dir():
                continue
            for p in snap.iterdir():
                if p.suffix != ".gguf" or p.name.lower().startswith("mmproj-"):
                    continue
                try:
                    size = p.stat().st_size
                except OSError:
                    size = 0
                rows.append({"repo": repo, "file": p.name, "path": str(p), "size": size})
    rows.sort(key=lambda r: (r["repo"], r["file"]))
    return rows


def quant_upper(model_id: str) -> str:
    """Upper-cases the text after the last colon; an id without a colon is unchanged."""
    head, sep, tail = model_id.rpartition(":")
    return f"{head}:{tail.upper()}" if sep else model_id


def _llama_cache_root() -> "Optional[Path]":
    """llama.cpp flat cache: config dir, else the unit's LLAMA_CACHE, else ~/.cache/llama.cpp of the unit user."""
    cfg_dir = (getattr(_require_ctx().config, "LLAMA_CACHE_DIR", "") or "").strip()
    if cfg_dir:
        return Path(cfg_dir)
    info = llama_unit_info()
    env_dir = ((info.get("environment") or {}).get("LLAMA_CACHE") or "").strip()
    if env_dir:
        return Path(env_dir)
    user = info.get("unit_user") or getattr(_require_ctx().config, "AGENT_USER", "")
    if user:
        try:
            cand = Path(pwd.getpwnam(user).pw_dir) / ".cache" / "llama.cpp"
        except KeyError:
            return None
        if cand.is_dir():
            return cand
    return None


def _llama_cache_row(p: Path, repo: str, file: str, source: str) -> dict:
    try:
        size = p.stat().st_size
    except OSError:
        size = 0
    return {"repo": repo, "file": file, "path": str(p), "size": size, "source": source}


_FLAT_URL_RE = re.compile(r"^https://huggingface\.co/([^/]+/[^/]+)/resolve/[^/]+/([^/]+\.gguf)$")


def _list_llama_cache_ggufs(root: Path) -> list[dict]:
    """Flat-layout .gguf files under root; the sidecar <file>.gguf.json url names repo and file."""
    rows: list[dict] = []
    if not root.is_dir():
        return rows
    for p in root.glob("*.gguf"):
        if p.name.lower().startswith("mmproj-"):
            continue
        repo, file = "", p.name
        try:
            man = json.loads(p.with_name(p.name + ".json").read_text())
            m = _FLAT_URL_RE.match(str(man.get("url") or "")) if isinstance(man, dict) else None
            if m:
                repo, file = m.group(1), m.group(2)
        except (OSError, ValueError):
            pass  # no readable sidecar: row keeps the bare file name
        rows.append(_llama_cache_row(p, repo, file, "llama-cache"))
    rows.sort(key=lambda r: (r["repo"], r["file"]))
    return rows


def _list_models_dir_ggufs(root: Path) -> list[dict]:
    """Every .gguf under a --models-dir folder, projectors excluded."""
    rows: list[dict] = []
    if not root.is_dir():
        return rows
    for p in root.rglob("*.gguf"):
        if p.name.lower().startswith("mmproj-"):
            continue
        rows.append(_llama_cache_row(p, "", p.name, "models-dir"))
    rows.sort(key=lambda r: r["path"])
    return rows


def _hf_cache_rows() -> list[dict]:
    return [dict(r, source="hf-hub") for r in _list_cache_ggufs(_hf_cache_root())]


def _models_dir_root(block: "Optional[dict]" = None) -> "Optional[Path]":
    d = (getattr(_require_ctx().config, "LLAMA_MODELS_DIR", "") or "").strip()
    if not d:
        d = (block if block is not None else llama_mode_block()).get("models_dir") or ""
    return Path(d) if d else None


_CACHED_MODELS_TTL_S = 15.0
_MODELS_DIR_TTL_S = 300.0
_cached_models_memo: dict[str, Any] = {"ts": 0.0, "key": None, "rows": []}
_models_dir_memo: dict[str, Any] = {"ts": 0.0, "key": None, "rows": [], "gen": 0}
_models_dir_lock = threading.Lock()


def _cached_models_invalidate() -> None:
    """Forces the next cached_models() call to rescan the disks."""
    _cached_models_memo.update(ts=0.0, key=None, rows=[])
    with _models_dir_lock:
        _models_dir_memo.update(ts=0.0, key=None, rows=[], gen=_models_dir_memo["gen"] + 1)


def _models_dir_signature(root: Path) -> tuple:
    """Path and mtime of the folder and every subfolder under it; files are listed, not read."""
    sig = []
    for dirpath, _dirs, _files in os.walk(root):
        try:
            sig.append((dirpath, os.stat(dirpath).st_mtime_ns))
        except OSError:
            sig.append((dirpath, None))
    return tuple(sorted(sig))


def _models_dir_rows(root: Path) -> list[dict]:
    """_list_models_dir_ggufs, reused for up to _MODELS_DIR_TTL_S while no folder under root changed."""
    memo = _models_dir_memo
    gen = memo["gen"]
    key = (str(root), _models_dir_signature(root))
    now = time.monotonic()
    if memo["key"] == key and now - memo["ts"] < _MODELS_DIR_TTL_S:
        return list(memo["rows"])
    rows = _list_models_dir_ggufs(root)
    with _models_dir_lock:
        if memo["gen"] == gen:
            memo.update(ts=now, key=key, rows=list(rows))
    return rows


def cached_models(mode: "Optional[dict]" = None) -> list[dict]:
    """Hub, flat-cache and models-dir GGUFs keyed by (repo, file), hub first, each with a model_id."""
    block = mode if mode is not None else llama_mode_block()
    flat = _llama_cache_root()
    mdir = _models_dir_root(block)
    key = (str(_hf_cache_root()), str(mdir or ""), str(flat or ""))
    now = time.monotonic()
    memo = _cached_models_memo
    if memo["key"] == key and now - memo["ts"] < _CACHED_MODELS_TTL_S:
        rows = list(memo["rows"])
    else:
        rows = _hf_cache_rows()
        hub_files = {r["file"] for r in rows}
        if flat:
            rows += [r for r in _list_llama_cache_ggufs(flat) if r["repo"] or r["file"] not in hub_files]
        if mdir:
            rows += _models_dir_rows(mdir)
        memo.update(ts=now, key=key, rows=list(rows))
    deployable = block["mode"] == "router" and bool(block["presets_writable"]) and bool(block["managed"])
    seen: set = set()
    out: list[dict] = []
    for r in rows:
        key = (r["repo"], r["file"])
        if key in seen:
            continue
        seen.add(key)
        if r["repo"]:
            quant = _quant_from_path(r["file"]) or Path(r["file"]).stem
            mid = quant_upper(f"{r['repo']}:{quant}")
        else:
            mid = Path(r["file"]).stem
        out.append(dict(r, model_id=mid, deployable=deployable))
    return out


def _llama_read_ini() -> configparser.ConfigParser:
    cp = configparser.ConfigParser(default_section="__DEFAULTS__", interpolation=None)
    cp.optionxform = str
    cp.read(_llama_effective_presets_path())
    return cp


def _llama_ini_to_dict(cp: configparser.ConfigParser) -> dict[str, dict[str, str]]:
    return {s: dict(cp[s]) for s in cp.sections()}


def _llama_write_ini(sections: dict[str, dict[str, Any]]) -> None:
    cp = configparser.ConfigParser(default_section="__DEFAULTS__", interpolation=None)
    cp.optionxform = str
    for section, values in sections.items():
        cp.add_section(section)
        for k, v in values.items():
            # hf-repo is derived from the section name; never persist it.
            if k == "hf-repo":
                continue
            if v not in (None, ""):
                cp.set(section, k, str(v))
    with open(_llama_effective_presets_path(), "w") as f:
        cp.write(f)


def _locate_quant_files(model_id: str) -> "tuple[list[Path], Optional[str]]":
    """Resolve model_id -> its .gguf snapshot symlink(s) in the HF cache,
    validated against path traversal. Shared by delete + size lookup."""
    repo = None
    quant = None
    try:
        cp = _llama_read_ini()
        if cp.has_section(model_id):
            sec = cp[model_id]
            repo = sec.get("hf-repo") or sec.get("--hf-repo")
            quant = sec.get("hf-file") or sec.get("--hf-file")
    except Exception as e:
        log.warning("hf-cache lookup: read ini failed: %s", e, exc_info=True)

    if not repo and ":" in model_id and "/" in model_id:
        repo, quant = model_id.rsplit(":", 1)
    elif not repo:
        found = _models_dir_stem_matches(model_id)
        return (found, None) if found else ([], f"Could not derive repo from model_id={model_id!r}")
    # Cards saved from the editor keep the quant in the repo key: hf-repo = owner/repo:QUANT
    if repo and ":" in repo:
        repo, suffix = repo.rsplit(":", 1)
        quant = quant or suffix

    if not repo or not _hf_repo_valid(repo):
        return [], f"Repo missing or malformed: {repo!r}"
    if not quant:
        return [], "Quant identifier missing — refusing to wildcard-match the whole repo"
    # quant becomes a glob pattern under a snapshot dir; a single path component
    # only. Reject separators/parent refs so the pattern can't escape the cache.
    if "/" in quant or "\\" in quant or ".." in quant or "\x00" in quant:
        return [], f"Quant identifier rejected (path traversal): {quant!r}"

    cache_root = _hf_cache_root()
    repo_dir = cache_root / f"models--{repo.replace('/', '--')}"
    snapshots = repo_dir / "snapshots"

    # Case-insensitive: model_id's quant token (e.g. "Q4_K_M") doesn't always
    # match the on-disk filename's casing (some repos ship it lowercase).
    quant_lower = quant.lower()

    def _hit(name: str) -> bool:
        n = name.lower()
        if quant.endswith(".gguf"):
            return n == quant_lower
        return quant_lower in n and not n.startswith("mmproj-")

    matches: list[Path] = []
    if snapshots.is_dir():
        for snap in snapshots.iterdir():
            if snap.is_dir():
                matches.extend(sorted(p for p in snap.iterdir() if p.suffix == ".gguf" and _hit(p.name)))
    flat = None
    if not matches:
        try:
            flat = _llama_cache_root()
        except RuntimeError as e:
            log.debug("flat llama cache lookup skipped: %s", e)
    if flat:
        matches.extend(Path(r["path"]) for r in _list_llama_cache_ggufs(flat)
                       if r["repo"].lower() == repo.lower() and _hit(r["file"]))
    if not matches:
        if not snapshots.is_dir() and not flat:
            return [], f"Snapshots dir not found: {snapshots}"
        return [], f"No quant files matched {quant!r} under {snapshots}"
    return matches, None


def _models_dir_stem_matches(model_id: str) -> "list[Path]":
    """Files in the models dir whose stem is the model id."""
    mdir = _models_dir_root()
    return [Path(r["path"]) for r in _list_models_dir_ggufs(mdir) if Path(r["file"]).stem == model_id] if mdir else []


def _delete_quant_from_hf_cache(model_id: str) -> "tuple[list[str], Optional[str]]":
    """Unlink the specific quant's .gguf from the HF cache. Returns (deleted_paths, error_or_none)."""
    candidates, err = _locate_quant_files(model_id)
    if err:
        return [], err
    hub = _hf_cache_root().resolve()
    candidates = [c for c in candidates if hub in c.resolve().parents or hub in c.parents]
    if not candidates:
        return [], "No deletable files in the Hugging Face cache"

    deleted: list[str] = []
    for symlink in candidates:
        try:
            target = symlink.resolve() if symlink.is_symlink() else None
            symlink.unlink()
            deleted.append(str(symlink))
            if target and target.exists() and target.is_file():
                with best_effort("hf cache: unlink quant target", log=log):
                    target.unlink()
                    deleted.append(str(target))
        except Exception as e:
            _cached_models_invalidate()
            return deleted, f"Failed to unlink {symlink}: {e}"
    deleted += _remove_empty_hub_repos(hub, candidates)
    _cached_models_invalidate()
    return deleted, None


def _remove_empty_hub_repos(hub: Path, paths: list) -> list[str]:
    """Deletes each models--* folder of the given paths that holds no .gguf any more."""
    gone: list[str] = []
    for p in paths:
        repo_dir = next((a for a in [p, *p.parents] if a.parent == hub and a.name.startswith("models--")), None)
        if repo_dir is None or not repo_dir.is_dir():
            continue
        if any(repo_dir.rglob("*.gguf")):
            continue
        with best_effort("hf cache: remove empty repo folder", log=log):
            shutil.rmtree(repo_dir)
            gone.append(str(repo_dir))
    return gone


def _model_gguf_size_bytes(model_id: str) -> "Optional[int]":
    """On-disk bytes of model_id's .gguf file(s) in its newest snapshot; split parts are summed."""
    matches, err = _locate_quant_files(model_id)
    if err:
        return None
    per_snapshot: "dict[Path, dict[str, int]]" = {}
    for p in matches:
        try:
            target = p.resolve() if p.is_symlink() else p
            per_snapshot.setdefault(p.parent, {})[p.name] = target.stat().st_size
        except OSError:
            continue
    if not per_snapshot:
        return None
    chosen = _served_snapshot(per_snapshot)
    return sum(per_snapshot[chosen].values()) or None


def _served_snapshot(per_snapshot: "dict[Path, dict[str, int]]") -> Path:
    """The snapshot dir refs/main names, else the newest by mtime (dir name breaks ties)."""
    any_snap = next(iter(per_snapshot))
    try:
        ref = (any_snap.parent.parent / "refs" / "main").read_text(encoding="utf-8").strip()
    except OSError:
        ref = ""
    for d in per_snapshot:
        if ref and d.name == ref:
            return d

    def _key(d: Path) -> "tuple[float, str]":
        try:
            return (d.stat().st_mtime, d.name)
        except OSError:
            return (0.0, d.name)
    return max(per_snapshot, key=_key)


_NGL_RE = re.compile(r"(?<![\w-])(?:--n-gpu-layers|-ngl)[=\s]+(\d+)")


def _extract_gpu_layers(node, _depth: int = 0) -> "Optional[int]":
    """Best-effort --n-gpu-layers scan of a /v1/models entry's status.args
    or preset text (any nested string/list/dict) — None if absent."""
    if _depth > 4:
        return None
    if isinstance(node, str):
        m = _NGL_RE.search(node)
        return int(m.group(1)) if m else None
    if isinstance(node, list):
        joined = " ".join(str(x) for x in node if isinstance(x, (str, int, float)))
        found = _extract_gpu_layers(joined, _depth + 1)
        if found is not None:
            return found
        for item in node:
            found = _extract_gpu_layers(item, _depth + 1)
            if found is not None:
                return found
        return None
    if isinstance(node, dict):
        for v in node.values():
            found = _extract_gpu_layers(v, _depth + 1)
            if found is not None:
                return found
        return None
    return None


def _llama_fetch_model_entries() -> "dict[str, dict]":
    """id -> /v1/models entry (llama-swap router shape); {} on any failure —
    gpu_layers just comes back unknown for every model."""
    try:
        api = _llama_effective_api_url().rstrip("/")
        resp = requests.get(f"{api}/v1/models", timeout=5)
        data = (resp.json() or {}).get("data") or []
    except Exception as e:
        log.debug("gpu-layers lookup: /v1/models unreachable: %s", e)
        return {}
    return {e["id"]: e for e in data if isinstance(e, dict) and e.get("id")}


_model_sizes_cache: "dict[str, Any]" = {"mtime": None, "sizes": {}, "layers": {}}


def _llama_catalog_sweep() -> "tuple[dict[str, int], dict[str, Optional[int]]]":
    """(sizes_bytes, gpu_layers) for every config.ini model section, cached
    together until LLAMA_CONFIG_INI's mtime changes."""
    ini_path = _llama_effective_presets_path()
    try:
        mtime = os.path.getmtime(ini_path)
    except OSError:
        mtime = None
    if mtime is not None and _model_sizes_cache["mtime"] == mtime:
        return _model_sizes_cache["sizes"], _model_sizes_cache["layers"]

    entries = _llama_fetch_model_entries()
    sizes: dict[str, int] = {}
    layers: "dict[str, Optional[int]]" = {}
    for section in _llama_read_ini().sections():
        if section in ("*", "__DEFAULTS__"):
            continue
        size = _model_gguf_size_bytes(section)
        if size:
            sizes[section] = size
        layers[section] = _extract_gpu_layers(entries.get(section) or {})
    _model_sizes_cache["mtime"] = mtime
    _model_sizes_cache["sizes"] = sizes
    _model_sizes_cache["layers"] = layers
    return sizes, layers


def _llama_all_model_sizes() -> "dict[str, int]":
    """model_id -> gguf size bytes for every config.ini model section."""
    sizes, _layers = _llama_catalog_sweep()
    return sizes


def _llama_all_model_gpu_layers() -> "dict[str, Optional[int]]":
    """model_id -> --n-gpu-layers (None when absent/unknown)."""
    _sizes, layers = _llama_catalog_sweep()
    return layers


def _dl_put(msg: dict[str, Any]) -> None:
    """Bounded enqueue; drops oldest on overflow."""
    try:
        _dl_queue.put_nowait(msg)
    except _queue_lib.Full:
        try: _dl_queue.get_nowait()
        except _queue_lib.Empty: pass
        try: _dl_queue.put_nowait(msg)
        except _queue_lib.Full: pass


def _llama_run_command(cmd: list, stdin_input: "Optional[bytes]" = None,
                       dry_run: bool = False) -> None:
    """Streaming command runner; PTY for progress bars, pipe mode when stdin_input is needed."""
    global _dl_active, _dl_proc, _dl_cancelled
    _dl_cancelled = False
    try:
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        if dry_run:
            env["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"

        _dl_put({"type": "start", "cmd": " ".join(str(c) for c in cmd)})

        if stdin_input:
            env["FORCE_COLOR"] = "0"
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.PIPE,
                close_fds=True,
                env=env,
            )
            assert proc.stdin is not None and proc.stdout is not None
            _dl_proc = proc
            proc.stdin.write(stdin_input)
            proc.stdin.close()
            for raw in iter(proc.stdout.readline, b""):
                line = llama_install.strip_ansi(raw.decode("utf-8", errors="replace")).strip()
                if line:
                    _dl_put({"type": "line", "text": line})
            proc.wait()
        else:
            import fcntl
            import pty
            import select as _select
            import struct
            import termios

            env["TERM"] = "xterm-256color"
            env["COLUMNS"], env["LINES"] = str(_DL_PTY_COLS), str(_DL_PTY_ROWS)
            master_fd, slave_fd = pty.openpty()
            with best_effort("download: set pty winsize", log=log):
                fcntl.ioctl(slave_fd, termios.TIOCSWINSZ,
                            struct.pack("HHHH", _DL_PTY_ROWS, _DL_PTY_COLS, 0, 0))
            proc = None
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    stdin=subprocess.DEVNULL,
                    close_fds=True,
                    env=env,
                )
                _dl_proc = proc
                os.close(slave_fd)
                slave_fd = -1

                buf = ""
                last_line = ""
                frames: "dict[str, str]" = {}  # newest \r frame per bar, held by the throttle
                frame_ts = 0.0

                sent_frames: "dict[str, str]" = {}

                def _flush_frames() -> None:
                    # Emit held-back frames tagged progress=True so the console
                    # can update each bar's line in place; unchanged frames for
                    # a bar are not re-sent.
                    nonlocal last_line
                    for k, f in frames.items():
                        if f != last_line and sent_frames.get(k) != f:
                            _dl_put({"type": "line", "text": f, "progress": True})
                            last_line = f
                            sent_frames[k] = f
                    frames.clear()

                while True:
                    try:
                        r, _, _ = _select.select([master_fd], [], [], 0.5)
                        now = time.monotonic()
                        if frames and now - frame_ts >= _DL_FRAME_INTERVAL_S:
                            _flush_frames()
                            frame_ts = now
                        if not r:
                            if proc.poll() is not None:
                                break
                            continue
                        try:
                            data = os.read(master_fd, 2048)
                        except OSError:
                            break
                        if not data:
                            break
                        text = data.decode("utf-8", errors="replace")
                        text = llama_install.strip_ansi(text)
                        buf = (buf + text).replace("\r\n", "\n")
                        parts = re.split(r"([\r\n])", buf)
                        buf = parts[-1]
                        # Plain lines emit as-is; frame-shaped lines are keyed by
                        # bar prefix, flushed at most once per _DL_FRAME_INTERVAL_S.
                        for seg, sep in zip(parts[0::2], parts[1::2]):
                            line = seg.strip()
                            if not line or line == last_line:
                                continue
                            if sep == "\r" or _DL_FRAME_RE.search(line):
                                frames[line.split(":", 1)[0]] = line
                                if now - frame_ts >= _DL_FRAME_INTERVAL_S:
                                    _flush_frames()
                                    frame_ts = now
                                continue
                            _flush_frames()
                            _dl_put({"type": "line", "text": line})
                            last_line = line
                    except (OSError,):
                        break

                _flush_frames()
                tail = buf.strip()
                if tail and tail != last_line:
                    _dl_put({"type": "line", "text": tail})
            finally:
                if proc is not None:
                    try: proc.wait(timeout=5)
                    except Exception:
                        with best_effort("download: terminate proc", log=log):
                            proc.terminate()
                        try: proc.wait(timeout=3)
                        except Exception:
                            with best_effort("download: kill proc", log=log):
                                proc.kill()
                # close pty fds; ignore if already closed
                if slave_fd != -1:
                    try: os.close(slave_fd)
                    except OSError: pass
                try: os.close(master_fd)
                except OSError: pass

        rc = getattr(proc, "returncode", 1)
        if _dl_cancelled:
            _dl_put({"type": "line", "text": "[cancelled by operator]"})
            _dl_put({"type": "done", "ok": False, "cancelled": True, "rc": rc, "dry_run": dry_run})
        else:
            _dl_put({"type": "done", "ok": rc == 0, "rc": rc, "dry_run": dry_run})
    except Exception as e:
        log.error("_llama_run_command error: %s", e, exc_info=True)
        _dl_put({"type": "done", "ok": False, "error": str(e), "dry_run": dry_run})
    finally:
        _dl_proc = None
        _cached_models_invalidate()
        with _dl_lock:
            _dl_active = False


def _llama_queue_command(cmd: list, stdin_input: "Optional[bytes]" = None,
                         dry_run: bool = False) -> bool:
    """Start the run in a thread; False if one is already in flight."""
    global _dl_active
    with _dl_lock:
        if _dl_active:
            return False
        _dl_active = True
    while not _dl_queue.empty():
        try: _dl_queue.get_nowait()
        except Exception: break
    threading.Thread(target=_llama_run_command,
                     args=(cmd, stdin_input, dry_run),
                     daemon=True).start()
    return True


def _llama_log_source() -> list[str]:
    """tail -F of the configured log file when it exists, else journalctl -f of the effective unit."""
    path = (getattr(_require_ctx().config, "LLAMA_LOG_FILE", "") or "").strip()
    if path and os.path.exists(path):
        return ["tail", "-n", "0", "-F", path]
    return ["journalctl", "-f", "-n", "0", "-u", _llama_effective_unit(), "-o", "cat"]


def _llama_log_streamer() -> None:
    """Server log lines from now → subscribers, dropping idle/noisy lines; a hint when the journal is unreadable."""
    src = _llama_log_source()
    if src[0] == "journalctl" and not _journal_readable(src[5]):
        _log_state.publish(f"the agent cannot read the server log; run: journalctl -u {src[5]} -n 50")
    _log_state.pump(src, should_keep=_llama_log_should_keep)


def _journal_readable(unit: str) -> bool:
    try:
        r = subprocess.run(["journalctl", "-u", unit, "-n", "1", "-o", "cat", "--no-pager", "-q"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


# ---------------------------------------------------------------------------
# Unit facts, mode block and effective unit.
# ---------------------------------------------------------------------------

_detected: dict[str, Any] = {}
_detect_matched: set = set()
_NO_UNIT_ERR = "no systemd unit found for llama-server"
_UNIT_INFO_TTL_S = 30.0
_unit_info_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_unit_info_lock = threading.Lock()
_unit_info_gen = 0
_CLASS_DEFAULTS = {"LLAMA_SYSTEMD_UNIT": "llama_server.service",
                   "LLAMA_API_URL": "http://localhost:8080", "LLAMA_CONFIG_INI": ""}


def _detect_module() -> Any:
    """Import the installer's detect_llama module from the frozen, source or installed tree."""
    cands = []
    if getattr(sys, "frozen", False):
        cands.append(Path(getattr(sys, "_MEIPASS", "")) / "install")
    cands.append(Path(__file__).resolve().parents[1] / "install")
    inst = (getattr(getattr(_ctx, "config", None), "AGENT_INSTALL_DIR", "") or "") if _ctx else ""
    if inst:
        cands.append(Path(inst) / "install")
    for c in cands:
        if (c / "detect_llama.py").is_file():
            if str(c) not in sys.path:
                sys.path.insert(0, str(c))
            break
    import detect_llama  # type: ignore[import-not-found]
    return detect_llama


_SINGLE_MODEL_FLAGS = ("-m", "--model", "-hf", "-hfr", "--hf-repo", "-mu", "--model-url")


def _flag_value(flags: list, *names: str) -> str:
    """Value of the first matching flag (`--x v`, `--x=v`), else ''."""
    for i, tok in enumerate(flags):
        for name in names:
            if tok == name:
                return flags[i + 1] if i + 1 < len(flags) else ""
            if tok.startswith(name + "="):
                return tok[len(name) + 1:]
    return ""


def _unit_info_invalidate() -> None:
    global _unit_info_gen
    with _unit_info_lock:
        _unit_info_gen += 1
        _unit_info_cache.clear()
    _mode_probe_memo.update(ts=0.0, url=None, ok=False)


def _empty_unit_info() -> dict[str, Any]:
    return {"unit": "", "unit_path": "", "drop_ins": [], "unit_user": "", "exec_start": "",
            "flags": [], "environment": {}, "load_state": "", "active_state": "", "source": "none",
            "systemctl_available": True}


def _unit_env_from_props(props: dict[str, str], read: Callable = open) -> dict[str, str]:
    """Merged KEY=VALUE pairs from a unit's Environment= and EnvironmentFile= entries."""
    env: dict[str, str] = {}
    raw = props.get("Environment", "")
    try:
        items = shlex.split(raw)
    except ValueError:
        items = raw.split()
    for item in items:
        k, sep, v = item.partition("=")
        if sep and k:
            env[k] = v
    files = props.get("EnvironmentFiles", "")
    for path in re.findall(r"(\S+) \(ignore_errors=[^)]*\)", files) or files.split():
        try:
            with read(path) as fh:
                text = fh.read()
        except (OSError, UnicodeDecodeError):
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            k, sep, v = line.partition("=")
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            if sep and k.strip():
                env[k.strip()] = v
    return env


_UNIT_SHOW_PROPS = "FragmentPath,DropInPaths,User,ExecStart,Environment,EnvironmentFiles,LoadState,ActiveState"


def _unit_show(unit: str, force: bool = False) -> dict[str, Any]:
    """Cached `systemctl show` facts for one unit (empty when systemctl fails)."""
    now = time.monotonic()
    with _unit_info_lock:
        hit = _unit_info_cache.get(unit)
        if hit and not force and now - hit[0] < _UNIT_INFO_TTL_S:
            return hit[1]
        gen = _unit_info_gen
    info = _empty_unit_info()
    props: dict[str, str] = {}
    if unit:
        try:
            r = subprocess.run(
                ["systemctl", "show", unit, "-p", _UNIT_SHOW_PROPS],
                capture_output=True, text=True, timeout=10)
            out = getattr(r, "stdout", "")
            for line in (out if isinstance(out, str) and r.returncode == 0 else "").splitlines():
                k, sep, v = line.partition("=")
                if sep:
                    k = k.strip()
                    props[k] = (props[k] + " " + v.strip()) if k == "EnvironmentFiles" and k in props else v.strip()
        except (OSError, subprocess.SubprocessError) as e:
            log.debug("systemctl show %s failed: %s", unit, e)
            info["systemctl_available"] = False
    if props:
        m = re.search(r"argv\[\]=(.*?)\s;", props.get("ExecStart", ""))
        argv = m.group(1) if m else ""
        try:
            tokens = shlex.split(argv)
        except ValueError:
            tokens = []
        env = _unit_env_from_props(props)
        info.update({
            "unit": unit, "unit_path": props.get("FragmentPath", ""),
            "drop_ins": props.get("DropInPaths", "").split(),
            "unit_user": props.get("User", ""), "exec_start": argv,
            "flags": tokens[1:], "environment": env,
            "load_state": props.get("LoadState", ""), "active_state": props.get("ActiveState", ""),
        })
        if info["unit_path"]:
            vendor = not info["unit_path"].startswith("/etc/systemd/system/")
            info["source"] = "drop-in" if vendor else "unit"
    with _unit_info_lock:
        if gen == _unit_info_gen:
            _unit_info_cache[unit] = (now, info)
    return info


def _llama_effective_unit() -> str:
    """Configured unit when it is loaded, else the detected unit, else the configured name."""
    cfg = getattr(_require_ctx(), "config", None)
    cfg_unit = getattr(cfg, "LLAMA_SYSTEMD_UNIT", "") or ""
    explicit = cfg_unit.strip() and cfg_unit != _CLASS_DEFAULTS["LLAMA_SYSTEMD_UNIT"]
    if explicit and _unit_show(cfg_unit)["load_state"] == "loaded":
        return cfg_unit
    return _detected.get("unit") or cfg_unit


def _llama_effective_api_url() -> str:
    """Configured API URL when set to a non-default value, else the detected one, else the default."""
    cur = (getattr(_require_ctx().config, "LLAMA_API_URL", "") or "").strip()
    d = _CLASS_DEFAULTS["LLAMA_API_URL"]
    if cur and _norm_url(cur) != _norm_url(d):
        return cur
    return _detected.get("api_url") or cur or d


def llama_unit_info(force: bool = False) -> dict[str, Any]:
    """Facts about the effective llama unit; empty values when systemd is unavailable."""
    unit = _llama_effective_unit()
    info = dict(_unit_show(unit, force))
    if info["load_state"] != "loaded":
        info["unit"] = ""
    return info


def _llama_settings_source(mode: str = "") -> str:
    owners = ("api_url", "unit", "presets_file", "models_dir")
    if any(_detected.get(k) for k in owners):
        return "detected"
    cfg = _require_ctx().config
    saved = all((getattr(cfg, k, "") or "").strip()
                and (getattr(cfg, k, "") != d or k in _detect_matched)
                for k, d in _CLASS_DEFAULTS.items() if k != "LLAMA_CONFIG_INI" or mode != "single")
    return "saved" if saved else "default"


_presets_warned = {"mismatch": False}


def _usable_presets(v: str) -> str:
    """The parsed --models-preset value when it is an absolute, unexpanded-free path, else ''."""
    return v if v and os.path.isabs(v) and "$" not in v else ""


def _llama_effective_presets_path() -> str:
    """Presets file in use: the ExecStart --models-preset, else the config value, else the detected one."""
    cfg_path = (getattr(_require_ctx().config, "LLAMA_CONFIG_INI", "") or "").strip()
    try:
        parsed = _usable_presets(_flag_value(llama_unit_info()["flags"], "--models-preset"))
    except Exception as e:
        log.debug("llama presets path: %s", e)
        parsed = ""
    if parsed:
        if cfg_path and cfg_path != parsed and not _presets_warned["mismatch"]:
            _presets_warned["mismatch"] = True
            log.warning("LLAMA_CONFIG_INI (%s) differs from the service's --models-preset (%s); using the latter",
                        cfg_path, parsed)
        return parsed
    return cfg_path or str(_detected.get("presets_file") or "")


def _models_endpoint_ok(base: str) -> bool:
    try:
        return bool(requests.get(f"{base}/v1/models", timeout=2).ok)
    except Exception:
        return False


_MODE_PROBE_TTL_S = 30.0
_mode_probe_memo: dict[str, Any] = {"ts": 0.0, "url": None, "ok": False}


def _mode_probe(base: str) -> bool:
    """_models_endpoint_ok(base), memoised for 30 s."""
    now = time.monotonic()
    m = _mode_probe_memo
    if m["url"] == base and now - m["ts"] < _MODE_PROBE_TTL_S:
        return bool(m["ok"])
    ok = _models_endpoint_ok(base)
    m.update(ts=now, url=base, ok=ok)
    return ok


def llama_mode_block() -> dict[str, Any]:
    """Spec section 3 facts: mode, presets, unit and where the settings came from."""
    cfg = _require_ctx().config
    info = llama_unit_info()
    flags = info["flags"]
    env = info["environment"]
    if _flag_value(flags, *_SINGLE_MODEL_FLAGS):
        mode, by = "single", "flags"
    elif _flag_value(flags, "--models-preset", "--models-dir"):
        mode, by = "router", "flags"
    elif any(env.get(k) for k in ("LLAMA_ARG_MODEL", "LLAMA_ARG_HF_REPO")):
        mode, by = "single", "environment"
    else:
        mode, by = _detected.get("mode", "") or "unknown", _detected.get("configured_by", "")
    if mode == "unknown" and _mode_probe(_llama_effective_api_url().rstrip("/")):
        mode = "router"
    presets = (_usable_presets(_flag_value(flags, "--models-preset")) or getattr(cfg, "LLAMA_CONFIG_INI", "")
               or _detected.get("presets_file", ""))
    writable = _path_writable(presets) if presets else False
    managed = bool(info["unit"]) and info["load_state"] == "loaded"
    return {
        "mode": mode, "configured_by": by, "presets_file": presets, "presets_writable": writable,
        "models_dir": (_flag_value(flags, "--models-dir") or getattr(cfg, "LLAMA_MODELS_DIR", "")
                       or _detected.get("models_dir", "")),
        "unit": info["unit"], "unit_path": info["unit_path"],
        "unit_user": info["unit_user"] or ("root" if managed else ""),
        "cache_dir": str(_llama_cache_root() or ""),
        "managed": managed,
        "settings_source": _llama_settings_source(mode),
        "agent_user": (getattr(cfg, "AGENT_USER", "") or "") or getpass.getuser(),
        "api_url": _llama_effective_api_url(),
        "helper_update": _helper_needs_update() if managed else False,
        "root_update_cmd": _root_update_cmd(),
    }


def llama_server_status_endpoint(
    authorization: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization)
    _llama_check_enabled()
    try:
        r = subprocess.run(
            ["systemctl", "status", _llama_effective_unit(), "--no-pager", "-l"],
            capture_output=True, text=True, timeout=10,
        )
        try:
            mode = llama_mode_block()
        except Exception as e:
            log.debug("llama mode block failed: %s", e)
            mode = None
        return {"ok": True, "output": r.stdout + r.stderr, "mode": mode}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


_ROOT_UPDATE_CMD = "bash <(curl -fsSL https://get.llmsysmanager.com/install.sh) --mode 5 -- --update"
_PKG_STATE_MARKER = ".llmsys-package-state"
_DEFAULT_INSTALL_DIR = "/opt/llm-systems-agent"
_DPKG_LIST = "/var/lib/dpkg/info/llm-systems-agent.list"


_MANUAL_BINARY_HELP = ("this agent was installed from the binary tarball, which has no root helper; "
                       "see the Agent binary section of the deployment guide to add it")


def _root_update_cmd() -> str:
    """One-time root update command for this install: .deb, .rpm or the install script."""
    cfg = getattr(_ctx, "config", None) if _ctx else None
    inst = (getattr(cfg, "AGENT_INSTALL_DIR", "") or "").strip() or _DEFAULT_INSTALL_DIR
    if os.path.exists(os.path.join(inst, _PKG_STATE_MARKER)):
        if os.path.exists(_DPKG_LIST):
            return "sudo dpkg-reconfigure llm-systems-agent"
        return f"sudo {'dnf' if shutil.which('dnf') else 'yum'} reinstall llm-systems-agent"
    if getattr(sys, "frozen", False) and not os.path.exists(_SVCCONFIG_WRAPPER):
        return _MANUAL_BINARY_HELP
    return _ROOT_UPDATE_CMD


def _helper_needs_update() -> bool:
    """True when the helper predates v3 and the effective unit is not the one it was installed for."""
    if _shared.wrapper_version(_SVCCONFIG_WRAPPER) >= 3:
        return False
    baked = os.path.basename(_shared.wrapper_baked_unit_path(_SVCCONFIG_WRAPPER) or "")
    unit = _llama_effective_unit()
    return bool(unit) and unit != (baked or _CLASS_DEFAULTS["LLAMA_SYSTEMD_UNIT"])


def _llama_systemctl(action: str, timeout: int = 30) -> dict[str, Any]:
    """Runs start/stop/restart through the helper, falling back to the sudoers systemctl rule when it refuses."""
    unit = _llama_effective_unit()
    refused = None
    try:
        if not unit:
            return {"ok": False, "error": "No llama-server service was found on this computer."}
        if _shared.wrapper_version(_SVCCONFIG_WRAPPER) >= 3:
            res = _shared.svcconfig_op(_SVCCONFIG_WRAPPER, action, unit, timeout=timeout)
            log.info("llama-server %s via wrapper: %s", action, res)
            if res.get("ok"):
                return res
            refused = res.get("error") or f"{action} refused"
        r = subprocess.run(
            ["sudo", "-n", "/usr/bin/systemctl", action, unit],
            capture_output=True, text=True, timeout=timeout,
        )
        log.info("llama-server %s: rc=%s %s", action, r.returncode, r.stderr.strip())
        err = r.stderr.strip() or None
        if r.returncode != 0 and err and "password is required" in err:
            err = refused or (f"Controlling {unit} needs a one-time root update on this computer: "
                              f"{_root_update_cmd()}")
        return {"ok": r.returncode == 0, "error": err}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        _unit_info_invalidate()
        reconcile_now()


def llama_server_start_endpoint(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    return _llama_systemctl("start")


def llama_server_stop_endpoint(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    return _llama_systemctl("stop")


def llama_server_restart_endpoint(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    return _llama_systemctl("restart", timeout=60)


# ---------------------------------------------------------------------------
# Multi-model mode switch, saved settings and start-time detection (#1419).
# ---------------------------------------------------------------------------

_MODE_POLL_S = 2.0
_MODE_POLL_TRIES = 20
_REDETECT_EVERY_S = 300.0
_redetect_last: "Optional[float]" = None


class _Reply:
    """Minimal JSON reply used when fastapi's JSONResponse is unavailable."""

    def __init__(self, status_code: int, content: Any):
        self.status_code = status_code
        self.body = json.dumps(content).encode()


def _json_reply(status: int, content: Any) -> Any:
    try:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=status, content=content)
    except ImportError:
        return _Reply(status, content)


_EXTRA_MODEL_FLAGS = ("--hf-file", "-hff", "-hfv", "--hf-file-v", "-hfd", "--hf-repo-draft",
                      "--mmproj", "--mmproj-url")


def build_router_exec(exec_start: str, presets_path: str,
                      drop_models: bool = True) -> "tuple[str, list[dict], Optional[dict]]":
    """Router-mode ExecStart: model flags dropped, --models-preset and --metrics added, plus the current model's section."""
    parts = shlex.split(exec_start)
    drop = (set(_SINGLE_MODEL_FLAGS) | set(_EXTRA_MODEL_FLAGS)) if drop_models else set()
    args: list[dict[str, Any]] = []
    model_flag, model_val = "", ""
    i = 1
    while i < len(parts):
        p = parts[i]
        if not p.startswith("-"):
            i += 1
            continue
        name, eq, val = p.partition("=") if p.startswith("--") else (p, "", "")
        nxt = parts[i + 1] if i + 1 < len(parts) else None
        has_val = bool(eq) or (nxt is not None and (name in _LLAMA_VALUE_FLAGS or not nxt.startswith("-")))
        if not eq and has_val:
            val, i = nxt, i + 2
        else:
            i += 1
        if name in drop:
            if name in _SINGLE_MODEL_FLAGS and not model_flag:
                model_flag, model_val = name, val
            continue
        args.append({"flag": name, "value": val, "bool": False} if has_val
                    else {"flag": name, "value": None, "bool": True})
    args.append({"flag": "--models-preset", "value": presets_path, "bool": False})
    if not any(a["flag"] == "--metrics" for a in args):
        args.append({"flag": "--metrics", "value": None, "bool": True})
    section: "Optional[dict]" = None
    if model_flag in ("-m", "--model"):
        section = {"name": Path(model_val).stem, "values": {"model": model_val}}
    elif model_flag in ("-hf", "-hfr", "--hf-repo"):
        name = quant_upper(model_val)
        row = next((r for r in cached_models() if quant_upper(r["model_id"]) == name), None)
        section = {"name": name, "values": {"model": row["path"]} if row else {}}
    elif model_flag in ("-mu", "--model-url"):
        section = {"name": Path(urlparse(model_val).path).stem, "values": {"model-url": model_val}}
    return parts[0], args, section


def _path_writable(p: str) -> bool:
    return os.access(p, os.W_OK) if os.path.exists(p) else os.access(os.path.dirname(p) or ".", os.W_OK)


_SYSTEM_PRESETS_DIR = "/etc/llama-server"


def _presets_path_choice() -> str:
    """Configured presets file when writable, else the system presets folder when writable,
    else the agent user's llama.cpp config folder ('' when none)."""
    cfg = _require_ctx().config
    cur = (getattr(cfg, "LLAMA_CONFIG_INI", "") or "").strip()
    if cur and _path_writable(cur):
        return cur
    sys_cand = os.path.join(_SYSTEM_PRESETS_DIR, "models.ini")
    if os.path.isdir(_SYSTEM_PRESETS_DIR) and _path_writable(sys_cand):
        return sys_cand
    try:
        home = pwd.getpwnam(getattr(cfg, "AGENT_USER", "") or "").pw_dir
    except (KeyError, TypeError):
        return ""
    cand = Path(home) / ".config/llama.cpp/models.ini"
    try:
        cand.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return ""
    return str(cand) if _path_writable(str(cand)) else ""


_PRESETS_HEADER = "# llama-server models (managed from the LLM Systems Manager dashboard)\n"


def _read_presets(path: str) -> configparser.ConfigParser:
    cp = configparser.ConfigParser(default_section="__DEFAULTS__", interpolation=None)
    cp.optionxform = str
    cp.read(path)
    return cp


def _write_preset_section(path: str, section: "Optional[dict]", cp: configparser.ConfigParser) -> None:
    if not section or cp.has_section(section["name"]):
        return
    cp.add_section(section["name"])
    for k, v in section["values"].items():
        cp.set(section["name"], k, str(v))
    with open(path, "w") as f:
        cp.write(f)


def _remove_preset_section(presets: str, section: str) -> None:
    """Drops one section from the presets file; errors are logged only."""
    try:
        cp = _read_presets(presets)
        if cp.remove_section(section):
            with open(presets, "w") as f:
                cp.write(f)
    except (OSError, configparser.Error, UnicodeDecodeError) as e:
        log.warning("could not remove presets section %s from %s: %s", section, presets, e)


def _mode_rollback(unit: str, err: str, presets: str = "", created: str = "") -> Any:
    if created:
        _remove_preset_section(presets, created)
    res = _shared.svcconfig_op(_SVCCONFIG_WRAPPER, "restore", unit) or {}
    log.warning("llama mode switch failed (%s); restore result: %s", err, res)
    if not res.get("ok") and "nothing to restore" in str(res.get("error") or ""):
        return _json_reply(500, {"error": err, "restored": False, "changed": False,
                                 "detail": "nothing was changed"})
    out: dict[str, Any] = {"error": err, "restored": bool(res.get("ok"))}
    if res.get("ok"):
        rs = _shared.svcconfig_op(_SVCCONFIG_WRAPPER, "restart", unit, timeout=60) or {}
        out["restarted"] = bool(rs.get("ok"))
        if not out["restarted"]:
            out["restart_error"] = str(rs.get("error") or "the service did not restart")
    else:
        out["restore_error"] = str(res.get("error") or "the service file could not be restored")
    return _json_reply(500, out)


def _router_answers(base: str, allow_empty: bool = False) -> bool:
    for n in range(_MODE_POLL_TRIES):
        try:
            r = requests.get(f"{base}/v1/models", timeout=2)
            if r.ok and (allow_empty or (r.json() or {}).get("data")):
                return True
        except Exception as e:
            log.debug("llama mode poll: %s", e)
        if n + 1 < _MODE_POLL_TRIES:
            time.sleep(_MODE_POLL_S)
    return False


def llama_mode_post(body: dict, authorization: Optional[str] = Header(default=None)) -> Any:
    """Switches a single-model llama-server unit to multi-model mode; a rollback removes a presets section it added."""
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    if (body or {}).get("to") != "router":
        raise HTTPException(status_code=400, detail="to must be 'router'")
    cfg = _require_ctx().config
    block = llama_mode_block()

    def refuse(reason: str, detail: str, **extra: Any) -> Any:
        return _json_reply(409, {"reason": reason, "detail": detail, **extra})

    if _shared.wrapper_version(_SVCCONFIG_WRAPPER) < 3:
        return refuse("wrapper-outdated", "The agent's helper on this computer is older than this feature. "
                                          f"Run once on that computer: {_root_update_cmd()}",
                      root_update_cmd=_root_update_cmd())
    if not block["managed"]:
        return refuse("unmanaged", "The agent does not manage this server's service.")
    add_only = block["mode"] == "router" and not block["presets_file"]
    if block["mode"] == "router" and not add_only:
        return refuse("already-router", "This server already runs in multi-model mode.")
    if block["configured_by"] == "environment":
        return refuse("environment", "The server is set up through environment variables, which the agent does not edit.")
    presets = _presets_path_choice()
    if not presets:
        return refuse("presets-not-writable", "The agent cannot write a models file for this server.")
    _unit_info_invalidate()
    info = llama_unit_info(force=True)
    unit = info["unit"]
    binary, args, section = build_router_exec(info["exec_start"], presets, drop_models=not add_only)
    tokens = _shared.build_svcconfig_tokens([binary], args)
    if tokens is None:
        return _json_reply(500, {"error": "invalid ExecStart token (newline or non-string)", "restored": False})
    try:
        existing = _read_presets(presets)
    except (configparser.Error, UnicodeDecodeError) as e:
        log.warning("llama mode switch: presets unreadable: %s", e)
        return refuse("presets-unreadable", f"The models file cannot be read ({_shared.err_kind(e)}); see the agent log.")
    created = section["name"] if section and not existing.has_section(section["name"]) else ""
    try:
        _write_preset_section(presets, section, existing)
        if add_only and (not os.path.exists(presets) or os.path.getsize(presets) == 0):
            Path(presets).write_text(_PRESETS_HEADER)
    except OSError as e:
        log.warning("llama mode switch: presets not writable: %s", e)
        return refuse("presets-not-writable", f"The agent cannot write the models file ({_shared.err_kind(e)}); see the agent log.")
    try:
        res = _shared.svcconfig_apply(_SVCCONFIG_WRAPPER, block["unit_path"], tokens, "llm-svcconfig-apply",
                                      restart_unit=unit, restart_timeout=60, unit=unit)
        if not (res or {}).get("ok"):
            return _mode_rollback(unit, str((res or {}).get("error") or "the service did not restart"),
                                  presets, created)
        if not _router_answers(_llama_effective_api_url().rstrip("/"), allow_empty=add_only):
            return _mode_rollback(unit, "the server did not list its models after the restart", presets, created)
    finally:
        _unit_info_invalidate()
    if not (getattr(cfg, "LLAMA_CONFIG_INI", "") or "").strip():
        cfg.LLAMA_CONFIG_INI = presets
        _detect_matched.add("LLAMA_CONFIG_INI")
        _persist_agent_yaml({"LLAMA_CONFIG_INI": presets})
    reconcile_now()
    return {"ok": True, "presets_file": presets, "unit": unit, "source": llama_unit_info(force=True)["source"]}


def _persist_agent_yaml(values: "dict[str, str]") -> None:
    path = getattr(_require_ctx().config, "_loaded_from", None)
    if not path:
        return
    try:
        llama_inventory.set_yaml_keys(path, values)
    except OSError as e:
        log.warning("could not persist %s: %s", ", ".join(values), e)


def llama_settings_save(body: Optional[dict] = None, authorization: Optional[str] = Header(default=None)) -> Any:
    """Writes the detected llama settings into agent_config.yaml and marks them saved."""
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    if llama_mode_block()["settings_source"] != "detected":
        return _json_reply(409, {"reason": "not-detected", "detail": "There are no detected settings to save."})
    cfg = _require_ctx().config
    path = getattr(cfg, "_loaded_from", None)
    if not path:
        return _json_reply(500, {"error": "no agent_config.yaml is loaded"})
    keys = {"LLAMA_API_URL": "api_url", "LLAMA_CONFIG_INI": "presets_file",
            "LLAMA_SYSTEMD_UNIT": "unit", "LLAMA_MODELS_DIR": "models_dir"}
    values: dict[str, Any] = {k: str(_detected[d]) for k, d in keys.items() if _detected.get(d)}
    for k in keys:
        if k in _detect_matched and k not in values and (getattr(cfg, k, "") or "").strip():
            values[k] = str(getattr(cfg, k)).strip()
    if _auto_enabled:
        values["LLAMA_ENABLED"] = True
    if not values:
        return {"ok": True, "saved": {}, "settings_source": llama_mode_block()["settings_source"]}
    try:
        llama_inventory.set_yaml_keys(path, values)
    except OSError as e:
        log.warning("llama settings save: %s", e)
        return _json_reply(500, {"error": f"could not write the agent config ({_shared.err_kind(e)})"})
    for k, v in values.items():
        setattr(cfg, k, v)
    _detected.clear()
    _unit_info_invalidate()
    return {"ok": True, "saved": values, "settings_source": llama_mode_block()["settings_source"]}


def _norm_url(u: str) -> str:
    """Comparable form of a URL or path: localhost → 127.0.0.1, no trailing slash."""
    return u.rstrip("/").replace("localhost", "127.0.0.1")


def llama_startup_detect() -> None:
    """Fills _detected from the running llama-server when a unit, URL or presets setting is blank or default."""
    global _redetect_last
    cfg = _require_ctx().config
    if not cfg.LLAMA_ENABLED:
        return
    _redetect_last = time.monotonic()
    _detect_matched.clear()
    cur = {k: (getattr(cfg, k, "") or "").strip() for k in _CLASS_DEFAULTS}
    open_keys = {k for k, d in _CLASS_DEFAULTS.items() if not cur[k] or _norm_url(cur[k]) == _norm_url(d)}
    if not open_keys:
        return
    try:
        det = _detect_module().detect(cfg_port=llama_api_port(cfg.LLAMA_API_URL),
                                      cfg_unit=(getattr(cfg, "LLAMA_SYSTEMD_UNIT", "") or "").strip())
    except ImportError as e:
        log.warning("llama detection unavailable: %s", e)
        return
    if not det.found:
        return
    host = det.host if det.host not in ("", "0.0.0.0", "::") else "127.0.0.1"
    found = {"unit": det.unit, "presets_file": det.presets_file, "models_dir": det.models_dir,
             "mode": det.mode, "configured_by": getattr(det, "configured_by", ""), "binary": getattr(det, "binary", ""),
             "unit_path": getattr(det, "unit_path", ""), "managed": det.managed,
             "api_url": f"http://{host}:{det.port}" if det.port else ""}
    owner = {"unit": "LLAMA_SYSTEMD_UNIT", "presets_file": "LLAMA_CONFIG_INI", "api_url": "LLAMA_API_URL",
             "models_dir": "LLAMA_MODELS_DIR"}
    if not (getattr(cfg, "LLAMA_MODELS_DIR", "") or "").strip():
        open_keys.add("LLAMA_MODELS_DIR")
    def same(k: str, v: str) -> bool:
        return _norm_url(v) == _norm_url(cur.get(owner[k], ""))

    fill = {k: v for k, v in found.items()
            if owner.get(k) is not None and owner[k] in open_keys and v and not same(k, v)}
    _detect_matched.update(owner[k] for k, v in found.items() if owner.get(k) and v and same(k, v))
    _detected.update(fill)
    _detected.update({k: v for k, v in found.items() if k not in owner})
    _unit_info_invalidate()


def llama_redetect_tick() -> None:
    """Collector hook: re-runs detection every 300 s while the server is unreachable."""
    if _redetect_last is not None and time.monotonic() - _redetect_last < _REDETECT_EVERY_S:
        return
    with best_effort("llama: re-detect", log=log):
        llama_startup_detect()


_auto_enabled = False


def llama_auto_enable_tick() -> bool:
    """Collector hook for role=auto hosts with llama off: enables llama support when a server appears."""
    global _redetect_last, _auto_enabled
    cfg = _require_ctx().config
    if cfg.LLAMA_ENABLED or not getattr(cfg, "_auto_role", False):
        return False
    if _redetect_last is not None and time.monotonic() - _redetect_last < _REDETECT_EVERY_S:
        return False
    _redetect_last = time.monotonic()
    try:
        det = _detect_module().detect(cfg_port=llama_api_port(cfg.LLAMA_API_URL),
                                      cfg_unit=(getattr(cfg, "LLAMA_SYSTEMD_UNIT", "") or "").strip())
    except Exception as e:
        log.debug("llama auto-enable probe failed: %s", e)
        return False
    if not det.found:
        return False
    cfg.LLAMA_ENABLED = True
    _auto_enabled = True
    role = getattr(cfg, "AGENT_ROLE", "")
    if role in ("vllm_host", "lms_host"):
        cfg.AGENT_ROLE = "mixed"
    elif role == "system_only":
        cfg.AGENT_ROLE = "llama_host"
    log.warning("llama-server found (unit %s, port %s): llama support enabled; save the settings on the dashboard",
                det.unit or "none", det.port or "?")
    with best_effort("llama: auto-enable detection", log=log):
        llama_startup_detect()
    with best_effort("llama: auto-enable sse", log=log):
        _maybe_start_sse_listener()
    return True


# Warm-up completion read timeout: a sleeping model reloads its weights first.
_LLAMA_WAKE_TIMEOUT_S = 300


def llama_server_wake_endpoint(body: Optional[dict] = None,
                               authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    # GET /v1/models, target the requested model else the sleeping/loaded one, then warm it.
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    base = _llama_effective_api_url().rstrip("/")
    requested = (body or {}).get("model") or (body or {}).get("model_id")
    model_id = None
    try:
        mr = _require_ctx().post_session.get(f"{base}/v1/models", timeout=5)
        if not mr.ok:
            return {"ok": False, "status": mr.status_code,
                    "error": f"GET /v1/models returned HTTP {mr.status_code}: {mr.text[:200]}"}
        data = mr.json() or {}
        model_id = llama_sse.select_wake_target(data.get("data") or [], requested)
    except Exception as e:
        return {"ok": False, "error": f"GET /v1/models failed: {e}"}
    if not model_id:
        return {"ok": False, "error": "no model is loaded on the llama-server "
                                       "— wake has nothing to warm. Load one first."}
    payload = {
        "model": model_id,
        "messages": [{"role": "user", "content": "."}],
        "max_tokens": 1,
        "stream": False,
    }
    try:
        r = _require_ctx().post_session.post(f"{base}/v1/chat/completions",
                               json=payload, timeout=_LLAMA_WAKE_TIMEOUT_S)
        reconcile_now()
        if not r.ok:
            return {"ok": False, "status": r.status_code,
                    "model": model_id, "error": r.text[:300]}
        return {"ok": True, "status": r.status_code, "model": model_id}
    except requests.exceptions.Timeout:
        reconcile_now()
        return {"ok": False, "model": model_id,
                "error": f"llama-server did not answer the warm-up request within {_LLAMA_WAKE_TIMEOUT_S} s"}
    except Exception as e:
        reconcile_now()
        return {"ok": False, "model": model_id, "error": str(e)}


def _llama_svc_file_path() -> str:
    info = llama_unit_info()
    if info["unit_path"]:
        return info["unit_path"]
    if info["source"] == "none" and not info["systemctl_available"]:
        return f"/etc/systemd/system/{_llama_effective_unit()}"
    return ""


def _svcconfig_wrapper_baked_unit_path() -> str:
    """UNIT_PATH baked into the installed wrapper, or "" if unreadable."""
    return _shared.wrapper_baked_unit_path(_SVCCONFIG_WRAPPER)


def llama_svcconfig_get(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    svc_path = _llama_svc_file_path()
    if not svc_path:
        return {"ok": False, "error": _NO_UNIT_ERR}
    info = llama_unit_info()
    exec_line = info["exec_start"]
    if not exec_line:
        try:
            content = Path(svc_path).read_text()
        except Exception as e:
            return {"ok": False, "error": str(e)}
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith("ExecStart="):
                exec_line = stripped[len("ExecStart="):].strip()
                break
    if not exec_line:
        return {"ok": False, "error": "ExecStart line not found in service file"}
    extra = {"source": info["source"], "path": svc_path}
    parts = shlex.split(exec_line)
    binary = parts[0]
    args: list[dict[str, Any]] = []
    i = 1
    while i < len(parts):
        p = parts[i]
        if p.startswith("-"):
            nxt = parts[i + 1] if i + 1 < len(parts) else None
            expects_value = (p in _LLAMA_VALUE_FLAGS
                             or (nxt is not None and not nxt.startswith("-")))
            if expects_value and nxt is not None:
                args.append({"flag": p, "value": nxt, "bool": False})
                i += 2
            else:
                args.append({"flag": p, "value": None, "bool": True})
                i += 1
        else:
            i += 1
    return {"ok": True, "binary": binary, "args": args, **extra}


def llama_svcconfig_post(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    do_restart = bool(body.get("restart", False))
    # stdin tokens: line 1 = binary, then one ExecStart token per line. The
    # root-owned wrapper rewrites only the unit's ExecStart line.
    tokens = _shared.build_svcconfig_tokens([body.get("binary", "")],
                                            body.get("args", []))
    if tokens is None:
        return {"ok": False, "error": "invalid ExecStart token (newline or non-string)"}
    svc_path = _llama_svc_file_path()
    if not svc_path:
        return {"ok": False, "error": _NO_UNIT_ERR}
    new_wrapper = _shared.wrapper_version(_SVCCONFIG_WRAPPER) >= 3
    unit = _llama_effective_unit()
    try:
        return _shared.svcconfig_apply(
            _SVCCONFIG_WRAPPER, svc_path, tokens,
            sudoers_hint="llm-svcconfig-apply",
            restart_unit=unit if do_restart else None,
            restart_timeout=30, **({"unit": unit} if new_wrapper else {}))
    finally:
        _unit_info_invalidate()


def llama_log_tail(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    """Last ~50 filtered lines of the llama log (no streaming).
    Reads only the last 128 KB to cap memory; uses a bounded deque."""
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    TAIL_BYTES = 128 * 1024
    path = (getattr(_require_ctx().config, "LLAMA_LOG_FILE", "") or "").strip()
    if not path or not os.path.exists(path):
        return _llama_journal_tail()
    try:
        size = os.path.getsize(path)
        offset = max(0, size - TAIL_BYTES)
        with open(path, "rb") as f:
            if offset:
                f.seek(offset)
                f.readline()  # discard partial first line
            data = f.read()
        out: deque = deque(maxlen=100)
        for raw in data.splitlines():
            line = raw.decode("utf-8", errors="replace").rstrip()
            if line and _llama_log_should_keep(line):
                out.append(line)
        return {"ok": True, "lines": list(out)}
    except FileNotFoundError:
        return {"ok": True, "lines": []}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _llama_journal_tail() -> dict[str, Any]:
    """Last 100 kept lines of the unit's journal; a hint line when the journal cannot be read."""
    unit = _llama_effective_unit()
    try:
        r = subprocess.run(["journalctl", "-u", unit, "-n", "200", "-o", "cat", "--no-pager"],
                           capture_output=True, text=True, timeout=5)
        if r.returncode != 0 or not (r.stdout or "").strip():
            raise RuntimeError(r.stderr.strip() or f"rc={r.returncode}, no journal lines")
        out: deque = deque(maxlen=100)
        for raw in (r.stdout or "").splitlines():
            line = raw.rstrip()
            if line and _llama_log_should_keep(line):
                out.append(line)
        return {"ok": True, "lines": list(out)}
    except Exception as e:
        log.debug("llama journal tail failed: %s", e)
        return {"ok": True, "lines": [f"the agent cannot read the server log; run: journalctl -u {unit} -n 50"]}


def llama_log_stream(
    authorization: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
) -> StreamingResponse:
    """SSE stream of llama-server log lines.

    Auth: either the long-lived Authorization: Bearer header (used by
    server-to-server calls + the manager's two-hop proxy) OR a
    short-lived ?token= stream token (used by the browser when going
    direct to the agent — EventSource can't set custom headers).
    """
    _require_ctx().check_stream_auth(authorization, token, "/llama/log/stream")
    _llama_check_enabled()
    return _log_state.sse_response(_llama_log_streamer)


def _moved_snapshot_file(model: str, hub: Path) -> "Optional[Path]":
    """Newest existing file with the same basename under the repo's other HF snapshots, else None."""
    p = Path(model)
    try:
        rel = p.relative_to(hub)
    except ValueError:
        return None
    if len(rel.parts) < 4 or not rel.parts[0].startswith("models--") or rel.parts[1] != "snapshots" \
            or ".." in rel.parts:
        return None
    cands = [c for c in (hub / rel.parts[0] / "snapshots").glob(f"*/{glob.escape(p.name)}") if c.exists()]
    return max(cands, key=lambda c: c.stat().st_mtime) if cands else None


def _heal_moved_presets(cp: configparser.ConfigParser) -> None:
    """Points sections whose hub snapshot file is gone at the same file in a newer snapshot (one write)."""
    try:
        hub: "Optional[Path]" = None
        moved = {}
        for sec in cp.sections():
            model = cp.get(sec, "model", fallback="") or ""
            if model and os.path.isabs(model) and not os.path.exists(model):
                hub = hub or _hf_cache_root()
                new = _moved_snapshot_file(model, hub)
                if new is not None:
                    moved[sec] = (model, str(new))
        if not moved:
            return
        path = _llama_effective_presets_path()
        disk = _read_presets(path)
        for sec, (old, new) in moved.items():
            cp.set(sec, "model", new)
            if disk.has_section(sec):
                disk.set(sec, "model", new)
            log.info("presets: %s moved to %s", old, new)
        tmp = f"{path}.tmp.{os.getpid()}"
        st = os.stat(path)
        with open(tmp, "w") as f:
            disk.write(f)
        os.chmod(tmp, st.st_mode & 0o7777)
        with contextlib.suppress(OSError):
            os.chown(tmp, st.st_uid, st.st_gid)
        os.replace(tmp, path)
    except (OSError, configparser.Error, UnicodeDecodeError) as e:
        log.warning("presets: could not repoint moved snapshot files: %s", e)


def _drop_ghost_presets(listing: dict) -> dict:
    """Drops presets llama-server keeps listing after their config.ini section was deleted
    (the router only re-reads presets on restart); a loaded or loading one stays."""
    data = listing.get("data") if isinstance(listing, dict) else None
    if not isinstance(data, list):
        return listing
    try:
        cp = _llama_read_ini()
    except Exception:
        return listing
    _heal_moved_presets(cp)
    keep = []
    for m in data:
        mid = str(m.get("id") or "") if isinstance(m, dict) else ""
        status = ((m.get("status") or {}).get("value") if isinstance(m, dict) else None)
        if mid and m.get("source") == "preset" and not cp.has_section(mid) and status not in _LLAMA_BUSY_STATUSES:
            log.info("llama models: %s is gone from config.ini; hidden until llama-server restarts", mid)
            continue
        keep.append(m)
    listing["data"] = keep
    return listing


def llama_models_endpoint(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    try:
        resp = requests.get(f"{_llama_effective_api_url().rstrip('/')}/v1/models", timeout=5)
        listing = resp.json()
    except Exception as e:
        log.debug("llama models: server unreachable: %s", e)
        return _json_reply(503, {"detail": f"llama-server is not answering ({_shared.err_kind(e)})",
                                 "extra": _models_extra(_presets_section_ids())})
    listing = _drop_ghost_presets(listing)
    if isinstance(listing, dict):
        served = {quant_upper(str(m.get("id"))) for m in listing.get("data") or [] if isinstance(m, dict)}
        listing["extra"] = _models_extra(served)
    return listing


def _presets_section_ids() -> set:
    """quant_upper of every section in the effective presets file; empty on any error."""
    return _presets_claims()[0]


def _presets_claims() -> tuple:
    """(section ids, model paths) of the effective presets file; both empty on any error."""
    try:
        path = _llama_effective_presets_path()
        if not path:
            return set(), set()
        cp = _read_presets(path)
        ids = {quant_upper(s) for s in cp.sections() if s != "__DEFAULTS__"}
        paths = set()
        for s in cp.sections():
            m = cp.get(s, "model", fallback="").strip()
            if m:
                paths.add(m)
                paths.add(os.path.realpath(m))
        return ids, paths
    except Exception as e:
        log.debug("llama models: presets sections unreadable: %s", e)
        return set(), set()


def _models_extra(served: set) -> dict[str, Any]:
    """The cached-models rows neither served nor already in the presets file, plus the mode block."""
    try:
        block = llama_mode_block()
        ids, paths = _presets_claims()
        taken = served | ids
        cached = [r for r in cached_models(block) if quant_upper(r["model_id"]) not in taken
                  and r.get("path") not in paths and os.path.realpath(r.get("path") or "") not in paths]
        return {"cached": cached, "mode": block}
    except Exception as e:
        log.debug("llama models: extra block failed: %s", e)
        return {"cached": [], "mode": {}}


def llama_model_sizes_endpoint(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    """sizes (bytes) + meta.gpu_layers per model, for autopilot's offload-
    aware fit check (#472/#474/#475); meta is additive, old readers unaffected."""
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    sizes, layers = _llama_catalog_sweep()
    return {"ok": True, "sizes": sizes,
            "meta": {mid: {"gpu_layers": gl} for mid, gl in layers.items()}}


async def _llama_openai_forward(sub: str, request: Request,
                                authorization: "Optional[str]"):
    """Narrow OpenAI passthrough to llama-server /v1/<sub> (#214)."""
    ctx = _require_ctx()
    ctx.check_bearer(authorization)
    _llama_check_enabled()
    return await _shared.openai_forward(sub, request, _llama_effective_api_url())


async def llama_openai_chat(request: Request,
                            authorization: Optional[str] = Header(default=None)):
    return await _llama_openai_forward("chat/completions", request, authorization)


async def llama_openai_completions(request: Request,
                                   authorization: Optional[str] = Header(default=None)):
    return await _llama_openai_forward("completions", request, authorization)


_LLAMA_UNLOAD_SETTLE_S = 30.0
# Router statuses that hold the single model slot.
_LLAMA_BUSY_STATUSES = ("loaded", "loading", "sleeping")


def _llama_wait_unloaded(api: str, timeout_s: float = _LLAMA_UNLOAD_SETTLE_S,
                         poll_s: float = 0.5) -> bool:
    """Poll /v1/models until no instance holds the slot; a failed poll counts
    as busy. False once timeout_s elapses."""
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = deadline - time.monotonic()
        try:
            mr = requests.get(f"{api}/v1/models", timeout=max(0.5, min(5.0, remaining)))
            if not mr.ok:
                raise RuntimeError(f"HTTP {mr.status_code}")
            busy = [m.get("id") for m in (mr.json() or {}).get("data", [])
                    if isinstance(m.get("status"), dict)
                    and m["status"].get("value") in _LLAMA_BUSY_STATUSES]
        except Exception as e:
            busy = [f"(poll failed: {e})"]
        if not busy:
            return True
        if time.monotonic() >= deadline:
            log.warning("llama unload did not settle within %.0fs: %s", timeout_s, busy)
            return False
        time.sleep(poll_s)


def _json_or_raw(resp) -> Any:
    """Parsed JSON body, else {"raw": <first 500 chars of text>}."""
    try:
        return resp.json()
    except Exception:
        return {"raw": resp.text[:500]}


def _llama_load_request(api: str, model_id: str):
    """Unloads every busy model, then POSTs a load of model_id; None when the old instance did not unload."""
    mr = requests.get(f"{api}/v1/models", timeout=5)
    for m in mr.json().get("data", []):
        st = m.get("status", {})
        if isinstance(st, dict) and st.get("value") in _LLAMA_BUSY_STATUSES:
            log.info("Unloading %s before loading %s", m["id"], model_id)
            ur = requests.post(f"{api}/models/unload",
                               json={"model": m["id"]}, timeout=30)
            log.info("Unload response: %s %s", ur.status_code, ur.text[:200])

    if not _llama_wait_unloaded(api):
        return None
    log.info("Loading model: %s", model_id)
    lr = requests.post(f"{api}/models/load", json={"model": model_id}, timeout=120)
    log.info("Load response: %s %s", lr.status_code, lr.text[:200])
    return lr


def _live_load_and_wait(model_id: str, timeout_s: float = 300) -> "tuple[bool, Optional[str]]":
    """Loads model_id the way the Load button does, then polls /v1/models until it reports loaded."""
    api = _llama_effective_api_url().rstrip("/")
    try:
        lr = _llama_load_request(api, model_id)
    except Exception as e:
        reconcile_now()
        return False, str(e)
    if lr is None:
        reconcile_now()
        return False, "previous model instance did not unload in time"
    if not lr.ok:
        reconcile_now()
        return False, f"llama-server returned HTTP {lr.status_code}"
    deadline = time.monotonic() + timeout_s
    while True:
        st = (_llama_fetch_model_entries().get(model_id) or {}).get("status")
        if isinstance(st, dict) and st.get("value") == "loaded":
            reconcile_now()
            return True, None
        if time.monotonic() >= deadline:
            reconcile_now()
            return False, f"{model_id} did not load within {int(timeout_s)} s"
        time.sleep(1)


def llama_load_endpoint(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    model_id = body.get("model")
    if not model_id:
        raise HTTPException(status_code=400, detail="model required")
    api = _llama_effective_api_url().rstrip("/")
    try:
        lr = _llama_load_request(api, model_id)
        if lr is None:
            reconcile_now()
            return {"ok": False,
                    "error": "previous model instance did not unload in time"}

        if lr.status_code == 404:
            raise HTTPException(status_code=404,
                                detail=f"Model not found in llama-server (404). "
                                       f"Verify '{model_id}' matches a registered model ID.")
        body_resp = _json_or_raw(lr)
        reconcile_now()
        if not lr.ok:
            return {"ok": False,
                    "error": f"llama-server returned HTTP {lr.status_code}",
                    "response": body_resp}
        return {"ok": True, "response": body_resp}
    except HTTPException:
        reconcile_now()
        raise
    except Exception as e:
        log.error("llama_load_endpoint error: %s", e, exc_info=True)
        reconcile_now()
        raise HTTPException(status_code=500, detail=str(e))


def _llama_model_idle(model_id: str) -> bool:
    """True when /v1/models lists model_id with an explicit status outside
    loaded/loading/sleeping."""
    st = (_llama_fetch_model_entries().get(model_id) or {}).get("status")
    return isinstance(st, dict) and st.get("value") not in _LLAMA_BUSY_STATUSES


def llama_unload_endpoint(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    model_id = body.get("model")
    if not model_id:
        raise HTTPException(status_code=400, detail="model required")
    api = _llama_effective_api_url().rstrip("/")
    try:
        resp = requests.post(f"{api}/models/unload", json={"model": model_id}, timeout=15)
        body_resp = _json_or_raw(resp)
    except Exception as e:
        reconcile_now()
        return {"ok": False, "error": str(e)}
    reconcile_now()
    if not resp.ok:
        if _llama_model_idle(model_id):
            return {"ok": True, "already_unloaded": True, "response": body_resp}
        return {"ok": False,
                "error": f"llama-server returned HTTP {resp.status_code}",
                "response": body_resp}
    if not _llama_wait_unloaded(api):
        return {"ok": False, "error": "model instance did not unload in time",
                "response": body_resp}
    return {"ok": True, "response": body_resp}


def llama_config_get(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    try:
        return _llama_ini_to_dict(_llama_read_ini())
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def llama_config_post(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    try:
        _llama_write_ini(body)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def llama_config_delete(
    model_id: str,
    delete_cache: bool = Query(default=False),
    authorization: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    try:
        deleted_files: list[str] = []
        cache_error: "Optional[str]" = None
        if delete_cache:
            try:
                deleted_files, cache_error = _delete_quant_from_hf_cache(model_id)
            except Exception as e:
                cache_error = str(e)
        cp = _llama_read_ini()
        if cp.has_section(model_id):
            cp.remove_section(model_id)
            with open(_llama_effective_presets_path(), "w") as f:
                cp.write(f)
        return {"ok": True, "deleted_files": deleted_files, "cache_error": cache_error}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _hf_cli_cmd() -> list[str]:
    """Argv prefix for the hf CLI: configured/PATH/user binary, else the agent itself."""
    configured = _require_ctx().config.HF_CLI_PATH
    if configured:
        return [configured]
    found = shutil.which("hf")
    if found:
        return [found]
    user_bin = os.path.expanduser("~/.local/bin/hf")
    if os.path.isfile(user_bin):
        return [user_bin]
    if getattr(sys, "frozen", False):
        return [sys.executable, "--hf-cli"]
    return [sys.executable, str(Path(__file__).resolve().parents[1] / "llm-systems-agent.py"), "--hf-cli"]


def llama_download_endpoint(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    repo = (body.get("repo") or "").strip()
    patterns = body.get("patterns") or []
    include = (body.get("include") or "").strip()
    dry_run = bool(body.get("dry_run", False))
    if not repo:
        raise HTTPException(status_code=400, detail="repo required")
    if not _hf_repo_valid(repo):
        raise HTTPException(status_code=400, detail="invalid repo format — expected owner/repo")
    cmd = [*_hf_cli_cmd(), "download", repo]
    all_patterns = list(patterns)
    if include and f"*{include}*" not in all_patterns:
        all_patterns.append(f"*{include}*")
    for p in all_patterns:
        cmd += ["--include", p]
    if dry_run:
        cmd.append("--dry-run")
        cmd += ["--format", "json"]
    else:
        # Pin 'human' so hf keeps progress bars on (default 'auto' disables them here).
        cmd += ["--format", "human"]
    if not _llama_queue_command(cmd, dry_run=dry_run):
        raise HTTPException(status_code=409, detail="Another operation is in progress")
    return {"ok": True}


def llama_download_cancel(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    """SIGTERM the active hf download/cache process, SIGKILL after grace window."""
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    global _dl_cancelled
    proc = _dl_proc
    if proc is None or proc.poll() is not None:
        return {"ok": False, "error": "no active download"}
    _dl_cancelled = True
    try:
        proc.terminate()
    except Exception as e:
        return {"ok": False, "error": f"terminate failed: {e}"}
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        with best_effort("download cancel: kill proc", log=log):
            proc.kill()
        with best_effort("download cancel: reap proc", log=log):
            proc.wait(timeout=2)
    return {"ok": True, "pid": proc.pid, "rc": proc.returncode}


def llama_download_stream(
    authorization: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
) -> StreamingResponse:
    _require_ctx().check_stream_auth(authorization, token, "/llama/download/stream")
    _llama_check_enabled()

    def generate() -> Iterator[bytes]:
        while True:
            try:
                msg = _dl_queue.get(timeout=30)
                yield f"data: {json.dumps(msg)}\n\n".encode()
                if msg.get("type") == "done":
                    break
            except _queue_lib.Empty:
                yield b'data: {"type":"keepalive"}\n\n'

    if not stream_pool.POOL.try_acquire():
        raise HTTPException(status_code=503, detail="agent at stream capacity; retry shortly")
    return StreamingResponse(
        stream_pool.guarded_async(generate()),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _build_put(msg: dict[str, Any]) -> None:
    """Bounded enqueue; drops oldest on overflow."""
    try:
        _build_queue.put_nowait(msg)
    except _queue_lib.Full:
        try: _build_queue.get_nowait()
        except _queue_lib.Empty: pass
        try: _build_queue.put_nowait(msg)
        except _queue_lib.Full: pass


def _build_summary_rows(iplan, method: str, opts: dict, cfg, bin_cfg: str) -> list:
    """Short what-is-about-to-run lines shown instead of the raw command list."""
    rows = [f"method: {iplan.label}"]
    if method == "source":
        rows.append(f"backend: {(opts.get('backend') or 'cpu').strip().lower()}")
        rows.append(f"ref: {(opts.get('git_ref') or 'master').strip()}")
        rows.append(f"jobs: {opts.get('jobs') or (os.cpu_count() or 1)}")
    try:
        rows.append(f"build dir: {llama_install._build_root(cfg)}")
    except Exception:
        pass  # best-effort: the build-root row is informational
    if llama_upgrade.should_upgrade_in_place(method, opts) and bin_cfg:
        rows.append(f"installs to: {os.path.dirname(bin_cfg)} (in place)")
    elif bin_cfg:
        rows.append(f"configured binary: {bin_cfg}")
    rows.append(f"steps: {len(iplan.steps)}")
    return rows


def _llama_build_check_current(cfg, method: str, opts: dict, bin_cfg: str) -> dict:
    """#930: whether a source build would rebuild the commit already installed.
    A missing tool the upstream build supplies outvotes a matching commit."""
    if method != "source" or not bin_cfg:
        return {"up_to_date": False, "reason": ""}
    if not llama_upgrade.should_upgrade_in_place(method, opts):
        return {"up_to_date": False,
                "reason": "in-place install is off, so the build is staged rather than compared"}
    dest = os.path.dirname(bin_cfg)
    missing = [t for t in llama_upgrade.DEPENDENT_TOOLS
               if not os.path.exists(os.path.join(dest, t))]
    if missing:
        return {"up_to_date": False,
                "reason": f"rebuilding to restore missing tool(s): {', '.join(missing)}"}
    marker = llama_upgrade.read_build_marker(dest)
    probe = llama_install.installed_build_id(bin_cfg) or {}
    commit = probe.get("commit") or marker.get("commit") or ""
    out = llama_install.source_up_to_date(opts, commit, marker.get("backend"))
    if not commit and probe.get("text"):
        out["reason"] = f"{out['reason']} — {probe['text']}"
    out["version"] = probe.get("version")
    return out


def _llama_build_worker(force: bool = False) -> None:
    global _build_running
    rc = 1
    resolved = None
    removed_tools: list = []
    report: dict[str, Any] = {}
    warnings: list = []
    started = time.time()
    cfg = _require_ctx().config
    method = (getattr(cfg, "LLAMA_BUILD_METHOD", "") or "custom_script")
    opts = getattr(cfg, "LLAMA_BUILD_OPTS", None) or {}
    bin_cfg = _llama_live_binary()
    unit = _llama_effective_unit() or "llama_server.service"
    try:
        try:
            iplan = llama_install.plan(method, opts, cfg)
        except llama_install.InstallError as e:
            _build_put({"type": "line", "data": f"[error] {e}", "text": f"[error] {e}"})
            rc = 2
            report = {"action": "failed", "method": method, "error": str(e)}
            return
        rows = _build_summary_rows(iplan, method, opts, cfg, bin_cfg)
        joined = " && ".join(" ".join(s) for s in iplan.steps)
        _build_put({"type": "start", "cmd": joined, "method": iplan.label, "summary": rows})

        def emit(line: str) -> None:
            if isinstance(line, str) and line.startswith("[warn]") and len(warnings) < 8:
                warnings.append(line[7:].strip())
            _build_put({"type": "line", "data": line, "text": line})

        if not force:
            cur = _llama_build_check_current(cfg, method, opts, bin_cfg)
            if cur.get("up_to_date"):
                emit(f"[ok] already up to date — {cur.get('reason')}")
                emit("nothing to build; use Rebuild anyway to force a full build")
                rc, resolved = 0, bin_cfg
                report = {"action": "up to date", "method": iplan.label, "binary": bin_cfg,
                          "commit": (cur.get("remote") or "")[:8], "ref": cur.get("ref"),
                          "version": cur.get("version"),
                          "backend": cur.get("backend"), "skipped_build": True}
                return
            elif cur.get("reason"):
                emit(f"[info] building: {cur['reason']}")
        rc, resolved = llama_install.run_install(iplan, emit=emit)
        if rc == 0:
            if llama_upgrade.should_upgrade_in_place(method, opts) and bin_cfg and resolved:
                try:
                    br = str(llama_install._build_root(cfg))
                except Exception as e:
                    emit(f"[warn] could not resolve build root: {e}; tarball cleanup skipped")
                    br = None
                try:
                    retain = int(opts.get("backup_retain", 2))
                except (TypeError, ValueError):
                    emit(f"[warn] backup_retain {opts.get('backup_retain')!r} is not an integer; using 2")
                    retain = 2
                res = llama_upgrade.upgrade_in_place(
                    resolved, bin_cfg, build_root=br, unit=unit,
                    agent_user=getattr(cfg, "AGENT_USER", "") or "",
                    retain=retain, emit=emit,
                )
                removed_tools = list(res.removed or [])
                if res.ok:
                    resolved = res.target or bin_cfg
                    probe = llama_install.installed_build_id(resolved) or {}
                    commit = probe.get("commit") or ""
                    if commit:
                        llama_upgrade.write_build_marker(
                            os.path.dirname(bin_cfg), commit=commit,
                            backend=(opts.get("backend") or "cpu").strip().lower(),
                            method=method)
                    report = {"action": "up to date" if res.skipped else "upgraded",
                              "method": iplan.label, "binary": resolved, "commit": commit[:8],
                              "version": probe.get("version"),
                              "swapped": list(res.swapped or []), "removed": removed_tools,
                              "backup": res.backup_dir,
                              "restart": f"systemctl restart {unit}" if res.swapped else ""}
                    # Clean build artifacts after a real swap, or after a
                    # release_binary no-op (its re-extracted dir is disposable).
                    if not res.skipped or method == "release_binary":
                        try:
                            llama_install.cleanup_after_inplace(cfg, method, emit=emit)
                        except Exception as e:
                            emit(f"[warn] post-upgrade cleanup failed: {e}")
                else:
                    rc = 3
                    report = {"action": "failed", "method": iplan.label, "error": res.message}
            elif resolved and bin_cfg and resolved != bin_cfg:
                warn = (f"[warn] llama-server installed at {resolved}; the service runs "
                        f"{bin_cfg} — point LLAMA_BIN (or the service) at the new binary and restart {unit} to run it")
                _build_put({"type": "line", "data": warn, "text": warn})
    except FileNotFoundError as e:
        rc = 127
        _build_put({"type": "line", "data": f"[error] {e}", "text": f"[error] {e}"})
    except Exception as e:
        rc = rc or 1
        log.error("_llama_build_worker error: %s", e, exc_info=True)
        _build_put({"type": "line", "data": f"[error] {e}", "text": f"[error] {e}"})
    finally:
        if not report:
            report = {"action": "built" if rc == 0 else "failed",
                      "method": method, "binary": resolved}
        report.setdefault("removed", removed_tools)
        report["warnings"] = warnings
        report["elapsed_s"] = round(time.time() - started, 1)
        _build_put({"type": "done", "ok": rc == 0, "rc": rc, "method": method, "path": resolved,
                    "report": report})
        with _build_lock:
            _build_running = False


def _llama_live_binary() -> str:
    """LLAMA_BIN when set, else the binary the llama unit's ExecStart runs, else the detected one."""
    cfg_bin = (getattr(_require_ctx().config, "LLAMA_BIN", "") or "").strip()
    if cfg_bin:
        return cfg_bin
    try:
        tokens = shlex.split(llama_unit_info().get("exec_start") or "")
    except Exception as e:
        log.debug("llama live binary: unit info failed: %s", e)
        tokens = []
    return (tokens[0] if tokens else "") or str(_detected.get("binary") or "")


def _binary_package(path: str) -> str:
    """Name of the deb/rpm package that owns path, else ''."""
    real = os.path.realpath(path)
    for cmd in (["dpkg", "-S", real], ["rpm", "-qf", real]):
        if shutil.which(cmd[0]) is None:
            continue
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            continue
        out = (res.stdout or "").strip().splitlines()
        if res.returncode == 0 and out:
            return out[0].split(":")[0].strip() if cmd[0] == "dpkg" else out[0].strip()
    return ""


def _build_refusal() -> Optional[str]:
    """Why an update from here cannot replace the live llama-server, else None."""
    b = _llama_live_binary()
    if not b:
        return None
    pkg = _binary_package(b)
    if pkg:
        return (f"llama-server on this computer comes from the {pkg} package. "
                "Update it with the package manager (apt upgrade / dnf upgrade) instead.")
    if "/homebrew/" in b or "/linuxbrew/" in b:
        return "llama-server on this computer was installed by Homebrew. Run brew upgrade llama.cpp there instead."
    cfg = _require_ctx().config
    in_place = llama_upgrade.should_upgrade_in_place(getattr(cfg, "LLAMA_BUILD_METHOD", "") or "custom_script",
                                                     getattr(cfg, "LLAMA_BUILD_OPTS", None) or {})
    if in_place and not os.access(os.path.dirname(os.path.realpath(b)), os.W_OK):
        return (f"llama-server on this computer is at {b}, in a folder the agent user cannot write. "
                "Update it the way it was installed, or make that folder writable by the agent user and retry.")
    return None


def llama_build(body: Optional[dict] = None,
                authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    global _build_running
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    force = bool((body or {}).get("force"))
    why = _build_refusal()
    if why:
        return _json_reply(409, {"ok": False, "reason": "binary-not-ours", "detail": why})
    with _build_lock:
        if _build_running:
            raise HTTPException(status_code=409, detail="A build is already running")
        if _switch_lock.locked():
            raise HTTPException(status_code=409, detail="A build switch is running")
        while not _build_queue.empty():
            try: _build_queue.get_nowait()
            except _queue_lib.Empty: break
        _build_running = True
    threading.Thread(target=_llama_build_worker, args=(force,), daemon=True).start()
    return {"ok": True, "force": force}


def llama_build_stream(
    authorization: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
) -> StreamingResponse:
    _require_ctx().check_stream_auth(authorization, token, "/llama/build/stream")
    _llama_check_enabled()

    def generate() -> Iterator[bytes]:
        while True:
            try:
                msg = _build_queue.get(timeout=30)
                yield f"data: {json.dumps(msg)}\n\n".encode()
                if msg.get("type") == "done":
                    break
            except _queue_lib.Empty:
                yield b'data: {"type":"keepalive"}\n\n'

    if not stream_pool.POOL.try_acquire():
        raise HTTPException(status_code=503, detail="agent at stream capacity; retry shortly")
    return StreamingResponse(
        stream_pool.guarded_async(generate()),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def llama_cache_list(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    env = dict(os.environ)
    env["FORCE_COLOR"] = "0"
    try:
        out = subprocess.check_output(
            [*_hf_cli_cmd(), "cache", "list", "--format", "json"],
            text=True, timeout=30, close_fds=True,
            stderr=subprocess.STDOUT, env=env,
        )
        try:
            data = json.loads(out)
        except Exception:
            return {"ok": True, "data": [], "raw": out}
        return {"ok": True, "data": data if isinstance(data, list) else [data]}
    except subprocess.CalledProcessError as e:
        return {"ok": True, "data": [], "raw": getattr(e, "output", str(e))}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def llama_cache_gguf(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    try:
        return {"ok": True, "data": cached_models()}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def llama_cache_prune(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    if not _llama_queue_command([*_hf_cli_cmd(), "cache", "prune"], stdin_input=b"y\n"):
        raise HTTPException(status_code=409, detail="Another operation is in progress")
    _cached_models_invalidate()
    return {"ok": True}


def llama_cache_rm(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    repo_id = (body.get("repo") or "").strip()
    if not repo_id:
        raise HTTPException(status_code=400, detail="repo required")
    if not _hf_repo_valid(repo_id):
        raise HTTPException(status_code=400, detail="invalid repo format — expected owner/repo")
    if not _llama_queue_command(
        [*_hf_cli_cmd(), "cache", "rm", "model/" + repo_id],
        stdin_input=b"y\n",
    ):
        raise HTTPException(status_code=409, detail="Another operation is in progress")
    _cached_models_invalidate()
    return {"ok": True}


def llama_hf_trending(
    authorization: Optional[str] = Header(default=None),
    limit: int = 10,
    min_b: str = "27B",
    max_b: str = "35B",
    sort: str = "trending",
) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    limit = max(1, min(50, int(limit)))
    if not re.fullmatch(r"\d{1,4}B", str(min_b) or ""):
        min_b = "27B"
    if not re.fullmatch(r"\d{1,4}B", str(max_b) or ""):
        max_b = "35B"
    if sort not in ("trending", "downloads", "newest"):
        sort = "trending"
    # The Hub API sorts "downloads" by the 30-day count and "createdAt" by raw
    # creation time (all just-pushed empty repos), so: downloads re-ranks the
    # fetched rows by all-time count, and newest sorts a trending pool by
    # creation date and slices to the requested limit.
    pool = 100 if sort == "newest" else limit
    sort_key = "downloads" if sort == "downloads" else "trending_score"
    env = dict(os.environ)
    env["FORCE_COLOR"] = "0"
    try:
        out = subprocess.check_output(
            [*_hf_cli_cmd(), "models", "ls",
             "--sort", sort_key,
             "--limit", str(pool),
             "--format", "json",
             "--expand", "author,downloadsAllTime,trendingScore,createdAt,lastModified",
             "--num-parameters", f"min:{min_b},max:{max_b}"],
            text=True, timeout=30, close_fds=True,
            stderr=subprocess.DEVNULL, env=env,
        )
        try:
            data = json.loads(out)
        except Exception:
            return {"ok": False, "error": "Failed to parse JSON", "raw": out}
        data = data if isinstance(data, list) else [data]
        if sort == "downloads":
            data.sort(key=lambda m: (m or {}).get("downloads_all_time") or 0, reverse=True)
        elif sort == "newest":
            data.sort(key=lambda m: str((m or {}).get("created_at") or ""), reverse=True)
            data = data[:limit]
        return {"ok": True, "data": data}
    except subprocess.CalledProcessError as e:
        return {"ok": False, "error": getattr(e, "output", str(e))}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _bench_put(msg: dict) -> None:
    """Append to the per-run replay buffer and wake any waiting streams."""
    with _bench_cond:
        _bench_replay.append(msg)
        _bench_cond.notify_all()


def _bench_get_hf_arg(model_id: str) -> "Optional[str]":
    try:
        cp = _llama_read_ini()
        if cp.has_section(model_id):
            sec = cp[model_id]
            repo = sec.get("hf-repo") or sec.get("--hf-repo")
            quant = sec.get("hf-file") or sec.get("--hf-file")
            if repo:
                return f"{repo}:{quant}" if quant else repo
    except Exception as e:
        log.warning("bench hf arg lookup failed: %s", e)
    if "/" in model_id:
        return model_id
    return None


def _bench_parse_row(row: dict, tool: str):
    """(gen_tps, ppt_tps, pg_tps) for one JSONL row; all None when not a result row."""
    if not isinstance(row, dict) or tool != "llama-bench":
        return (None, None, None)
    ts_val = row.get("avg_ts") or row.get("t_s")
    if ts_val is None:
        return (None, None, None)
    n_p = int(row.get("n_prompt", 0) or 0)
    n_g = int(row.get("n_gen", 0) or 0)
    if n_p > 0 and n_g == 0: return (None, float(ts_val), None)
    if n_g > 0 and n_p == 0: return (float(ts_val), None, None)
    if n_p > 0 and n_g > 0:  return (None, None, float(ts_val))
    return (None, None, None)


def _validate_builds(raw) -> "list[str]":
    """Real paths of the picked llama-server builds: deduplicated, at most 8, each listed and runnable."""
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(p, str) for p in raw):
        raise HTTPException(status_code=400, detail="builds must be a list")
    if raw and llama_inventory.cached() is None:
        ctx = _require_ctx()
        llama_inventory.scan(ctx.config, llama_install.installed_build_id,
                             str(llama_install._build_root(ctx.config)), _llama_seen_builds_file(),
                             plain_check=_switch_preflight, live_bin=_llama_live_binary())
    out: list = []
    for p in raw:
        row = llama_inventory.listed_build(p.strip()) if p.strip() else None
        if not row or not row.get("ok"):
            raise HTTPException(status_code=400, detail=f"build not in the list or not runnable: {p}")
        if row["path"] not in out:
            out.append(row["path"])
    if len(out) > 8:
        raise HTTPException(status_code=400, detail="at most 8 builds")
    return out


def _build_env(bin_path: str) -> "tuple[dict, str]":
    """(environment, working directory) for running a build's tools: its own folder leads the library path."""
    d = os.path.dirname(bin_path)
    env = os.environ.copy()
    existing = env.get("LD_LIBRARY_PATH", "")
    env["LD_LIBRARY_PATH"] = f"{d}:{existing}" if existing else d
    return env, d


def _bench_tool_path(tool: str, bin_path: "Optional[str]" = None) -> "tuple[str, bool]":
    """Resolve a benchmark tool: beside bin_path only when given, else beside LLAMA_BIN
    with a PATH fallback. Returns (path, found); path is the sibling location when not found."""
    if bin_path:
        sibling = Path(bin_path).parent / tool
        return str(sibling), sibling.exists()
    if not _require_ctx().config.LLAMA_BIN:
        raise RuntimeError("LLAMA_BIN not configured")
    sibling = Path(_require_ctx().config.LLAMA_BIN).parent / tool
    if sibling.exists():
        return str(sibling), True
    found = shutil.which(tool)
    if found:
        return found, True
    return str(sibling), False


def _bench_run_one(model_id: str, tool: str, switches: list, env: dict,
                   bin_path: "Optional[str]" = None, store_id: "Optional[str]" = None) -> None:
    global _bench_proc, _bench_pgid
    tag = {"build": llama_inventory._build_name(bin_path), "build_path": bin_path} if bin_path else {}
    # Each build of a builds run is its own ledger row: the first keeps the run id, later ones get -N.
    store_id = store_id or _bench_replay.run_id
    if bin_path:
        tag["stored_run_id"] = store_id
    try:
        tool_path, found = _bench_tool_path(tool, bin_path) if bin_path else _bench_tool_path(tool)
    except Exception as e:
        _bench_put({"type": "model_done", "model_id": model_id, "ok": False, "error": str(e), **tag})
        return
    if not found:
        where = f"beside the build ({tool_path})" if bin_path else f"beside LLAMA_BIN ({tool_path}) or on PATH"
        _bench_put({"type": "model_done", "model_id": model_id, "ok": False,
                    "error": f"{tool} not found {where}", **tag})
        return
    hf_arg = _bench_get_hf_arg(model_id)
    if not hf_arg:
        _bench_put({"type": "model_done", "model_id": model_id, "ok": False,
                    "error": f"no HF reference found for {model_id}", **tag})
        return
    jsonl_flags = ["-o", "jsonl"]
    energy = _bl.PowerIntegrator(_live_power_w)
    tokens_total = 0
    cmd = [tool_path]
    for sw in switches or []:
        flag = (sw.get("flag") or "").strip()
        if not flag:
            continue
        cmd.append(flag)
        val = sw.get("value")
        if val is not None and str(val).strip() != "":
            cmd.append(str(val))
    cmd += ["-hf", hf_arg]
    cmd += jsonl_flags
    _bench_put({"type": "model_start", "model_id": model_id,
                "cmd": " ".join(str(c) for c in cmd), **tag})
    cond = None
    with best_effort("bench: conditions start", log=log):
        facts = _conditions_facts(model_id, bench_cmd=cmd, bin_path=bin_path) if bin_path \
            else _conditions_facts(model_id, bench_cmd=cmd)
        cond = run_conditions.start(facts, *run_conditions.samples())
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL, text=True, bufsize=1,
        close_fds=True, env=env, start_new_session=True,
        **({"cwd": os.path.dirname(bin_path)} if bin_path else {}),
    )
    _bench_proc = proc
    try: _bench_pgid = os.getpgid(proc.pid)
    except Exception: _bench_pgid = None
    stopped = False

    try:
        energy.start()
        latest_gen = None
        latest_ppt = None
        latest_pg = None
        result_rows: list = []

        def _drain_stderr():
            with best_effort("bench: drain subprocess stderr", log=log):
                for line in iter(proc.stderr.readline, ""):
                    if not line: break
                    txt = _BENCH_ANSI_RE.sub("", line.rstrip("\n"))
                    if txt:
                        _bench_put({"type": "line", "model_id": model_id, "text": txt})
        threading.Thread(target=_drain_stderr, daemon=True).start()

        for raw in iter(proc.stdout.readline, ""):
            if _bench_cancel_event.is_set():
                break
            if not raw:
                break
            line = _BENCH_ANSI_RE.sub("", raw.rstrip("\n"))
            if not line:
                continue
            _bench_put({"type": "line", "model_id": model_id, "text": line})
            try:
                row = json.loads(line)
            except Exception:
                continue
            try:
                gen_tps, ppt_tps, pg_tps = _bench_parse_row(row, tool)
                if gen_tps is None and ppt_tps is None and pg_tps is None:
                    continue
                result_row = {
                    "n_prompt": int(row.get("n_prompt", 0) or 0),
                    "n_gen":    int(row.get("n_gen", 0) or 0),
                    "n_depth":  int(row.get("n_depth", 0) or 0),
                    "n_batch":  int(row.get("n_batch", 0) or 0),
                    "n_ubatch": int(row.get("n_ubatch", 0) or 0),
                    "avg_ts":   float(row.get("avg_ts", 0) or 0),
                    "type_k":   str(row.get("type_k") or ""),
                    "type_v":   str(row.get("type_v") or ""),
                }
                s = row.get("samples_ns")
                reps = len(s) if isinstance(s, list) and s else 1
            except (TypeError, ValueError):
                continue
            if gen_tps is not None: latest_gen = gen_tps
            if ppt_tps is not None: latest_ppt = ppt_tps
            if pg_tps is not None: latest_pg = pg_tps
            result_rows.append(result_row)
            tokens_total += (result_row["n_prompt"] + result_row["n_gen"]) * reps
            _bench_put({"type": "result", "model_id": model_id,
                        "gen_tps": gen_tps, "ppt_tps": ppt_tps, "pg_tps": pg_tps,
                        **result_row, **tag})

        proc.wait()
        _bench_proc = None
        wh, src = energy.stop()
        stopped = True
        conditions = None
        with best_effort("bench: conditions finish", log=log):
            conditions = run_conditions.finish(cond, *run_conditions.samples()) if cond else None
        wh_per_ktok = (wh / (tokens_total / 1000.0)) if wh is not None and tokens_total > 0 else None
        cancelled = _bench_cancel_event.is_set()
        mx = _shared.bench_maxes(result_rows)
        measured = any(v is not None for v in mx.values())
        _bench_put({"type": "model_done", "model_id": model_id,
                    "ok": (not cancelled) and proc.returncode == 0,
                    "rc": proc.returncode, "cancelled": cancelled,
                    "last_gen_tps": latest_gen, "last_ppt_tps": latest_ppt,
                    "last_pg_tps": latest_pg, "results": result_rows,
                    "max_gen_tps": mx["gen"], "max_ppt_tps": mx["ppt"],
                    "max_pg_tps": mx["pg"], "run_id": _bench_replay.run_id,
                    "energy_wh": wh, "energy_source": src,
                    "wh_per_ktok": wh_per_ktok, "tokens": tokens_total,
                    "conditions": conditions, **tag})
        _shared.post_tool_run(
            _require_ctx(), "benchmark", "llama", store_id, model_id,
            measured, {"gen_tps": mx["gen"], "ppt_tps": mx["ppt"],
                       "pg_tps": mx["pg"], "bench_tool": tool,
                       "wh_per_ktok": wh_per_ktok,
                       "switches": _shared.switch_map(switches),
                       **({"build_name": tag["build"]} if bin_path else {})},
            conditions=conditions)
    finally:
        if not stopped:
            energy.stop()


def _bench_run_all(model_ids: list, tool: str, switches: list, builds: "Optional[list]" = None):
    global _bench_active, _bench_proc
    _bench_cancel_event.clear()
    try:
        # llama-bench owns the GPU for this run; restored in finally.
        _perf_job_set("awake", _bench_put, "bench")
        env = os.environ.copy()
        parent = str(Path(_require_ctx().config.LLAMA_BIN).parent) if _require_ctx().config.LLAMA_BIN else ""
        existing = env.get("LD_LIBRARY_PATH", "")
        if parent:
            env["LD_LIBRARY_PATH"] = f"{parent}:{existing}" if existing else parent
        runs = builds or [None]
        for bi, bpath in enumerate(runs):
            if bpath and len(runs) > 1 and not _bench_cancel_event.is_set():
                _bench_put({"type": "build_start", "build": llama_inventory._build_name(bpath),
                            "path": bpath, "index": bi, "total": len(runs)})
            for mid in model_ids:
                if _bench_cancel_event.is_set():
                    break
                if bpath:
                    sid = _bench_replay.run_id if bi == 0 else f"{_bench_replay.run_id}-{bi + 1}"
                    _bench_run_one(mid, tool, switches, _build_env(bpath)[0], bin_path=bpath, store_id=sid)
                else:
                    _bench_run_one(mid, tool, switches, env)
            if _bench_cancel_event.is_set():
                break
        cancelled = _bench_cancel_event.is_set()
        _bench_put({"type": "done", "ok": not cancelled, "cancelled": cancelled,
                    "count": len(model_ids) * len(runs)})
    except Exception as e:
        log.error("bench run error: %s", e, exc_info=True)
        _bench_put({"type": "done", "ok": False, "error": str(e)})
    finally:
        with best_effort("bench: restore sleep perf mode", log=log):
            _perf_job_set("sleep", _bench_put, "bench")
        _bench_proc = None
        with _bench_lock:
            _bench_active = False


def llama_bench_run(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    global _bench_active
    model_ids = body.get("model_ids") or []
    if isinstance(model_ids, str):
        model_ids = [model_ids]
    model_ids = [str(m).strip() for m in model_ids if str(m).strip()]
    if not model_ids:
        raise HTTPException(status_code=400, detail="model_ids required")
    tool = (body.get("tool") or "").strip()
    if tool != "llama-bench":
        raise HTTPException(status_code=400, detail="invalid tool")
    switches = body.get("switches") or []
    if not isinstance(switches, list):
        raise HTTPException(status_code=400, detail="switches must be a list")
    builds = _validate_builds(body.get("builds"))
    with _bench_lock:
        if _bench_active or _autotune_active:
            return {"ok": False, "error": "Another benchmark or autotune is in progress"}
        if _switch_lock.locked():
            return {"ok": False, "error": "A build switch is running"}
        _bench_active = True
        # Reset the buffer before the lock drops: a stream landing between
        # active=True and start_run would replay the prior run's stale done.
        with _bench_cond:
            _bench_replay.start_run(uuid.uuid4().hex[:12])
    threading.Thread(target=_bench_run_all,
                     args=(model_ids, tool, switches, builds), daemon=True).start()
    return {"ok": True}


def llama_bench_stream(
    authorization: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
    last_event_id: Optional[str] = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse:
    _require_ctx().check_stream_auth(authorization, token, "/llama/bench/stream")
    _llama_check_enabled()
    return _shared.bench_replay_sse(
        _bench_replay, _bench_cond, lambda: _bench_active, last_event_id)


def _pkill_strays(patterns: list[str], what: str) -> dict[str, Any]:
    """pkill -9 each pattern, reporting honestly: rc 0/1 ok, rc >=2 or exception is a failure."""
    failures: list[str] = []
    for pat in patterns:
        try:
            rc = subprocess.run(['pkill', '-9', '-f', pat], capture_output=True, timeout=3).returncode
        except Exception as e:
            log.warning("%s: pkill -f %s failed to run: %s", what, pat, e)
            failures.append(f"{pat}: {e}")
            continue
        if rc >= 2:
            log.warning("%s: pkill -f %s exited %d", what, pat, rc)
            failures.append(f"{pat}: rc={rc}")
    if failures:
        return {"ok": False, "error": "pkill failed: " + "; ".join(failures)}
    return {"ok": True}


def llama_bench_cancel(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    return _bench_cancel_impl(['llama-bench'])


def _bench_cancel_impl(strays: list) -> dict[str, Any]:
    """Cancel the tracked benchmark process group; strays are pkill'd when nothing is tracked."""
    _bench_cancel_event.set()
    proc, pgid = _bench_proc, _bench_pgid
    if proc is None:
        res = _pkill_strays(strays, "bench cancel") if strays else {"ok": True}
        if res["ok"]:
            res["msg"] = "no tracked benchmark process"
        return res
    try:
        if pgid is not None:
            # tolerate the group already being gone
            try: os.killpg(pgid, signal.SIGTERM)
            except ProcessLookupError: pass
        try: proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            if pgid is not None:
                try:
                    # force-kill; tolerate the group already being gone
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except Exception as e:
                    log.warning("bench cancel: killpg SIGKILL failed: %s", e)
        with best_effort("bench cancel: pkill HIP/ROCm child procs", log=log):
            subprocess.run(['pkill', '-9', '-f', 'llama-bench'], capture_output=True, timeout=3)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            log.warning("bench cancel: process %s survived SIGKILL", proc.pid)
            return {"ok": False, "error": "benchmark process did not terminate"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True}


# Kept under the manager's 35s proxy budget for /api/benchmark/perf-mode.
_MANUAL_SWITCH_TIMEOUT_S = 25.0


def llama_bench_perf_mode(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    """Manual Performance / Powersave hold, or 'auto' to hand the host back to the policy."""
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    mode = (body.get("mode") or "").strip()
    if mode not in ("performance", "powersave", "auto"):
        return {"ok": False, "error": "mode must be 'performance', 'powersave' or 'auto'"}
    cfg = _require_ctx().config
    arb = power_arbiter.get()
    if arb.mode == "disabled":
        return {**power_snapshot(), "ok": False, "mode": mode, "unit": None, "outcome": "skipped",
                "error": "perf controller disabled on this agent (PERF_CONTROLLER_ENABLED)"}
    if mode == "auto":
        arb.release("manual")
        return {**power_snapshot(fresh=True), "ok": True, "mode": "auto", "unit": None,
                "outcome": "released", "error": None}
    unit = cfg.PERF_TARGET_AWAKE if mode == "performance" else cfg.PERF_TARGET_SLEEP
    if arb.mode == "observe":
        return {**power_snapshot(), "ok": False, "mode": mode, "unit": unit, "outcome": "skipped",
                "error": "power arbiter is in observe mode (perf units or sudoers missing) "
                         "— state is reported but never switched"}
    res = arb.request(mode, "manual", timeout=_MANUAL_SWITCH_TIMEOUT_S)
    if res["outcome"] == "failed":
        return {**power_snapshot(), "ok": False, "mode": mode, "unit": unit,
                "outcome": "failed", "error": res.get("error") or "switch failed"}
    return {**power_snapshot(), "ok": True, "mode": mode, "unit": unit,
            "outcome": res["outcome"], "error": res.get("error")}


# ── Live benchmark (speed-bench, #879) ────────────────────────────────────

def _live_power_w() -> "tuple[Optional[float], Optional[str]]":
    """(watts, source): PSU wall power from liquidctl, else GPU power."""
    with best_effort("live power: liquidctl psu", log=log):
        from collectors.liquidctl import get_liquidctl_cached  # type: ignore
        psu = (get_liquidctl_cached() or {}).get("psu") or {}
        est = psu.get("Estimated input power")
        if isinstance(est, dict) and isinstance(est.get("value"), (int, float)):
            return float(est["value"]), "psu"
    with best_effort("live power: gpu", log=log):
        gpu = collect_gpu() or {}
        v = gpu.get("power_watts")
        if isinstance(v, (int, float)):
            return float(v), "gpu"
    return None, None


def _bench_live_root() -> Path:
    """Root holding the vendored bench assets: the configured install dir."""
    inst = (getattr(_require_ctx().config, "AGENT_INSTALL_DIR", "") or "").strip()
    return Path(inst) if inst else Path(__file__).resolve().parents[1]


def _bench_live_server() -> dict:
    """Running-server snapshot for the live bench: models, loaded id, slots, spec settings."""
    base = (_llama_effective_api_url() or "").rstrip("/")
    out: dict = {"up": False, "url": base, "models": [], "loaded_id": None,
                 "slots_idle": 0, "slots_total": 0, "spec": None}
    if not base:
        return out
    try:
        resp = requests.get(f"{base}/v1/models", timeout=2)
    except Exception:
        return out
    if not resp.ok:
        return out
    out["up"] = True
    for m in (resp.json() or {}).get("data", []) or []:
        st = m.get("status", {})
        sv = st.get("value") if isinstance(st, dict) else None
        out["models"].append({"id": m.get("id"), "status": sv or "unknown"})
        if sv in ("loaded", "sleeping") and not out["loaded_id"]:
            out["loaded_id"] = m.get("id")
    with best_effort("live bench: /slots probe", log=log):
        slots = requests.get(f"{base}/slots", timeout=2).json()
        if isinstance(slots, list):
            out["slots_total"] = len(slots)
            out["slots_idle"] = sum(1 for s in slots if not s.get("is_processing"))
    with best_effort("live bench: /props probe", log=log):
        props = requests.get(f"{base}/props", timeout=2).json() or {}
        gs = props.get("default_generation_settings") or {}
        spec = gs.get("speculative") or {}
        if isinstance(spec, dict) and spec:
            out["spec"] = {"n_min": spec.get("n_min"), "n_max": spec.get("n_max"), "p_min": spec.get("p_min")}
    return out


_SAMPLING_KEYS = ("temperature", "top_k", "top_p", "min_p", "repeat_penalty", "seed")
_QUANT_RE = re.compile(r"[-_.](I?Q\d(?:_[A-Z0-9]+)*|BF16|F16|F32)$", re.IGNORECASE)


def _props_for(model_id: str) -> dict:
    """GET /props of the llama server for one model; {} when unreachable."""
    base = (_llama_effective_api_url() or "").rstrip("/")
    with best_effort("run conditions: /props probe", log=log):
        props = requests.get(f"{base}/props", params={"model": model_id, "autoload": "0"}, timeout=2).json()
        if isinstance(props, dict):
            return props
    return {}


def _gpu_label() -> "tuple[Optional[str], Optional[str]]":
    """(label, driver) of this host's GPUs from the collector."""
    return run_conditions.gpu_label_from(collect_gpu())


def _quant_from_path(path: "Optional[str]") -> "Optional[str]":
    """Quantization suffix of a GGUF file stem, upper-cased; None when absent."""
    if not path:
        return None
    stem = re.sub(r"-\d{5}-of-\d{5}$", "", Path(str(path)).stem)
    m = _QUANT_RE.search(stem)
    return m.group(1).upper() if m else None


def _guard(what: str, fn: Callable, default: Any = None) -> Any:
    try:
        return fn()
    except Exception as e:
        log.debug("run conditions %s: %s", what, e)
        return default


def _bench_model_path(hf_arg: "Optional[str]") -> "Optional[str]":
    """Cached GGUF path (shard 1) for a llama-bench `repo[:quant]` argument; None when not cached."""
    if not hf_arg:
        return None
    repo, _, quant = str(hf_arg).partition(":")
    token = re.compile(r"(?<![A-Za-z0-9])" + re.escape(quant) + r"(?![A-Za-z0-9])", re.IGNORECASE) if quant else None
    for row in _list_cache_ggufs(_hf_cache_root()):
        if row["repo"] == repo and (token is None or token.search(row["file"])):
            return row["path"]
    return None


def _build_identity(bin_path: str) -> "Optional[dict]":
    """Name, path, backend, version, build and note of a llama-server binary; None for an empty path."""
    if not bin_path:
        return None
    row = llama_inventory.listed_build(bin_path)
    if not row:
        # Not in the cached list: rescan once and look again.
        with best_effort("build identity: rescan", log=log):
            ctx = _require_ctx()
            llama_inventory.scan(ctx.config, llama_install.installed_build_id,
                                 str(llama_install._build_root(ctx.config)), _llama_seen_builds_file(),
                                 plain_check=_switch_preflight, live_bin=_llama_live_binary())
            row = llama_inventory.listed_build(bin_path)
    if row:
        return {"name": row.get("name") or llama_inventory._build_name(bin_path), "path": row.get("path"),
                "backend": row.get("backend"), "version": row.get("version"),
                "build": row.get("build"), "note": row.get("note") or ""}
    real = os.path.realpath(bin_path)
    return {"name": llama_inventory._build_name(real), "path": real,
            "backend": llama_inventory.detect_backend(Path(os.path.dirname(real))),
            "version": None, "build": None, "note": ""}


def _conditions_facts(model_id: str, bench_cmd: "Optional[list]" = None, bin_path: "Optional[str]" = None) -> dict:
    """Run-conditions facts for a llama.cpp model; None for anything unknown.
    With `bench_cmd` (an offline llama-bench run) the model file and command come from that run, not the server."""
    if bench_cmd:
        label, driver = _guard("gpu", _gpu_label, (None, None))
        cmd = [str(c) for c in bench_cmd]
        hf_arg = cmd[cmd.index("-hf") + 1] if "-hf" in cmd and cmd.index("-hf") + 1 < len(cmd) else None
        model_path = _guard("bench model path", lambda: _bench_model_path(hf_arg))
        install = _guard("build identity", lambda: _build_identity(
            bin_path or getattr(_require_ctx().config, "LLAMA_BIN", "") or ""))
        return {"gpu_label": label, "driver": driver, "backend": "llama.cpp", "install": install,
                "backend_build": (install or {}).get("build") or _llama_build_last or None,
                "server_cmd": " ".join(cmd),
                "model_id": model_id, "model_path": model_path,
                "quantization": _quant_from_path(model_path), "context": None, "sampling": None}
    props = _guard("props", lambda: _props_for(model_id), {})
    props = props if isinstance(props, dict) else {}
    loaded = (_llama_loaded["last"] == model_id or props.get("model_alias") == model_id
              or (_guard("server", _bench_live_server, {}) or {}).get("loaded_id") == model_id)
    gs = props.get("default_generation_settings") if isinstance(props.get("default_generation_settings"), dict) else {}
    gs = gs if loaded else {}
    params = gs.get("params") if isinstance(gs.get("params"), dict) else {}
    sampling = {k: params[k] for k in _SAMPLING_KEYS if k in params} or None
    label, driver = _guard("gpu", _gpu_label, (None, None))
    if loaded:
        model_path = props.get("model_path") or None
    else:
        model_path = _guard("model path", lambda: _bench_model_path(_bench_get_hf_arg(model_id)))
    install = _guard("build identity", lambda: _build_identity(
        bin_path or getattr(_require_ctx().config, "LLAMA_BIN", "") or ""))
    return {"gpu_label": label, "driver": driver, "backend": "llama.cpp", "install": install,
            "backend_build": props.get("build_info") or _llama_build_last or None,
            "server_cmd": _guard("cmdline", lambda: _llama_server_cmdline(_llama_unit_main_pid())),
            "model_id": model_id, "model_path": model_path,
            "quantization": _quant_from_path(model_path),
            "context": gs.get("n_ctx"), "sampling": sampling}


def _llama_model_known(model_id: str) -> bool:
    """True when the model is a config.ini section or the loaded model; one server probe only on a miss."""
    sections = _guard("ini", lambda: _llama_read_ini().sections(), []) or []
    if model_id in sections and model_id not in ("*", "__DEFAULTS__"):
        return True
    if model_id == _llama_loaded["last"]:
        return True
    return model_id == (_guard("server", _bench_live_server, {}) or {}).get("loaded_id")


def _bench_live_runtime() -> dict:
    cfg = _require_ctx().config
    py, src = _bl.runtime_python(cfg.AGENT_INSTALL_DIR, getattr(cfg, "SPEED_BENCH_PYTHON", "") or "")
    script, status = _bl.script_path(cfg.AGENT_INSTALL_DIR, _bench_live_root())
    return {"python": py, "source": src, "script": str(script) if script else None,
            "script_status": status, "commit": _bl.SCRIPT_COMMIT}


def llama_bench_live_preflight(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    cfg = _require_ctx().config
    return {"ok": True, "server": _bench_live_server(), "runtime": _bench_live_runtime(),
            "datasets": _bl.read_marker(cfg.AGENT_INSTALL_DIR), "benches": list(_bl.BENCHES),
            "busy": bool(_bench_active or _autotune_active)}


def llama_run_conditions(model: str = Query(...), authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    if not _llama_model_known(model):
        raise HTTPException(404, "unknown model")
    return run_conditions.start(_conditions_facts(model), *run_conditions.samples())


def _bench_live_setup_job(benches: list) -> None:
    """venv + pip install + optional dataset prefetch, streamed on the bench replay."""
    global _bench_active, _bench_proc, _bench_pgid
    cfg = _require_ctx().config
    root = _bl.bench_dir(cfg.AGENT_INSTALL_DIR)
    ok = True
    try:
        root.mkdir(parents=True, exist_ok=True)
        script, status = _bl.script_path(cfg.AGENT_INSTALL_DIR, _bench_live_root())
        if script is None:
            _bench_put({"type": "setup_step", "step": "script", "text": f"downloading speed_bench.py @ {_bl.SCRIPT_COMMIT[:12]}"})
            resp = requests.get(_bl.SCRIPT_URL, timeout=30)
            resp.raise_for_status()
            body = resp.content
            if len(body) > 512 * 1024:
                raise RuntimeError("downloaded speed_bench.py is unexpectedly large")
            import hashlib
            if hashlib.sha256(body).hexdigest() != _bl.SCRIPT_SHA256:
                raise RuntimeError("downloaded speed_bench.py does not match the pinned hash")
            (root / "speed_bench.py").write_bytes(body)
        py, src = _bl.runtime_python(cfg.AGENT_INSTALL_DIR, getattr(cfg, "SPEED_BENCH_PYTHON", "") or "")
        steps: list = []
        if py is None:
            # --clear empties an existing venv folder before creating it.
            steps.append(("venv", [_bl.venv_python(frozen=bool(getattr(sys, "frozen", False))), "-m", "venv", str(root / "venv"), "--clear"]))
            py = str(root / "venv" / "bin" / "python")
        req = _bench_live_root() / "bench" / "requirements-bench.txt"
        pkgs = ["-r", str(req)] if req.is_file() else list(_bl.REQUIREMENTS)
        steps.append(("pip", [py, "-m", "pip", "install", "--quiet", "--no-input", *pkgs]))
        for b in benches:
            steps.append((f"prefetch:{b}", [py, "-c",
                          "import sys; from datasets import load_dataset; "
                          f"d = load_dataset('nvidia/SPEED-Bench', name={b!r}, split='test'); "
                          "print('categories:' + ','.join(sorted(set(str(c) for c in d['category']))))"]))
        for name, cmd in steps:
            if _bench_cancel_event.is_set():
                ok = False
                _bench_put({"type": "setup_done", "ok": False, "error": "cancelled"})
                break
            _bench_put({"type": "setup_step", "step": name, "text": " ".join(cmd[:4])})
            env = dict(os.environ, HF_HUB_DISABLE_PROGRESS_BARS="1", PYTHONUNBUFFERED="1")
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, text=True, bufsize=1,
                                    close_fds=True, env=env, start_new_session=True)
            _bench_proc = proc
            try: _bench_pgid = os.getpgid(proc.pid)
            except Exception: _bench_pgid = None
            for raw in iter(proc.stdout.readline, ""):
                txt = _BENCH_ANSI_RE.sub("", raw.rstrip("\n"))
                if txt.startswith("categories:"):
                    _bl.write_marker(cfg.AGENT_INSTALL_DIR, name.split(":", 1)[1],
                                     [c for c in txt[len("categories:"):].split(",") if c])
                elif txt:
                    _bench_put({"type": "line", "model_id": "", "text": txt})
            proc.wait()
            _bench_proc = None
            if proc.returncode != 0:
                ok = False
                _bench_put({"type": "setup_done", "ok": False, "error": f"{name} failed (rc={proc.returncode})"})
                break
        if ok:
            _bench_put({"type": "setup_done", "ok": True, "runtime": _bench_live_runtime()})
    except Exception as e:
        log.error("bench live setup error: %s", e, exc_info=True)
        _bench_put({"type": "setup_done", "ok": False, "error": str(e)})
    finally:
        _bench_proc = None
        with _bench_lock:
            _bench_active = False


def llama_bench_live_setup(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    global _bench_active
    benches = [b for b in (body.get("prefetch") or []) if b in _bl.BENCHES]
    with _bench_lock:
        if _bench_active or _autotune_active:
            return {"ok": False, "error": "Another benchmark or autotune is in progress"}
        if _switch_lock.locked():
            return {"ok": False, "error": "A build switch is running"}
        _bench_active = True
        with _bench_cond:
            _bench_replay.start_run(uuid.uuid4().hex[:12])
    _bench_cancel_event.clear()
    threading.Thread(target=_bench_live_setup_job, args=(benches,), daemon=True).start()
    return {"ok": True, "run_id": _bench_replay.run_id}


def _bench_live_store(doc: dict) -> None:
    """POST the full run to the manager's live-bench history; best effort."""
    ctx = _require_ctx()
    base = (getattr(ctx.config, "MANAGER_URL", "") or "").rstrip("/")
    token = (getattr(ctx, "state", None) or {}).get("token") or ""
    if not base or not token:
        return
    try:
        ctx.post_session.post(f"{base}/api/benchmark/live/store", json=doc, timeout=15,
                              headers={"Authorization": f"Bearer {token}"})
    except Exception as e:
        log.debug("live bench store failed: %s", e)


def _bench_live_conditions_facts(provider: str, model_id: str, bin_path: "Optional[str]" = None) -> dict:
    """Run-conditions facts from the gatherer of the given provider."""
    if provider == "lms":
        from . import lms_tools
        return lms_tools.conditions_facts(model_id)
    if provider == "vllm":
        from . import vllm_tools
        return vllm_tools.conditions_facts(model_id)
    return _conditions_facts(model_id, bin_path=bin_path) if bin_path else _conditions_facts(model_id)


def _bench_live_run_all(req: dict, server: dict, python: str, script: str, provider: str = "llama",
                        builds: "Optional[list]" = None) -> None:
    global _bench_active, _bench_proc, _bench_pgid
    results: list = []
    try:
        if builds:
            _bench_live_run_builds(req, server, python, script, builds, results)
        else:
            results.append(_bench_live_run_one(req, server, python, script, provider))
    except Exception as e:
        log.error("live bench error: %s", e, exc_info=True)
        results.append({"ok": False, "failed_samples": 0, "first_error": None})
    finally:
        cancelled = _bench_cancel_event.is_set()
        ok = bool(results) and all(r["ok"] for r in results) and not cancelled
        failed_samples = sum(r["failed_samples"] for r in results)
        first_error = next((r["first_error"] for r in results if r["first_error"]), None)
        _bench_put({"type": "done", "ok": ok, "cancelled": cancelled, "count": max(1, len(results)),
                    "failed_samples": failed_samples, "first_error": first_error})
        _bench_proc = None
        _bench_pgid = None
        with _bench_lock:
            _bench_active = False


def _bench_live_run_builds(req: dict, server: dict, python: str, script: str, builds: list, results: list) -> None:
    """Runs the cells once per build, switching the service to each; always switches back and reloads the start model."""
    cfg = _require_ctx().config
    start = _llama_live_binary()
    start_model = server.get("loaded_id")
    model_id = req["model_id"]
    base = _bench_replay.run_id
    ran = 0
    try:
        for bi, bpath in enumerate(builds):
            if _bench_cancel_event.is_set():
                break
            name = llama_inventory._build_name(bpath)
            if len(builds) > 1:
                _bench_put({"type": "build_start", "build": name, "path": bpath, "index": bi, "total": len(builds)})
            if os.path.realpath(bpath) != os.path.realpath((cfg.LLAMA_BIN or "").strip() or start):
                _build_return_note(start, start_model, "live")
                res = _switch_build(bpath)
                if not res.get("ok"):
                    _bench_put({"type": "build_failed", "build": name, "stage": res.get("stage"), "error": res.get("error")})
                    results.append({"ok": False, "failed_samples": 0, "first_error": None})
                    continue
                if _bench_cancel_event.is_set():
                    break
            srv = _bench_live_server()
            if srv.get("loaded_id") != model_id:
                loaded, why = _live_load_and_wait(model_id)
                if not loaded:
                    _bench_put({"type": "build_failed", "build": name, "stage": "load", "error": why})
                    results.append({"ok": False, "failed_samples": 0, "first_error": None})
                    continue
                srv = _bench_live_server()
            store_id = base if ran == 0 else f"{base}-{ran + 1}"
            ran += 1
            results.append(_bench_live_run_one(req, srv, python, script, "llama", build=bpath, store_id=store_id))
    finally:
        ok, err = True, None
        try:
            if start and os.path.realpath((cfg.LLAMA_BIN or "").strip() or start) != os.path.realpath(start):
                res = _switch_build(start, wait_s=_SWITCH_BACK_WAIT_S)
                ok, err = bool(res.get("ok")), res.get("error")
            if ok and start_model and _bench_live_server().get("loaded_id") != start_model:
                loaded, why = _live_load_and_wait(start_model)
                if not loaded and ok:
                    ok, err = False, why
        except Exception as e:
            log.error("live bench switch back error: %s", e, exc_info=True)
            ok, err = False, str(e)
        _build_return_clear()
        _bench_put({"type": "switch_back", "ok": ok, "error": err})


def _bench_live_run_one(req: dict, server: dict, python: str, script: str, provider: str = "llama",
                        build: "Optional[str]" = None, store_id: "Optional[str]" = None) -> dict:
    """One model run over every cell; emits model_start..model_done and stores it. Returns ok/failed_samples/first_error."""
    global _bench_proc, _bench_pgid
    cfg = _require_ctx().config
    run_id = _bench_replay.run_id
    store_id = store_id or run_id
    run_dir = _bl.bench_dir(cfg.AGENT_INSTALL_DIR) / "runs" / store_id
    model_id = req["model_id"]
    levels: list = []
    energy = _bl.PowerIntegrator(_live_power_w)
    ok = True
    started = time.time()
    cond = conditions = None
    build_mark = (_guard("build identity", lambda: _build_identity(build)) or {}).get("build") if build else None
    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ, PYTHONUNBUFFERED="1", HF_HUB_DISABLE_PROGRESS_BARS="1")
        _bench_put({"type": "model_start", "model_id": model_id, "run_id": run_id,
                    "bench": req["bench"], "levels": req["concurrency"], "matrix": req.get("matrix"),
                    "baseline_run_id": req.get("baseline_run_id"),
                    "cmd": " ".join(_bl.build_cmd(python, script, server["url"], req, req["concurrency"][0], "<run>/level-N.json"))})
        energy.start()
        with best_effort("live bench: conditions start", log=log):
            cond = run_conditions.start(_bench_live_conditions_facts(provider, model_id, bin_path=build),
                                        *run_conditions.samples())

        def _track(p):
            global _bench_proc, _bench_pgid
            _bench_proc = p
            try: _bench_pgid = os.getpgid(p.pid)
            except Exception: _bench_pgid = None

        def _untrack():
            global _bench_proc, _bench_pgid
            _bench_proc = None
            _bench_pgid = None

        stop = False
        for cell in req["cells"]:
            creq = {**req, "bench": cell["bench"], "osl": cell["osl"]}
            for level in req["concurrency"]:
                if _bench_cancel_event.is_set():
                    ok = False; stop = True
                    break
                out_path = run_dir / f"level-{cell['bench']}-{cell['osl']}-{level}.json"
                _bench_put({"type": "level_start", "model_id": model_id, "level": level,
                            "concurrency": level, "samples": None,
                            "bench": cell["bench"], "osl": cell["osl"]})
                t0 = time.monotonic()
                rc, cancelled, elapsed = _bl.run_level_subprocess(
                    _bl.build_cmd(python, script, server["url"], creq, level, str(out_path)),
                    env, _bench_put, model_id, level, _bench_cancel_event, _track, _untrack)
                # The script's own timer excludes dataset load; agent wall is the fallback.
                wall = elapsed if elapsed is not None else (time.monotonic() - t0)
                if cancelled:
                    ok = False; stop = True
                    break
                try:
                    payload = json.loads(out_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    ok = False; stop = True
                    _bench_put({"type": "line", "model_id": model_id, "text": f"level {level}: no output (rc={rc})"})
                    break
                summ = _bl.level_summary(payload, wall)
                row = {"level": level, "concurrency": level, "bench": cell["bench"], "osl": cell["osl"],
                       "wall_s": round(wall, 3), "rc": rc, **summ}
                levels.append(row)
                if req["categories"] == "all":
                    _bl.write_marker(cfg.AGENT_INSTALL_DIR, cell["bench"], [r.get("category") for r in summ["rows"] if r.get("category")])
                _bench_put({"type": "level_result", "model_id": model_id, **row})
                # rc 1 = some samples failed; a level with no answered sample has no measurement.
                if rc not in (0, 1) or (summ["all"]["failed"] and not summ["all"]["requests"]):
                    ok = False; stop = True
                    break
            if stop:
                break
    except Exception as e:
        log.error("live bench error: %s", e, exc_info=True)
        ok = False
        _bench_put({"type": "line", "model_id": model_id, "text": f"error: {e}"})
    finally:
        with best_effort("live bench: conditions finish", log=log):
            conditions = run_conditions.finish(cond, *run_conditions.samples()) if cond else None
        wh, src = energy.stop()
        tokens = sum(int((lv.get("all") or {}).get("completion_tokens") or 0) for lv in levels)
        wh_per_ktok = (wh / (tokens / 1000.0)) if wh is not None and tokens > 0 else None
        cancelled = _bench_cancel_event.is_set()
        first = (levels[0]["all"] if levels else {})
        failed_samples = sum(int((lv.get("all") or {}).get("failed") or 0) for lv in levels)
        first_error = next(((lv.get("all") or {}).get("first_error") for lv in levels
                            if (lv.get("all") or {}).get("first_error")), None)
        doc = {"type": "model_done", "model_id": model_id, "run_id": run_id, "ok": ok and not cancelled,
               "cancelled": cancelled, "bench": req["bench"], "config": req, "levels": levels,
               "failed_samples": failed_samples, "first_error": first_error,
               "energy_wh": wh, "energy_source": src, "wh_per_ktok": wh_per_ktok,
               "spec": server.get("spec"), "server_url": server.get("url"), "provider": provider,
               "llama_build": (_llama_build_last or "") if provider == "llama" else str(server.get("build") or ""),
               "elapsed_s": round(time.time() - started, 1), "baseline_run_id": req.get("baseline_run_id"),
               "conditions": conditions}
        if build:
            doc.update(llama_build=build_mark or "", build=llama_inventory._build_name(build), build_path=build,
                       stored_run_id=store_id)
        _bench_put(doc)
        if levels:
            _bench_live_store(dict(doc, run_id=store_id) if store_id != run_id else doc)
            _shared.post_tool_run(_require_ctx(), "benchmark", provider, store_id, model_id, ok and not cancelled,
                                  {"bench_tool": "speed-bench", "gen_tps": first.get("pred_tps"),
                                   "ppt_tps": first.get("prompt_tps"), "latency_s": first.get("latency_s"),
                                   "accept_rate": first.get("accept_rate"), "levels": len(levels),
                                   "wh_per_ktok": wh_per_ktok, "bench": req["bench"], "osl": req.get("osl"),
                                   "limit": req.get("limit"),
                                   "concurrency": ",".join(str(r.get("concurrency")) for r in levels),
                                   "failed_samples": failed_samples, "first_error": first_error,
                                   "switches": _bl.ledger_switches(req, server)},
                                  conditions=doc.get("conditions"))
        _bench_proc = None
        _bench_pgid = None
    return {"ok": ok and not cancelled, "failed_samples": failed_samples, "first_error": first_error}


def llama_bench_live_run(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    global _bench_active
    try:
        req = _bl.validate_run_request(body or {})
    except (ValueError, TypeError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    builds = _validate_builds((body or {}).get("builds"))
    if builds and (_require_ctx().config.AGENT_OS != "linux" or not Path(_llama_svc_file_path()).is_file()):
        raise HTTPException(status_code=400, detail="switching needs llama-server running as a systemd service on Linux")
    # Probe outside the lock: the HTTP calls would hold it for seconds.
    if _bench_active or _autotune_active:
        return {"ok": False, "error": "Another benchmark or autotune is in progress"}
    server = _bench_live_server()
    if not server["up"]:
        return {"ok": False, "error": "llama-server is not running"}
    if req["model_id"] not in [m.get("id") for m in server["models"]]:
        return {"ok": False, "error": f"server does not list {req['model_id']}"}
    rt = _bench_live_runtime()
    if not rt["python"] or not rt["script"]:
        return {"ok": False, "error": "speed-bench runtime not installed", "runtime": rt}
    with _bench_lock:
        if _bench_active or _autotune_active:
            return {"ok": False, "error": "Another benchmark or autotune is in progress"}
        if _switch_lock.locked():
            return {"ok": False, "error": "A build switch is running"}
        _bench_active = True
        with _bench_cond:
            _bench_replay.start_run(uuid.uuid4().hex[:12])
    _bench_cancel_event.clear()
    threading.Thread(target=_bench_live_run_all, args=(req, server, rt["python"], rt["script"]),
                     kwargs={"builds": builds} if builds else {}, daemon=True).start()
    return {"ok": True, "run_id": _bench_replay.run_id}


def _autotune_port() -> int:
    """Port the tuning spawns bind on: the one in LLAMA_API_URL, else 8080."""
    try:
        return int(urlparse(_require_ctx().config.LLAMA_API_URL or "").port or 8080)
    except ValueError:
        return 8080


def _llama_unit_active() -> bool:
    """True when the llama-server systemd unit reports active."""
    active = False
    with best_effort("autotune: probe llama unit is-active", log=log):
        st = subprocess.run(["systemctl", "is-active", _llama_effective_unit()],
                            capture_output=True, text=True, timeout=5)
        active = (st.stdout or "").strip() == "active"
    return active


def _autotune_kl_text() -> Path:
    return _bench_live_root() / "bench" / "kl_text.txt"


def _autotune_perplexity_bin(bin_path: "Optional[str]" = None) -> "Optional[Path]":
    """llama-perplexity beside bin_path (default: the configured llama-server binary), else None."""
    b = bin_path or _require_ctx().config.LLAMA_BIN
    if not b:
        return None
    p = Path(b).parent / "llama-perplexity"
    return p if p.exists() else None


_autotune_ppl_probe_cache: dict[str, dict] = {}
_AUTOTUNE_PROBE_TIMEOUT_S = 5


def _autotune_probe_arg(ppl: str, arg: str, env: dict) -> dict:
    """Runs one flag against the binary; {"rc": None, "timeout": True} on a hang, else the rc."""
    try:
        r = subprocess.run([ppl, arg], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           stdin=subprocess.DEVNULL, timeout=_AUTOTUNE_PROBE_TIMEOUT_S, env=env)
        return {"rc": r.returncode, "timeout": False}
    except subprocess.TimeoutExpired:
        return {"rc": None, "timeout": True}
    except OSError:
        return {"rc": None, "timeout": False}


def _autotune_probe_perplexity(ppl: Path) -> dict:
    """Runs llama-perplexity --version (falling back to --help) with the tuning LD_LIBRARY_PATH."""
    try:
        st = ppl.stat()
        key = f"{ppl}:{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return {"runnable": None, "rc": None, "reason": None}
    cached = _autotune_ppl_probe_cache.get(key)
    if cached is not None:
        return cached
    env = os.environ.copy()
    parent = str(ppl.parent)
    existing = env.get("LD_LIBRARY_PATH", "")
    env["LD_LIBRARY_PATH"] = f"{parent}:{existing}" if existing else parent
    res = _autotune_probe_arg(str(ppl), "--version", env)
    # Retries with --help only after a clean but unrecognised exit.
    if not res["timeout"] and res["rc"] is not None and res["rc"] > 1:
        res = _autotune_probe_arg(str(ppl), "--help", env)
    if res["timeout"]:
        out = {"runnable": False, "rc": None, "reason": "timeout"}
    elif res["rc"] is None:
        out = {"runnable": False, "rc": None, "reason": "exec_failed"}
    elif res["rc"] < 0:
        out = {"runnable": False, "rc": res["rc"], "reason": "signal"}
    else:
        out = {"runnable": True, "rc": res["rc"], "reason": None}
    _autotune_ppl_probe_cache[key] = out
    return out


def _autotune_perplexity_status() -> dict:
    """present/kl_text/runnable for the quality guard; runnable is only probed once both exist."""
    ppl = _autotune_perplexity_bin()
    text = _autotune_kl_text()
    present, kl_text = ppl is not None, text.is_file()
    runnable, rc, hint = None, None, None
    if not present:
        hint = "llama-perplexity is not installed beside llama-server."
        b = _require_ctx().config.LLAMA_BIN
        why = ((llama_upgrade.read_stale_marker(Path(b).parent).get("removed") or {})
               .get("llama-perplexity")) if b else None
        if why:
            hint = (f"llama-perplexity was removed by the last llama.cpp upgrade ({why}); "
                    "a source upgrade rebuilds it when its build succeeds.")
    elif not kl_text:
        hint = "the KL reference text is missing from the agent's bench directory."
    else:
        probe = _autotune_probe_perplexity(ppl)
        runnable, rc = probe["runnable"], probe["rc"]
        if runnable is False:
            reason = probe.get("reason")
            if reason == "signal":
                hint = (f"llama-perplexity crashed on startup (signal {-rc}) — it looks stale relative to "
                        "the installed llama.cpp libraries; reinstall the llama.cpp tools from the same build.")
            elif reason == "timeout":
                hint = "llama-perplexity did not respond to a version check — it may be hung or unusable."
            else:
                hint = "llama-perplexity could not be executed — check that it is installed and executable."
    ok = present and kl_text and runnable is not False
    return {"ok": ok, "present": present, "kl_text": kl_text, "runnable": runnable, "rc": rc, "hint": hint}


def _autotune_track_aux(p: "subprocess.Popen") -> None:
    global _autotune_aux_proc, _autotune_aux_pgid
    _autotune_aux_proc = p
    try: _autotune_aux_pgid = os.getpgid(p.pid)
    except Exception: _autotune_aux_pgid = None


def _autotune_untrack_aux() -> None:
    global _autotune_aux_proc, _autotune_aux_pgid
    _autotune_aux_proc = None
    _autotune_aux_pgid = None


def _read_cpuinfo() -> str:
    try:
        return Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _ram_total_mb() -> "Optional[int]":
    try:
        return int(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // (1024 * 1024))
    except (ValueError, OSError, AttributeError):
        return None


def _autotune_put(msg: dict) -> None:
    """Append to the per-run replay buffer and wake any waiting streams."""
    with _autotune_cond:
        _autotune_replay.append(msg)
        _autotune_cond.notify_all()


def _autotune_build_optional_args(params: dict) -> list:
    """Translate optional-params dict into llama-server args; omits flags the user didn't enable."""
    out: list = []
    if not isinstance(params, dict):
        return out
    p = params
    if p.get("load_mode"):
        out += ["--load-mode", str(p["load_mode"])]
    if p.get("mlock"):
        out.append("--mlock")
    if p.get("no_mmap"):
        out.append("--no-mmap")
    if p.get("kv_unified"):
        out.append("--kv-unified")
    if p.get("parallel") not in (None, "", 0):
        out += ["--parallel", str(int(p["parallel"]))]
    # 0 is meaningful for cache_ram: disables the host RAM cache.
    if p.get("cache_ram") not in (None, ""):
        out += ["--cache-ram", str(int(p["cache_ram"]))]
    if p.get("b") not in (None, "", 0):
        out += ["-b", str(int(p["b"]))]
    if p.get("ub") not in (None, "", 0):
        out += ["-ub", str(int(p["ub"]))]
    if p.get("ngl") not in (None, ""):
        out += ["-ngl", str(int(p["ngl"]))]
    if p.get("ctk"):
        out += ["-ctk", str(p["ctk"]).strip()]
    if p.get("ctv"):
        out += ["-ctv", str(p["ctv"]).strip()]
    custom = p.get("custom_args")
    if isinstance(custom, list):
        for tok in custom:
            if isinstance(tok, str) and tok.strip():
                out.append(tok.strip())
    return out


def _autotune_parse_shutdown_mem(lines: list) -> dict:
    """Parse the LAST GPU row from common_memory_breakdown_print (the shutdown one is authoritative)."""
    raw_total = None
    raw_free = None
    for line in lines:
        if "common_memory_breakdown_print" not in line:
            continue
        m = _AT_MEM_RE.search(line)
        if not m or not _AT_GPU_HINT_RE.search(m.group("label")):
            continue
        try:
            raw_total = int(m.group("total"))
            raw_free  = int(m.group("free"))
        except Exception:
            continue
    if raw_total is None or raw_free is None:
        return {"ok": False, "total_mb": None, "free_mb": None,
                "raw_total": raw_total, "raw_free": raw_free,
                "reason": "no GPU breakdown row found"}
    sane = (0 < raw_total <= _AT_MEM_TOTAL_SANE_MAX and 0 <= raw_free <= raw_total)
    return {"ok": sane, "total_mb": raw_total if sane else None,
            "free_mb": raw_free if sane else None,
            "raw_total": raw_total, "raw_free": raw_free,
            "reason": None if sane else "values out of bounds"}


def _autotune_run_iter(model_id: str, fitt_mb: "Optional[int]", extra_args: list, env: dict, iter_idx: int,
                       *, ctx: "Optional[int]" = None, hold=None, bin_path: "Optional[str]" = None) -> dict:
    """Run llama-server once (-fitt, an explicit ctx with fit off, or neither), wait for
    model-loaded, optionally call hold() while it is up, SIGTERM, parse output."""
    global _autotune_proc, _autotune_pgid
    if _autotune_cancel_event.is_set():
        return {"ok": False, "error": "cancelled"}
    if not bin_path and not _require_ctx().config.LLAMA_BIN:
        return {"ok": False, "error": "LLAMA_BIN not configured"}
    cwd = os.path.dirname(bin_path) if bin_path else None
    bin_path = bin_path or _require_ctx().config.LLAMA_BIN
    if not Path(bin_path).exists():
        return {"ok": False, "error": f"llama-server not found at {bin_path}"}
    hf_arg = _bench_get_hf_arg(model_id)
    if not hf_arg:
        return {"ok": False, "error": f"no HF reference found for {model_id}"}

    cmd = _at.spawn_cmd(bin_path, hf_arg, _autotune_port(), fitt_mb, ctx, extra_args)

    _autotune_put({
        "type": "iter_start", "model_id": model_id, "iter": iter_idx,
        "fitt": fitt_mb, "ctx": ctx, "cmd": " ".join(str(c) for c in cmd),
    })

    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, text=True, bufsize=1,
        # llama-server occasionally emits non-UTF-8; errors='replace' keeps the loop alive.
        encoding="utf-8", errors="replace",
        close_fds=True, env=env, start_new_session=True,
        **({"cwd": cwd} if cwd else {}),
    )
    _autotune_proc = proc
    try: _autotune_pgid = os.getpgid(proc.pid)
    except Exception: _autotune_pgid = None

    model_loaded = False
    ctx_seq: Optional[int] = None
    # Used only when computed ctx == requested ctx (parenthesized form omitted).
    ctx_fallback: Optional[int] = None
    # True=fit reduced ctx, False="no changes needed", None=neither line seen.
    # Drives plateau detection in the picker.
    fit_applied: Optional[bool] = None
    facts_lines: list = []
    build = ""
    oom = False
    loaded_at: Optional[float] = None
    shutdown_buf: deque = deque(maxlen=4000)
    terminating = threading.Event()
    start_ts = time.time()
    LOAD_TIMEOUT = 300
    last_progress = start_ts

    _hb_stop = threading.Event()
    def _hb_loop():
        while not _hb_stop.wait(2.0):
            elapsed = time.time() - start_ts
            _autotune_put({
                "type": "loading_progress", "model_id": model_id,
                "iter": iter_idx, "fitt": fitt_mb,
                "elapsed_s": int(elapsed), "timeout_s": int(LOAD_TIMEOUT),
            })
    _hb_thread = threading.Thread(target=_hb_loop, daemon=True)
    _hb_thread.start()

    # Authoritative free-VRAM comes from the SHUTDOWN breakdown, not startup.
    try:
        for raw in iter(proc.stdout.readline, ""):
            if _autotune_cancel_event.is_set():
                break
            if not raw:
                break
            line = _BENCH_ANSI_RE.sub("", raw.rstrip("\n"))
            if line:
                _autotune_put({"type": "line", "model_id": model_id, "text": line})
                last_progress = time.time()
                # Take the LAST parenthesized n_ctx_seq value — earlier lines
                # echo the requested default before -fitt has adjusted it.
                mm = _AT_NCTX_RE.search(line)
                if mm:
                    try: ctx_seq = int(mm.group(1))
                    except ValueError: pass  # unparseable counter, keep the prior value
                else:
                    mm2 = _AT_NCTX_FALLBACK_RE.search(line)
                    if mm2:
                        try: ctx_fallback = int(mm2.group(1))
                        except ValueError: pass  # unparseable counter, keep the prior value
                # Detect whether llama-server's auto-fit actually trimmed
                # the ctx. Later occurrences overwrite earlier ones — the
                # final fit decision is what we want.
                if "common_params_fit_impl" in line:
                    if "no changes needed" in line:
                        fit_applied = False
                    elif "context size reduced from" in line:
                        fit_applied = True
                if any(tag in line for tag in _AT_FACT_LINE):
                    facts_lines.append(line)
                bm = _AT_BUILD_RE.search(line) if not build else None
                if bm:
                    build = f"b{bm.group(1)}-{bm.group(2)}"
                if _AT_OOM_RE.search(line):
                    oom = True
            if _AT_MODEL_LOADED_RE.search(line):
                model_loaded = True
                loaded_at = time.time()
                break
            if time.time() - last_progress > LOAD_TIMEOUT:
                _autotune_put({"type": "line", "model_id": model_id,
                               "text": f"[autotune] no progress for {LOAD_TIMEOUT}s — aborting iteration"})
                break
    except Exception as e:
        _autotune_put({"type": "line", "model_id": model_id,
                       "text": f"[autotune] read error: {e}"})
    finally:
        _hb_stop.set()

    # Reader-thread handoff: only the thread touches these, the main thread reads after the join.
    drain_ctx: dict = {}

    def _drain_stdout() -> None:
        with best_effort("autotune: drain shutdown stdout", log=log):
            for raw in iter(proc.stdout.readline, ""):
                if not raw:
                    break
                line = _BENCH_ANSI_RE.sub("", raw.rstrip("\n"))
                if not line:
                    continue
                shutdown_buf.append(line)
                # Lines logged while the stick runs would evict stage events from the replay.
                if terminating.is_set():
                    _autotune_put({"type": "line", "model_id": model_id, "text": line})
                mm = _AT_NCTX_RE.search(line)
                if mm:
                    try: drain_ctx["seq"] = int(mm.group(1))
                    except ValueError: pass  # unparseable counter, keep the prior value
                else:
                    mm2 = _AT_NCTX_FALLBACK_RE.search(line)
                    if mm2:
                        try: drain_ctx["fallback"] = int(mm2.group(1))
                        except ValueError: pass  # unparseable counter, keep the prior value

    # A held server keeps logging: drain stdout for the whole hold.
    reader = None
    if model_loaded and hold is not None:
        reader = threading.Thread(target=_drain_stdout, daemon=True)
        reader.start()

    # Measurement runs against the live server before it is torn down.
    hold_res = None
    if model_loaded and hold is not None and not _autotune_cancel_event.is_set():
        try:
            hold_res = hold()
        except Exception as e:
            log.warning("autotune hold failed: %s", e)
            hold_res = {"ok": False, "error": str(e)[:200]}

    # SIGTERM triggers llama-server's clean shutdown + post-load memory breakdown.
    terminating.set()
    pgid = _autotune_pgid
    if pgid is not None:
        # tolerate the group already being gone
        try: os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError: pass
        except Exception as e:
            _autotune_put({"type": "line", "model_id": model_id,
                           "text": f"[autotune] SIGTERM error: {e}"})

    # Last GPU breakdown row found during shutdown is authoritative for free/total.
    # Force-kill the group after a 30s deadline.
    _drain_watchdog = None
    if pgid is not None:
        def _drain_kill(_pgid: int = pgid) -> None:
            try:
                os.killpg(_pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass  # group already exited
            except Exception as e:
                log.warning("autotune drain watchdog: killpg failed: %s", e)
        _drain_watchdog = threading.Timer(30.0, _drain_kill)
        _drain_watchdog.daemon = True
        _drain_watchdog.start()
    if reader is not None:
        reader.join(timeout=40)
        if reader.is_alive():
            log.warning("autotune iter: stdout reader still alive after 40s")
    else:
        _drain_stdout()
    if _drain_watchdog is not None:
        _drain_watchdog.cancel()
    if "seq" in drain_ctx:
        ctx_seq = drain_ctx["seq"]
    if "fallback" in drain_ctx:
        ctx_fallback = drain_ctx["fallback"]

    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        if pgid is not None:
            try:
                # force-kill; tolerate the group already being gone
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except Exception as e:
                log.warning("autotune iter: killpg SIGKILL failed: %s", e)
        with best_effort("autotune iter: reap proc", log=log):
            proc.wait(timeout=5)

    _autotune_proc = None
    _autotune_pgid = None

    # Bare `n_ctx = N` is authoritative when computed ctx == requested.
    if ctx_seq is None and ctx_fallback is not None:
        ctx_seq = ctx_fallback

    meta = {"model_loaded": model_loaded, "oom": oom, "facts_lines": facts_lines, "hold": hold_res, "build": build,
            "load_s": (loaded_at - start_ts) if loaded_at else None}

    if not model_loaded:
        return {**meta, "ok": False,
                "error": "OOM at load" if oom else "model never reached 'main: model loaded'",
                "ctx_seq": ctx_seq, "actual_free_mb": None, "total_vram_mb": None}

    mem = _autotune_parse_shutdown_mem(shutdown_buf)
    if mem["ok"]:
        if ctx_seq is None:
            return {**meta, "ok": False, "error": "got memory breakdown but no n_ctx_seq",
                    "ctx_seq": None,
                    "actual_free_mb": mem["free_mb"], "total_vram_mb": mem["total_mb"],
                    "fit_applied": fit_applied}
        return {**meta, "ok": True, "ctx_seq": ctx_seq,
                "actual_free_mb": mem["free_mb"], "total_vram_mb": mem["total_mb"],
                "fit_applied": fit_applied}
    # Sentinel/missing — return raw numbers so the caller can retry with doubled -fitt.
    return {**meta, "ok": False, "sentinel": True,
            "raw_free_mb": mem.get("raw_free"),
            "raw_total_mb": mem.get("raw_total"),
            "reason": mem.get("reason"),
            "ctx_seq": ctx_seq, "actual_free_mb": None, "total_vram_mb": None}


def _autotune_converge(model_id: str, target_mb: int, extra_args: list, env: dict,
                       tolerance_mb: int = 50, start_fitt: "Optional[int]" = None,
                       max_iters: int = 10, bin_path: "Optional[str]" = None) -> dict:
    """Converge actual_free_mb on target_mb (±tolerance_mb) with -fitt; returns the best sample."""
    TOL = max(1, int(tolerance_mb))
    MAX_ITERS = max(1, int(max_iters))
    MAX_STEP = 1024
    MIN_STEP = 128
    # Must be < TOL so refinement can hit the requested precision.
    DEDUP_MB = max(5, min(25, TOL // 2 if TOL > 1 else 5))

    fitt = max(0, int(start_fitt if start_fitt is not None else target_mb))
    facts: dict = {}
    load_s: "Optional[float]" = None
    history: list = []
    tried: dict = {}
    plateau_ceiling = -1
    stop_reason: Optional[str] = None
    # Buckets that returned bogus shutdown memory; remembered across iters.
    sentinel_seen: set = set()
    best: Optional[dict] = None
    converged = False
    iters_done = 0

    def _key(f: int) -> int:
        return int(round(f / DEDUP_MB)) * DEDUP_MB

    def _update_best(rec: dict) -> None:
        """Closest absolute-error wins; ties prefer overshoot (target is a floor)."""
        nonlocal best
        if best is None:
            best = rec
            return
        rec_diff = rec["actual_free_mb"] - target_mb
        best_diff = best["actual_free_mb"] - target_mb
        rec_abs = abs(rec_diff)
        best_abs = abs(best_diff)
        if rec_abs < best_abs:
            best = rec
            return
        if rec_abs > best_abs:
            return
        if rec_diff >= 0 and best_diff < 0:
            best = rec

    def _largest_unexplored_gap(lo_floor: int, hi_ceil: int) -> Optional[int]:
        """Midpoint of the largest gap between obstacle buckets; None if all gaps < DEDUP_MB."""
        obstacles = set(tried.keys()) | sentinel_seen
        keys = sorted({k for k in obstacles
                       if lo_floor < k <= hi_ceil} | {lo_floor, hi_ceil})
        best_gap = 0
        best_mid: Optional[int] = None
        for a, b in zip(keys, keys[1:]):
            gap = b - a
            if gap > best_gap and gap > DEDUP_MB:
                best_gap = gap
                best_mid = (a + b) // 2
        return best_mid

    def _pick_next(prev: dict) -> Optional[int]:
        """Propose the next fitt; None when stuck (sets enclosing `stop_reason`/`converged`)."""
        nonlocal stop_reason, converged
        below = [h for h in history if h["actual_free_mb"] < target_mb]
        at_or_above = [h for h in history if h["actual_free_mb"] >= target_mb]
        lo = max((h["fitt"] for h in below), default=None)
        hi = min((h["fitt"] for h in at_or_above), default=None)

        # MAX_STEP cap is skipped inside a known bracket; bracket already bounds the candidate.
        bracketed_branch = False
        if lo is not None and hi is not None and hi > lo:
            bracketed_branch = True
            if hi - lo <= DEDUP_MB:
                if best is not None and abs(best["actual_free_mb"] - target_mb) <= TOL:
                    converged_flag = True
                    stop_reason = ("converged_at_precision_limit: best sample "
                                   "{f} MB free is within tolerance {t} MB").format(
                                       f=best["actual_free_mb"], t=TOL)
                else:
                    converged_flag = False
                    best_diff = (best["actual_free_mb"] - target_mb) if best else None
                    stop_reason = ("bracket_precision: bracket [{lo}, {hi}] "
                                   "narrowed below {d} MB — best sample is "
                                   "{f} MB free ({sign}{diff} MB vs target), "
                                   "outside TOL {t} MB; no smaller refinement "
                                   "possible").format(
                                       lo=lo, hi=hi, d=DEDUP_MB,
                                       f=(best or {}).get("actual_free_mb", "—"),
                                       sign=("+" if (best_diff or 0) > 0 else ""),
                                       diff=best_diff, t=TOL)
                _autotune_put({
                    "type": "bracket_precision_reached", "model_id": model_id,
                    "bracket_lo": lo, "bracket_hi": hi, "dedup_mb": DEDUP_MB,
                    "tol_mb": TOL, "converged": converged_flag,
                    "reason": stop_reason,
                })
                converged = converged_flag
                return None
            # Regula falsi between bracket samples; fall back to midpoint if degenerate.
            lo_rec = max((h for h in history if h["actual_free_mb"] < target_mb),
                         key=lambda h: h["fitt"])
            hi_rec = min((h for h in history if h["actual_free_mb"] >= target_mb),
                         key=lambda h: h["fitt"])
            f1, a1 = lo_rec["fitt"], lo_rec["actual_free_mb"]
            f2, a2 = hi_rec["fitt"], hi_rec["actual_free_mb"]
            cand = (lo + hi) // 2
            if a2 > a1 and (f2 - f1) > 0:
                interp = f1 + int(round((target_mb - a1) * (f2 - f1) / (a2 - a1)))
                if lo < interp < hi:
                    cand = interp
        elif hi is None:
            # Detect a non-monotonic peak before pushing fitt up further.
            if len(history) >= 2:
                peak = max(history, key=lambda h: h["actual_free_mb"])
                higher = [h for h in history if h["fitt"] > peak["fitt"]]
                if higher and all(h["actual_free_mb"] < peak["actual_free_mb"] for h in higher):
                    stop_reason = ("non_monotonic_peak: free declines past "
                                   "-fitt={f} MB (peak free={p} MB); target "
                                   "{t} MB is above the achievable peak on "
                                   "this model/hardware").format(
                                       f=peak["fitt"],
                                       p=peak["actual_free_mb"],
                                       t=target_mb)
                    _autotune_put({
                        "type": "non_monotonic_detected", "model_id": model_id,
                        "peak_fitt": peak["fitt"],
                        "peak_free_mb": peak["actual_free_mb"],
                        "target_mb": target_mb,
                        "reason": stop_reason,
                    })
                    return None
            top = max((h["fitt"] for h in history), default=prev["fitt"])
            cand = top + MAX_STEP
        else:
            # All samples ≥ target; pull fitt down, but stay above the plateau.
            bot = min((h["fitt"] for h in history), default=prev["fitt"])
            cand = max(plateau_ceiling + MIN_STEP, bot - MAX_STEP)

        if cand <= plateau_ceiling:
            cand = plateau_ceiling + max(MIN_STEP, DEDUP_MB)

        if not bracketed_branch:
            delta = cand - prev["fitt"]
            if delta >  MAX_STEP: cand = prev["fitt"] + MAX_STEP
            if delta < -MAX_STEP: cand = prev["fitt"] - MAX_STEP
        cand = max(0, cand)

        if _key(cand) in tried or _key(cand) in sentinel_seen:
            obstacles_top = max((set(tried.keys()) | sentinel_seen)) if (tried or sentinel_seen) else 0
            escape = _largest_unexplored_gap(plateau_ceiling, obstacles_top + MAX_STEP)
            if escape is None or _key(escape) in tried or _key(escape) in sentinel_seen:
                stop_reason = ("cycle: every fitt in the safe search range "
                               "has already been sampled (every gap is "
                               "smaller than the {d} MB dedup threshold)").format(d=DEDUP_MB)
                _autotune_put({
                    "type": "cycle_detected", "model_id": model_id,
                    "proposed_fitt": cand, "tried_fitt": sorted(tried.keys()),
                    "reason": stop_reason,
                })
                return None
            _autotune_put({
                "type": "cycle_detected", "model_id": model_id,
                "proposed_fitt": cand, "escape_to": escape,
                "tried_fitt": sorted(tried.keys()),
            })
            cand = escape

        return cand

    MAX_SENTINEL_RETRIES = 6
    SANE_FITT_MAX        = 200_000

    for i in range(1, MAX_ITERS + 1):
        if _autotune_cancel_event.is_set():
            break
        iters_done = i

        # Sentinel-recovery sub-loop: double -fitt while shutdown values are bogus.
        # Save the picker's proposal before the retry loop mutates `fitt`.
        requested_fitt = fitt
        sentinel_attempts = 0
        res = None
        while True:
            res = _autotune_run_iter(model_id, fitt, extra_args, env, i,
                                   **({"bin_path": bin_path} if bin_path else {}))
            if res.get("facts_lines") and not facts.get("n_layer"):
                facts = _at.parse_facts(res["facts_lines"])
            if load_s is None and res.get("load_s"):
                load_s = res["load_s"]
            if res.get("ok") or not res.get("sentinel"):
                break
            # A cancelled run yields a bogus breakdown; never respawn for it.
            if _autotune_cancel_event.is_set():
                res = {"ok": False}
                break
            raw_free = res.get("raw_free_mb")
            raw_total = res.get("raw_total_mb")
            if sentinel_attempts >= MAX_SENTINEL_RETRIES:
                _autotune_put({"type": "iter_failed", "model_id": model_id,
                               "iter": i, "fitt": fitt,
                               "error": f"shutdown memory breakdown stayed out-of-bounds "
                                        f"after {sentinel_attempts} retries (last raw free={raw_free})"})
                res = {"ok": False}
                break
            new_fitt = fitt * 2 if fitt > 0 else 1024
            if new_fitt > SANE_FITT_MAX:
                new_fitt = SANE_FITT_MAX
            if new_fitt == fitt:
                _autotune_put({"type": "iter_failed", "model_id": model_id,
                               "iter": i, "fitt": fitt,
                               "error": "cannot raise -fitt further to escape sentinel"})
                res = {"ok": False}
                break
            sentinel_attempts += 1
            _autotune_put({
                "type": "sentinel_retry", "model_id": model_id, "iter": i,
                "attempt": sentinel_attempts, "max_attempts": MAX_SENTINEL_RETRIES,
                "old_fitt": fitt, "new_fitt": new_fitt,
                "raw_free_mb": raw_free, "raw_total_mb": raw_total,
                "reason": res.get("reason") or "out-of-bounds memory reading",
            })
            fitt = new_fitt

        if not res.get("ok"):
            break
        # If sentinel-retry had to double fitt to get a sane reading,
        # record every failed value (the picker's original proposal and
        # any intermediate doublings) as sentinel-prone buckets. The
        # picker will avoid these exact buckets on subsequent iters but
        # remains free to probe nearby values — sentinel is transient
        # and a value 50 MB away from a known-bad fitt usually succeeds.
        if sentinel_attempts > 0 and fitt > requested_fitt:
            failed_chain = []
            f = requested_fitt
            while f < fitt:
                key = _key(f)
                if key not in sentinel_seen:
                    sentinel_seen.add(key)
                    failed_chain.append(f)
                f *= 2
            _autotune_put({
                "type": "sentinel_seen_update", "model_id": model_id,
                "iter": i, "failed_chain": failed_chain,
                "safe_fitt": fitt, "sentinel_seen": sorted(sentinel_seen),
            })
        actual = int(res["actual_free_mb"])
        total = int(res["total_vram_mb"])
        ctx_seq = int(res["ctx_seq"])
        fit_applied_iter = res.get("fit_applied")  # True / False / None
        rec = {"fitt": fitt, "ctx_seq": ctx_seq,
               "actual_free_mb": actual, "total_vram_mb": total,
               "fit_applied": fit_applied_iter, "iter": i}
        _autotune_put({
            "type": "iter_result", "model_id": model_id, "iter": i,
            "fitt": fitt, "n_ctx_seq": ctx_seq,
            "actual_free_mb": actual, "total_vram_mb": total,
            "fit_applied": fit_applied_iter,
        })
        history.append(rec)
        tried[_key(fitt)] = rec
        if fit_applied_iter is False and fitt > plateau_ceiling:
            plateau_ceiling = fitt
            _autotune_put({"type": "plateau_detected", "model_id": model_id,
                           "iter": i, "fitt": fitt, "actual_free_mb": actual})
        _update_best(rec)
        diff = actual - target_mb
        if abs(diff) <= TOL:
            converged = True
            break

        new_fitt = _pick_next(rec)
        if new_fitt is None or new_fitt == fitt:
            if stop_reason is None:
                stop_reason = ("no further candidate to try (proposal "
                               "matched the current -fitt or the picker "
                               "exhausted its options)")
            break
        fitt = new_fitt
    else:
        if not converged and stop_reason is None:
            stop_reason = "iter_limit: exhausted {n} iterations without converging".format(n=MAX_ITERS)

    return {"ok": best is not None, "ctx": (best or {}).get("ctx_seq"), "free_mb": (best or {}).get("actual_free_mb"),
            "total_mb": (best or {}).get("total_vram_mb"), "fitt": (best or {}).get("fitt"),
            "converged": converged, "iters": iters_done, "stop_reason": stop_reason, "facts": facts, "load_s": load_s}


# The spawned server's own build line is fresher than anything /props last reported.
def _autotune_note_build(build: str) -> None:
    global _llama_build_last
    _llama_build_last = build[:64]


class _AutotuneBackend:
    """Real backend for the stage engine: llama-server loads, the speed-bench stick, llama-perplexity KL."""

    def __init__(self, model_id: str, env: dict, run_id: str, bin_path: "Optional[str]" = None):
        self.model_id, self.env, self.run_id, self.bin_path = model_id, env, run_id, bin_path
        self._n = 0

    def converge(self, args, target_mb, tolerance_mb, start_fitt, max_iters):
        return _autotune_converge(self.model_id, target_mb, list(args), self.env, tolerance_mb,
                                  start_fitt=start_fitt, max_iters=max_iters, bin_path=self.bin_path)

    def load(self, args, ctx, measure):
        hold = (lambda: _at.repeat_stick(lambda: self._stick(measure))) if measure else None
        res = _autotune_run_iter(self.model_id, None, list(args), self.env, 0, ctx=ctx, hold=hold,
                                **({"bin_path": self.bin_path} if self.bin_path else {}))
        loaded, oom = bool(res.get("model_loaded")), bool(res.get("oom"))
        active = os.path.realpath(_require_ctx().config.LLAMA_BIN or "")
        if res.get("build") and (not self.bin_path or os.path.realpath(self.bin_path) == active):
            _autotune_note_build(res["build"])
        return {"ok": bool(res.get("ok")) or (loaded and not oom), "build": res.get("build") or None,
                "oom": oom,
                "error": "OOM after load" if (loaded and oom) else (None if loaded else res.get("error")),
                "ctx": res.get("ctx_seq"), "free_mb": res.get("actual_free_mb"), "total_mb": res.get("total_vram_mb"),
                "facts": _at.parse_facts(res.get("facts_lines") or []), "load_s": res.get("load_s"),
                "stick": res.get("hold") if measure else None}

    def _server_ready(self, url: str) -> "Optional[str]":
        """Polls /health then /v1/models; returns the model id the server reports."""
        for _ in range(30):
            if _autotune_cancel_event.is_set():
                return None
            try:
                if requests.get(f"{url}/health", timeout=2).ok:
                    data = requests.get(f"{url}/v1/models", timeout=2).json() or {}
                    rows = data.get("data") or []
                    return (rows[0].get("id") if rows else None) or self.model_id
            except Exception: pass  # not ready yet, poll again
            time.sleep(1)
        return None

    def _stick(self, measure: dict) -> dict:
        """One short speed-bench run against the live server: single-turn 1k prompts, fixed osl."""
        cfg = _require_ctx().config
        rt = _bench_live_runtime()
        if not rt["python"] or not rt["script"]:
            return {"ok": False, "error": "speed-bench runtime not installed"}
        url = f"http://127.0.0.1:{_autotune_port()}"
        server_model = self._server_ready(url)
        if not server_model:
            return {"ok": False, "error": "server did not become ready"}
        req = {"model_id": server_model, "bench": _at.STICK_BENCH, "categories": "all",
               "osl": _at.STICK_OSL, "limit": int(measure.get("limit") or _at.STICK_LIMIT),
               "concurrency": [int(measure.get("concurrency") or 1)], "timeout_s": 300,
               "extra_inputs": {"temperature": 0}, "baseline_run_id": None}
        self._n += 1
        out_dir = _bl.bench_dir(cfg.AGENT_INSTALL_DIR) / "runs" / f"at-{self.run_id}"
        out_dir.mkdir(parents=True, exist_ok=True)
        token = re.sub(r"[^A-Za-z0-9_.-]", "_", self.model_id)[:60]
        out_path = out_dir / f"stick-{self._n}-{token}.json"
        # A failed run writes nothing; a stale file here would be read as this run's result.
        out_path.unlink(missing_ok=True)
        benv = dict(os.environ, PYTHONUNBUFFERED="1", HF_HUB_DISABLE_PROGRESS_BARS="1")
        level = req["concurrency"][0]
        integ = _bl.PowerIntegrator(_live_power_w) if measure.get("energy") else None
        t0 = time.monotonic()
        if integ:
            integ.start()
        rc, cancelled, elapsed = _bl.run_level_subprocess(
            _bl.build_cmd(rt["python"], rt["script"], url, req, level, str(out_path)),
            benv, _autotune_put, self.model_id, level, _autotune_cancel_event,
            _autotune_track_aux, _autotune_untrack_aux)
        wh, esrc = integ.stop() if integ else (None, None)
        wall = elapsed if elapsed is not None else (time.monotonic() - t0)
        if cancelled:
            return {"ok": False, "error": "cancelled"}
        try:
            payload = json.loads(out_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"ok": False, "error": f"speed-bench produced no output (rc={rc})"}
        s = _bl.level_summary(payload, wall)["all"]
        return {"ok": rc in (0, 1) and bool(s.get("pred_tps")) and not s.get("failed"), "decode_tps": s.get("pred_tps"),
                "prefill_tps": s.get("prompt_tps"), "latency_s": s.get("latency_s"), "agg_tps": s.get("agg_pred_tps"),
                "accept": s.get("accept_rate"), "completion_tokens": s.get("completion_tokens"),
                "seconds": round(wall, 1), "energy_wh": wh, "energy_source": esrc, "failed": s.get("failed"),
                "error": _bl.stick_error(rc, s)}

    def kl(self, args, write_base):
        """Writes the f16 KL base, or scores the current args against it."""
        ppl = _autotune_perplexity_bin(self.bin_path)
        text = _autotune_kl_text()
        if ppl is None or not text.is_file():
            return {"ok": False, "kl": None, "error": "llama-perplexity or kl_text.txt missing"}
        hf_arg = _bench_get_hf_arg(self.model_id)
        if hf_arg is None:
            return {"ok": False, "kl": None, "error": "no HF reference for model"}
        base = _bl.bench_dir(_require_ctx().config.AGENT_INSTALL_DIR) / "runs" / f"at-{self.run_id}" / "base.kld"
        base.parent.mkdir(parents=True, exist_ok=True)
        cmd = [str(ppl), "-hf", hf_arg, "-f", str(text), "-c", "2048"] + _at.kl_args(list(args)) \
            + ["--kl-divergence-base", str(base)] + ([] if write_base else ["--kl-divergence"])
        _autotune_put({"type": "line", "model_id": self.model_id, "text": "[autotune] " + " ".join(cmd)})
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    text=True, encoding="utf-8", errors="replace", close_fds=True, env=self.env,
                                    start_new_session=True,
                                    **({"cwd": os.path.dirname(self.bin_path)} if self.bin_path else {}))
        except OSError as e:
            return {"ok": False, "kl": None, "error": str(e)[:200]}
        _autotune_track_aux(proc)
        timed_out = False
        try:
            out, _ = proc.communicate(timeout=1800)
        except subprocess.TimeoutExpired:
            timed_out = True
            with best_effort("autotune kl: kill on timeout", log=log):
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            with best_effort("autotune kl: reap after timeout", log=log):
                proc.wait(timeout=5)
            out = ""
        finally:
            _autotune_untrack_aux()
        for line in (out or "").splitlines()[-40:]:
            _autotune_put({"type": "line", "model_id": self.model_id, "text": line})
        kl = None if write_base else _at.parse_kl(out or "")
        stats = None if write_base else (_at.parse_kl_stats(out or "") or None)
        ok = not timed_out and proc.returncode == 0 and (write_base or kl is not None)
        if timed_out:
            err = "llama-perplexity timed out"
        elif proc.returncode < 0:
            err = (f"llama-perplexity crashed (signal {-proc.returncode}) — the binary looks incompatible "
                   "with the installed llama.cpp libraries; reinstall the llama.cpp tools")
        else:
            err = f"llama-perplexity rc={proc.returncode}"
        return {"ok": ok, "kl": kl, "stats": stats, "error": None if ok else err}


_llama_help_cache: dict[str, set] = {}
_HELP_MIN_VALUED = 5


def _llama_help_valued(bin_path: "Optional[str]" = None) -> Optional[set]:
    """Long llama-server options that take a value, from `--help`; cached per binary path+mtime."""
    b = bin_path or _require_ctx().config.LLAMA_BIN or ""
    if not b:
        return None
    try:
        key = f"{b}:{os.stat(b).st_mtime_ns}"
    except OSError:
        return None
    if key in _llama_help_cache:
        return _llama_help_cache[key]
    try:
        env = os.environ.copy()
        parent = str(Path(b).parent)
        existing = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = f"{parent}:{existing}" if existing else parent
        r = subprocess.run([b, "--help"], capture_output=True, text=True, errors="replace",
                           timeout=20, env=env, **({"cwd": str(Path(b).parent)} if bin_path else {}))
        found = _at.parse_help_valued((r.stdout or "") + (r.stderr or ""))
    except Exception as e:
        log.warning("llama-server --help failed: %s", e)
        return None
    if len(found) < _HELP_MIN_VALUED:
        log.warning("llama-server --help parsed %d valued options — treating as unusable", len(found))
        return None
    _llama_help_cache[key] = found
    return found


def _autotune_run_all(req: dict) -> None:
    global _autotune_active, _autotune_proc, _autotune_quality
    _autotune_cancel_event.clear()
    run_id = _autotune_run_id
    try:
        env = os.environ.copy()
        parent = str(Path(_require_ctx().config.LLAMA_BIN).parent) if _require_ctx().config.LLAMA_BIN else ""
        existing = env.get("LD_LIBRARY_PATH", "")
        if parent:
            env["LD_LIBRARY_PATH"] = f"{parent}:{existing}" if existing else parent
        env["FORCE_COLOR"] = "0"
        env["PYTHONUNBUFFERED"] = "1"
        # Flip to performance so load timing isn't skewed; restored in finally.
        _perf_job_set("awake", _autotune_put, "autotune")
        rt = _bench_live_runtime()
        sizes = {}
        with best_effort("autotune: catalog sweep", log=log):
            sizes = _llama_catalog_sweep()[0]
        drafts = []
        with best_effort("autotune: cache gguf list", log=log):
            drafts = _list_cache_ggufs(_hf_cache_root())
        runs = req.get("builds") or [None]
        for bi, bpath in enumerate(runs):
            if _autotune_cancel_event.is_set():
                break
            if bpath and len(runs) > 1:
                _autotune_put({"type": "build_start", "build": llama_inventory._build_name(bpath),
                               "path": bpath, "index": bi, "total": len(runs)})
            benv = _build_env(bpath)[0] if bpath else env
            if bpath:
                benv["FORCE_COLOR"] = "0"
                benv["PYTHONUNBUFFERED"] = "1"
            valued = _llama_help_valued(bpath) if bpath else _llama_help_valued()
            if valued is None:
                _autotune_put({"type": "line",
                               "text": "[autotune] could not read llama-server --help; on/off flags are guessed"})
            info = {"run_id": run_id, "runtime": bool(rt["python"] and rt["script"]),
                    "perplexity": _autotune_perplexity_bin(bpath) is not None and _autotune_kl_text().is_file(),
                    "drafts": drafts, "cores": _at.physical_cores(_read_cpuinfo(), os.cpu_count() or 1),
                    "llama_build": "" if bpath else (_llama_build_last or "")}
            # Each build is its own ledger row: the first keeps the run id, later ones get -N.
            sid = run_id if bi == 0 else f"{run_id}-{bi + 1}"
            tag = {"build": llama_inventory._build_name(bpath), "build_path": bpath, "stored_run_id": sid} if bpath else {}
            put = (lambda ev, t=tag: _autotune_put(dict(ev, **t))) if bpath else _autotune_put
            for mid in req["model_ids"]:
                if _autotune_cancel_event.is_set():
                    break
                cp = _llama_read_ini()
                section = dict(cp[mid]) if cp.has_section(mid) else {}
                hf_arg = _bench_get_hf_arg(mid) or ""
                menv = dict(info, target_repo=hf_arg.split(":")[0], target_size=int(sizes.get(mid) or 0))
                menv["valued"] = valued
                cond = None
                with best_effort("autotune: conditions start", log=log):
                    cond = run_conditions.start(_conditions_facts(mid, bin_path=bpath), *run_conditions.samples())
                if isinstance(cond, dict):
                    menv["conditions"] = cond
                    menv["finish_conditions"] = lambda c=cond: run_conditions.finish(c, *run_conditions.samples())
                extra = {"build_name": tag["build"], "build_active": os.path.realpath(bpath) == os.path.realpath(
                    _require_ctx().config.LLAMA_BIN or "")} if bpath else {}
                backend = _AutotuneBackend(mid, benv, run_id, bpath)
                if req.get("mode") == "quality":
                    done = _at.run_quality(mid, section, req, backend, put, _autotune_cancel_event.is_set, menv)
                    _shared.post_tool_run(_require_ctx(), "quality", "llama", sid, mid, done["ok"],
                                          {**_at.ledger_summary(done), **extra}, conditions=done.get("conditions"))
                    continue
                done = _at.run_model(mid, section, req, backend, put, _autotune_cancel_event.is_set, menv)
                _shared.post_tool_run(_require_ctx(), "autotune", "llama", sid, mid, done["ok"],
                                      {**_at.ledger_summary(done), **extra}, conditions=done.get("conditions"))
        cancelled = _autotune_cancel_event.is_set()
        _autotune_put({"type": "done", "ok": not cancelled, "cancelled": cancelled,
                       "count": len(req["model_ids"]) * len(runs)})
    except Exception as e:
        log.error("autotune run error: %s", e, exc_info=True)
        _autotune_put({"type": "done", "ok": False, "error": str(e)})
    finally:
        with best_effort("autotune: restore sleep perf mode", log=log):
            _perf_job_set("sleep", _autotune_put, "autotune")
        # base.kld and the stick JSONs are scratch; the summaries already went out as events.
        with best_effort("autotune: drop run scratch dir", log=log):
            shutil.rmtree(_bl.bench_dir(_require_ctx().config.AGENT_INSTALL_DIR) / "runs" / f"at-{run_id}",
                          ignore_errors=True)
        _autotune_proc = None
        _autotune_untrack_aux()
        with _autotune_lock:
            _autotune_active = False
            _autotune_quality = False


def llama_autotune_preflight(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    """What the tuner can do on this host: cores, RAM/VRAM, KL tooling, speed-bench runtime, drafts."""
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    rt = _bench_live_runtime()
    sizes: dict = {}
    with best_effort("autotune preflight: catalog sweep", log=log):
        sizes = _llama_catalog_sweep()[0]
    gpu: dict = {}
    with best_effort("autotune preflight: gpu", log=log):
        gpu = collect_gpu() or {}
    vram = gpu.get("vram_total_bytes")
    hv = _llama_help_valued()
    pdet = _autotune_perplexity_status()
    drafts = _list_cache_ggufs(_hf_cache_root())
    # Per-model: the draft already in the HF cache, or None.
    drafts_for: dict = {}
    for mid, size in sizes.items():
        hit = _at.find_draft(drafts, mid.rsplit(":", 1)[0], int(size or 0))
        drafts_for[mid] = {"repo": hit["repo"], "file": hit["file"], "size": hit["size"]} if hit else None
    return {"ok": True, "busy": bool(_bench_active or _autotune_active), "unit_active": _llama_unit_active(),
            "autotune_active": bool(_autotune_active), "quality_active": bool(_autotune_active and _autotune_quality),
            "help_valued": {"ok": hv is not None, "count": len(hv or ())},
            "llama_build": _llama_build_last or "",
            "cores": _at.physical_cores(_read_cpuinfo(), os.cpu_count() or 1),
            "perplexity": pdet["ok"],
            "perf": power_snapshot(fresh=True),
            "perplexity_detail": {"present": pdet["present"], "kl_text": pdet["kl_text"],
                                  "runnable": pdet["runnable"], "rc": pdet["rc"], "hint": pdet["hint"]},
            "runtime": {"ok": bool(rt["python"] and rt["script"]), **rt},
            "drafts": drafts, "drafts_for": drafts_for, "sizes": sizes,
            "vram_total_mb": int(vram // (1024 * 1024)) if isinstance(vram, (int, float)) and vram else None,
            "ram_total_mb": _ram_total_mb()}


def llama_autotune_run(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    global _autotune_active, _autotune_run_id, _autotune_quality
    cache_root = _hf_cache_root()
    try:
        req = _at.validate_request(body or {}, cache_root=cache_root, v1_args=_autotune_build_optional_args)
    except (ValueError, TypeError, AttributeError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    builds = _validate_builds(body.get("builds"))
    if builds:
        req["builds"] = builds
    if req.get("mode") == "quality" and builds:
        for bp in builds:
            if _autotune_perplexity_bin(bp) is None:
                raise HTTPException(status_code=400,
                                    detail=f"llama-perplexity missing in {llama_inventory._build_name(bp)}")
        if not _autotune_kl_text().is_file():
            return {"ok": False, "error": "the KL reference text is missing from the agent's bench directory."}
    elif req.get("mode") == "quality":
        pdet = _autotune_perplexity_status()
        if not pdet["ok"]:
            return {"ok": False, "error": pdet["hint"]}
    # Refuse to start if llama-server is running — port/VRAM would collide.
    if _llama_unit_active():
        return {"ok": False, "error": f"{_llama_effective_unit()} is running — stop it before auto-tune"}
    with _autotune_lock:
        if _autotune_active or _bench_active:
            return {"ok": False, "error": "Another benchmark or auto-tune is in progress"}
        if _switch_lock.locked():
            return {"ok": False, "error": "A build switch is running"}
        _autotune_active = True
        _autotune_quality = req.get("mode") == "quality"
        _autotune_run_id = uuid.uuid4().hex[:12]
        # Reset the buffer before the lock drops: a stream landing between
        # active=True and start_run would replay the prior run's stale done.
        with _autotune_cond:
            _autotune_replay.start_run(_autotune_run_id)
    threading.Thread(target=_autotune_run_all, args=(req,), daemon=True).start()
    return {"ok": True, "run_id": _autotune_run_id}


def llama_autotune_stream(
    authorization: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
    last_event_id: Optional[str] = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse:
    _require_ctx().check_stream_auth(authorization, token, "/llama/autotune/stream")
    _llama_check_enabled()
    return _shared.bench_replay_sse(
        _autotune_replay, _autotune_cond, lambda: _autotune_active, last_event_id)


def llama_autotune_cancel(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    return _autotune_cancel_impl(['llama-server'])


def _autotune_cancel_impl(strays: list) -> dict[str, Any]:
    """Cancel the tuning run: the aux (bench/KL) group first, then the tracked server group."""
    _autotune_cancel_event.set()
    aux, aux_pgid = _autotune_aux_proc, _autotune_aux_pgid
    if aux is not None and aux.poll() is None:
        with best_effort("autotune cancel: terminate aux group", log=log):
            if aux_pgid is not None:
                try: os.killpg(aux_pgid, signal.SIGTERM)
                except ProcessLookupError: pass  # group already gone
            else:
                aux.terminate()
            try:
                aux.wait(timeout=3)
            except subprocess.TimeoutExpired:
                if aux_pgid is not None:
                    try: os.killpg(aux_pgid, signal.SIGKILL)
                    except ProcessLookupError: pass  # group already gone
                else:
                    aux.kill()
    proc, pgid = _autotune_proc, _autotune_pgid
    if proc is None:
        res = _pkill_strays(strays, "autotune cancel") if strays else {"ok": True}
        if res["ok"]:
            res["msg"] = "no tracked autotune process"
        return res
    try:
        if pgid is not None:
            # tolerate the group already being gone
            try: os.killpg(pgid, signal.SIGTERM)
            except ProcessLookupError: pass
        try: proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            if pgid is not None:
                try:
                    # force-kill; tolerate the group already being gone
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except Exception as e:
                    log.warning("autotune cancel: killpg SIGKILL failed: %s", e)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            log.warning("autotune cancel: process %s survived SIGKILL", proc.pid)
            return {"ok": False, "error": "autotune process did not terminate"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True}


# ── Route registration ────────────────────────────────────────────────

def llama_tools_state(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    """Whether a bench/autotune job is running, for the manager Tools view."""
    _require_ctx().check_bearer(authorization)
    return {"ok": True, "bench_active": bool(_bench_active),
            "autotune_active": bool(_autotune_active),
            "quality_active": bool(_autotune_active and _autotune_quality)}


def llama_builds_endpoint(rescan: bool = Query(default=False),
                          authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    """Installed llama.cpp builds on this host; scans on first call or ?rescan=1."""
    ctx = _require_ctx()
    ctx.check_bearer(authorization); _llama_check_enabled()
    cfg = ctx.config
    res = None if rescan else llama_inventory.cached()
    if res is None:
        res = llama_inventory.scan(cfg, llama_install.installed_build_id,
                                   str(llama_install._build_root(cfg)), _llama_seen_builds_file(),
                                   plain_check=_switch_preflight, live_bin=_llama_live_binary())
    return res


def _llama_seen_builds_file() -> Path:
    return Path(_require_ctx().config.AGENT_INSTALL_DIR) / "data" / "llama-builds-seen.json"


_switch_lock = threading.Lock()
_SWITCH_READY_TIMEOUT_S = 120
_SWITCH_LOCK_WAIT_S = 5.0
_SWITCH_BACK_WAIT_S = 420.0
# Build a multi-build run started on (#1400): {"path", "model", "owner": "live"|"reportcard"}; mirrors the file.
_build_return: "Optional[dict]" = None


def _build_return_file() -> Path:
    return Path(_require_ctx().config.AGENT_INSTALL_DIR) / "data" / "llama-build-return.json"


def _build_return_load() -> "Optional[dict]":
    """Reads the return note left on disk into _build_return; None when absent or unreadable."""
    global _build_return
    try:
        doc = json.loads(_build_return_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = None
    _build_return = doc if isinstance(doc, dict) and doc.get("path") else None
    return _build_return


def _build_return_note(path: str, model: "Optional[str]", owner: str) -> None:
    """Saves the build to return to; keeps an existing note so the first start build wins."""
    global _build_return
    if _build_return or not path:
        return
    doc = {"path": path, "model": model or None, "owner": owner}
    with best_effort("build return: write note", log=log):
        f = _build_return_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_name(f.name + ".tmp")
        tmp.write_text(json.dumps(doc), encoding="utf-8")
        os.replace(tmp, f)
    _build_return = doc


def _build_return_clear() -> None:
    global _build_return
    _build_return = None
    with best_effort("build return: drop note", log=log):
        _build_return_file().unlink(missing_ok=True)


def _build_return_recover() -> None:
    """Switches the service back to the noted start build and reloads its model, then drops the note."""
    note = _build_return
    if not note:
        return
    target = str(note.get("path") or "")
    try:
        if os.path.realpath(_require_ctx().config.LLAMA_BIN or "") == os.path.realpath(target):
            return
        if not os.path.isfile(target):
            log.warning("build return: start build %s is gone; leaving the service as is", target)
            return
        log.info("build return: an unfinished %s run left the service on another build; switching back to %s",
                 note.get("owner"), target)
        res = _switch_build(target, wait_s=_SWITCH_BACK_WAIT_S)
        if not res.get("ok"):
            log.warning("build return: switch back failed: %s", res.get("error"))
            return
        _build_return_clear()
        model = note.get("model")
        if model:
            loaded, why = _live_load_and_wait(model)
            if not loaded:
                log.warning("build return: reload of %s failed: %s", model, why)
    except Exception as e:
        log.error("build return error: %s", e, exc_info=True)
    finally:
        if _build_return is note:
            _build_return_clear()


def _llama_exec_tokens() -> "list[str]":
    """Effective ExecStart= of the llama unit as tokens (binary first), drop-ins included; raises when missing."""
    info = llama_unit_info()
    if info.get("exec_start"):
        tokens = shlex.split(info["exec_start"])
        if tokens:
            return tokens
    svc_path = _llama_svc_file_path()
    if not svc_path:
        raise ValueError(_NO_UNIT_ERR)
    for line in Path(svc_path).read_text().splitlines():
        s = line.strip()
        if s.startswith("ExecStart="):
            if s.endswith("\\"):
                raise ValueError("the service's start command spans several lines; switch it by hand")
            return shlex.split(s[len("ExecStart="):].strip())
    raise ValueError("ExecStart line not found in the llama-server service file")


def _switch_preflight(target: str) -> "tuple[bool, Optional[str]]":
    """Runs target --version with the service unit's working folder and Environment= variables."""
    svc_path = _llama_svc_file_path()
    try:
        if not svc_path:
            raise FileNotFoundError(_NO_UNIT_ERR)
        cwd, extra = llama_inventory.unit_run_context(Path(svc_path).read_text())
    except OSError:
        cwd, extra = None, {}
    if cwd and not os.path.isdir(cwd):
        cwd = None
    try:
        r = subprocess.run([target, "--version"], capture_output=True, text=True, cwd=cwd,
                           env={**os.environ, **extra},
                           timeout=llama_inventory.PROBE_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return False, "the version check timed out"
    except OSError as e:
        return False, f"could not run it: {e}"
    if r.returncode != 0:
        first = next((ln.strip() for ln in ((r.stderr or "") + (r.stdout or "")).splitlines() if ln.strip()), "")
        if first.startswith(target + ": "):
            first = first[len(target) + 2:]
        return False, first[:200] or f"exit {r.returncode}"
    return True, None


def _switch_unit_show() -> dict:
    out: dict = {}
    with best_effort("switch: systemctl show", log=log):
        r = subprocess.run(["systemctl", "show", "-p", "ActiveState,NRestarts",
                            _llama_effective_unit()],
                           capture_output=True, text=True, timeout=5)
        for ln in (r.stdout or "").splitlines():
            k, _, v = ln.partition("=")
            out[k] = v
    return out


def _switch_wait_ready() -> "tuple[bool, Optional[str]]":
    """Polls /health until 200; stops early when the unit fails or restarts itself."""
    url = (_llama_effective_api_url() or "http://localhost:8080").rstrip("/")
    base = _switch_unit_show().get("NRestarts")
    deadline = time.monotonic() + _SWITCH_READY_TIMEOUT_S
    while time.monotonic() < deadline:
        with best_effort("switch: health probe", log=None):
            if requests.get(f"{url}/health", timeout=2).status_code == 200:
                return True, None
        st = _switch_unit_show()
        if st.get("ActiveState") == "failed":
            return False, "the server failed to start"
        if base is not None and st.get("NRestarts") not in (None, base):
            return False, "the server crashed on start"
        time.sleep(2)
    return False, f"the server did not answer within {_SWITCH_READY_TIMEOUT_S} s"


_UNIT_ETC = "/etc/systemd/system"
_AGENT_DROPIN = "50-llm-systems-agent.conf"


def _file_exec_tokens(path: str, last: bool) -> "Optional[list[str]]":
    """ExecStart= tokens set in a unit or drop-in file (first or last non-empty one); None when unreadable or unparsable."""
    try:
        lines = Path(path).read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    found: "list[str]" = []
    for line in lines:
        s = line.strip()
        if s.startswith("ExecStart="):
            v = s[len("ExecStart="):].strip()
            if s.endswith("\\"):
                return None
            if v:
                try:
                    found = shlex.split(v)
                except ValueError:
                    return None
                if not last:
                    return found
    return found


def _restore_exec_tokens(unit: str, svc_path: str) -> "Optional[list[str]]":
    """ExecStart the wrapper's restore op would leave in place (mirrors its order); None when unknown."""
    dropin = os.path.join(_UNIT_ETC, f"{unit}.d", _AGENT_DROPIN)
    if os.path.isfile(dropin + ".llmsys-bak"):
        return _file_exec_tokens(dropin + ".llmsys-bak", last=True) or _file_exec_tokens(svc_path, last=False)
    if os.path.exists(dropin):
        return _file_exec_tokens(svc_path, last=False)
    if os.path.isfile(svc_path + ".llmsys-bak"):
        return _file_exec_tokens(svc_path + ".llmsys-bak", last=False)
    return None


def _same_exec(a: "Optional[list[str]]", b: "list[str]") -> bool:
    """Same arguments and the same binary after symlinks are resolved."""
    return bool(a and b) and a[1:] == b[1:] and os.path.realpath(a[0]) == os.path.realpath(b[0])


def _switch_restore(unit: str, svc_path: str, tokens: "list[str]") -> "Optional[dict]":
    """Undoes the last service edit when that leaves tokens in effect; None when it would not."""
    if not tokens or not _same_exec(_restore_exec_tokens(unit, svc_path), tokens):
        return None
    res = _shared.svcconfig_op(_SVCCONFIG_WRAPPER, "restore", unit) or {}
    _unit_info_invalidate()
    if not res.get("ok"):
        return None
    try:
        now = shlex.split(llama_unit_info(force=True).get("exec_start") or "")
    except ValueError:
        now = []
    if not _same_exec(now, tokens):
        return None
    rs = _shared.svcconfig_op(_SVCCONFIG_WRAPPER, "restart", unit, timeout=30) or {}
    return {"ok": True} if rs.get("ok") else {"ok": False, "error": f"restart failed: {rs.get('error')}"}


def _switch_apply(tokens: "list[str]") -> dict:
    svc_path = _llama_svc_file_path()
    if not svc_path:
        return {"ok": False, "error": _NO_UNIT_ERR}
    unit = _llama_effective_unit()
    new_wrapper = _shared.wrapper_version(_SVCCONFIG_WRAPPER) >= 3
    vendor = not svc_path.startswith(_UNIT_ETC + "/")
    restored = _switch_restore(unit, svc_path, tokens) if new_wrapper and vendor else None
    if restored is not None:
        _unit_info_invalidate()
        reconcile_now()
        return restored
    res = _shared.svcconfig_apply(
        _SVCCONFIG_WRAPPER, svc_path, tokens, sudoers_hint="llm-svcconfig-apply",
        restart_unit=unit, restart_timeout=30, **({"unit": unit} if new_wrapper else {}))
    _unit_info_invalidate()
    reconcile_now()
    return res


def _switch_log_tail() -> "list[str]":
    lines: "list[str]" = []
    with best_effort("switch: journal tail", log=log):
        r = subprocess.run(["journalctl", "-u", _llama_effective_unit(), "-n", "12",
                            "--no-pager", "-o", "cat"], capture_output=True, text=True, timeout=5)
        lines = [ln[:300] for ln in (r.stdout or "").splitlines()][-12:]
    log_file = _require_ctx().config.LLAMA_LOG_FILE
    if not lines and log_file:
        with best_effort("switch: log file tail", log=log):
            with open(log_file, "rb") as f:
                f.seek(max(0, os.path.getsize(log_file) - 16384))
                lines = [ln[:300] for ln in f.read().decode(errors="replace").splitlines()][-12:]
    if not lines:
        unit = _llama_effective_unit()
        lines = [f"the agent cannot read the server log; run: journalctl -u {unit} -n 50"]
    return lines


def _switch_persist(target: str) -> str:
    cfg = _require_ctx().config
    path = getattr(cfg, "_loaded_from", None)
    if not path:
        raise RuntimeError("no agent_config.yaml is loaded")
    backup = llama_inventory.set_yaml_key(path, "LLAMA_BIN", target)
    cfg.LLAMA_BIN = target
    llama_inventory.remember(target, _llama_seen_builds_file())
    return backup


def llama_builds_activate(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    """Makes a listed build the one the llama-server service runs; switches back on failure."""
    ctx = _require_ctx()
    ctx.check_bearer(authorization); _llama_check_enabled()
    target = str((body or {}).get("path") or "")
    if ctx.config.AGENT_OS != "linux" or not Path(_llama_svc_file_path()).is_file():
        return {"ok": False, "error": "switching needs llama-server running as a systemd service on Linux"}
    if target and llama_inventory.cached() is None:
        llama_inventory.scan(ctx.config, llama_install.installed_build_id,
                             str(llama_install._build_root(ctx.config)), _llama_seen_builds_file(),
                             plain_check=_switch_preflight, live_bin=_llama_live_binary())
    row = llama_inventory.listed_build(target) if target else None
    if not row:
        return {"ok": False, "error": "that build is not in the current list; rescan and try again"}
    if row.get("active"):
        return {"ok": False, "error": "that build is already active"}
    if not row.get("ok"):
        return {"ok": False, "error": "that build failed its version check"}
    if not _switch_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="a switch is already running")
    try:
        if _bench_active or _autotune_active or _build_running:
            raise HTTPException(status_code=409, detail="a benchmark, tuning run or update is running")
        # A Report Card run names its start build; a switch without one is the operator's own pick.
        back_to = str((body or {}).get("return_to") or "")
        if back_to:
            _build_return_note(back_to, None, "reportcard")
        res = _switch_build_locked(row["path"])
        if res.get("ok") and (not back_to or not _build_return
                              or os.path.realpath(row["path"]) == os.path.realpath(_build_return["path"])):
            _build_return_clear()
        return res
    finally:
        _switch_lock.release()


def llama_builds_return(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    """Starts the switch back of a Report Card run the manager no longer runs; started=False when nothing to do."""
    _require_ctx().check_bearer(authorization); _llama_check_enabled()
    owner = str((body or {}).get("owner") or "reportcard")
    if not _build_return or _build_return.get("owner") != owner:
        return {"ok": True, "started": False}
    if _bench_active or _autotune_active or _build_running or _switch_lock.locked():
        return {"ok": True, "started": False, "error": "a benchmark, tuning run, update or switch is running"}
    threading.Thread(target=_build_return_recover, name="llama-build-return", daemon=True).start()
    return {"ok": True, "started": True}


def _switch_build_locked(target: str) -> dict:
    """Points the llama-server service at target and restarts it; the caller holds _switch_lock."""
    try:
        tokens = _llama_exec_tokens()
    except (OSError, ValueError) as e:
        return {"ok": False, "error": str(e)}
    current = (_require_ctx().config.LLAMA_BIN or "").strip() or _llama_live_binary()
    if not tokens or not current or os.path.realpath(tokens[0]) != os.path.realpath(current):
        return {"ok": False, "error": "the service does not run LLAMA_BIN directly; switch it by hand"}
    log.info("llama build switch: %s -> %s", tokens[0], target)
    res = llama_inventory.switch(
        target, tokens, preflight=_switch_preflight, apply_exec=_switch_apply,
        wait_ready=_switch_wait_ready, persist=_switch_persist, log_tail=_switch_log_tail)
    llama_inventory.forget_cache()
    log.info("llama build switch result: ok=%s stage=%s", res.get("ok"), res.get("stage"))
    return res


def _switch_build(path: str, wait_s: "Optional[float]" = None) -> dict:
    """Switches the service to path, waiting up to wait_s (default _SWITCH_LOCK_WAIT_S) for a running switch to finish."""
    if not _switch_lock.acquire(timeout=_SWITCH_LOCK_WAIT_S if wait_s is None else wait_s):
        return {"ok": False, "error": "a switch is already running"}
    try:
        return _switch_build_locked(path)
    finally:
        _switch_lock.release()


_ROUTES: tuple = (
    ("GET",    "/llama/state",                    llama_state_endpoint),
    ("GET",    "/llama/server/status",            llama_server_status_endpoint),
    ("POST",   "/llama/server/start",             llama_server_start_endpoint),
    ("POST",   "/llama/server/stop",              llama_server_stop_endpoint),
    ("POST",   "/llama/server/restart",           llama_server_restart_endpoint),
    ("POST",   "/llama/mode",                     llama_mode_post),
    ("POST",   "/llama/settings/save",            llama_settings_save),
    ("POST",   "/llama/server/wake",              llama_server_wake_endpoint),
    ("GET",    "/llama/server/svcconfig",         llama_svcconfig_get),
    ("POST",   "/llama/server/svcconfig",         llama_svcconfig_post),
    ("GET",    "/llama/log/tail",                 llama_log_tail),
    ("GET",    "/llama/log/stream",               llama_log_stream),
    ("GET",    "/llama/models",                   llama_models_endpoint),
    ("GET",    "/llama/models/sizes",              llama_model_sizes_endpoint),
    ("POST",   "/llama/openai/chat/completions",  llama_openai_chat),
    ("POST",   "/llama/openai/completions",       llama_openai_completions),
    ("POST",   "/llama/load",                     llama_load_endpoint),
    ("POST",   "/llama/unload",                   llama_unload_endpoint),
    ("GET",    "/llama/config",                   llama_config_get),
    ("POST",   "/llama/config",                   llama_config_post),
    ("DELETE", "/llama/config/{model_id:path}",   llama_config_delete),
    ("POST",   "/llama/download",                 llama_download_endpoint),
    ("POST",   "/llama/download/cancel",          llama_download_cancel),
    ("GET",    "/llama/download/stream",          llama_download_stream),
    ("POST",   "/llama/build",                    llama_build),
    ("GET",    "/llama/build/stream",             llama_build_stream),
    ("GET",    "/llama/builds",                   llama_builds_endpoint),
    ("POST",   "/llama/builds/activate",          llama_builds_activate),
    ("POST",   "/llama/builds/return",            llama_builds_return),
    ("GET",    "/llama/cache",                    llama_cache_list),
    ("GET",    "/llama/cache/gguf",               llama_cache_gguf),
    ("POST",   "/llama/cache/prune",              llama_cache_prune),
    ("POST",   "/llama/cache/rm",                 llama_cache_rm),
    ("GET",    "/llama/hf-trending",              llama_hf_trending),
    ("POST",   "/llama/bench/run",                llama_bench_run),
    ("GET",    "/llama/bench/stream",             llama_bench_stream),
    ("POST",   "/llama/bench/cancel",             llama_bench_cancel),
    ("POST",   "/llama/bench/perf-mode",          llama_bench_perf_mode),
    ("GET",    "/llama/bench/live/preflight",     llama_bench_live_preflight),
    ("GET",    "/llama/run-conditions",           llama_run_conditions),
    ("POST",   "/llama/bench/live/setup",         llama_bench_live_setup),
    ("POST",   "/llama/bench/live/run",           llama_bench_live_run),
    ("GET",    "/llama/autotune/preflight",       llama_autotune_preflight),
    ("POST",   "/llama/autotune/run",             llama_autotune_run),
    ("GET",    "/llama/autotune/stream",          llama_autotune_stream),
    ("POST",   "/llama/autotune/cancel",          llama_autotune_cancel),
    ("GET",    "/llama/tools/state",              llama_tools_state),
)


def register_routes(app) -> None:
    for method, path, handler in _ROUTES:
        app.add_api_route(path, handler, methods=[method])


def start_background() -> "Optional[asyncio.Task]":
    """Start the /models/sse listener; the perf controller is the tick-driven arbiter now."""
    with best_effort("llama: start-time detection", log=log):
        llama_startup_detect()
    _maybe_start_sse_listener()
    with best_effort("llama: record active build", log=log):
        if _require_ctx().config.LLAMA_ENABLED:
            llama_inventory.remember(_require_ctx().config.LLAMA_BIN or "", _llama_seen_builds_file())
    with best_effort("llama: build return on start", log=log):
        if _require_ctx().config.LLAMA_ENABLED and _build_return_load():
            threading.Thread(target=_build_return_recover, name="llama-build-return", daemon=True).start()
    return None
