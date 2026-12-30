#!/usr/bin/env python3
"""
================================================================================
llm-systems-manager.py  —  LLM Systems Manager  (version: see __version__ below)
================================================================================
Flask backend for the LLM Systems Manager. Runs on
the main Linux host. Collects local GPU, CPU, RAM, disk,
network, UPS, and llama.cpp metrics on a dynamic 2-30 second interval driven
by GPU performance level and LMS activity. Receives remote LM Studio metrics
from the llm-systems-manager-agent via HTTP POST. All metric history is
persisted in InfluxDB via the alarm engine; SQLite holds the small manager
tables (data/manager.db), the admin audit log (data/audit.db) and hourly
energy accounting (data/energy.db). Serves the frontend index.html.

Dependencies / Requirements:
    Python 3.10+
    pip install flask psutil requests
    lm-sensors, liquidctl (optional, for hardware monitoring)
    sudo access for systemctl (llama_server.service)

Local endpoints served:
    GET  /                              — frontend index.html
    GET  /api/metrics                   — latest full system snapshot
    GET  /api/history                   — scalar time-series (proxies alarm engine / InfluxDB)
    GET  /api/history/hosts             — every host's history for a few fields, keyed by hostname
    GET  /api/alert                     — current alert flags
    GET  /api/config                    — dynamic poll interval
    GET  /api/llama-state               — llama server state + model + port
    POST /api/llm/server/start          — start llama_server.service
    POST /api/llm/server/stop           — stop llama_server.service
    POST /api/llm/server/restart        — restart llama_server.service
    GET  /api/llm/server/status         — systemctl status output
    GET  /api/llm/server/log/stream     — SSE: live llama-server log tail
    GET  /api/llm/server/log/tail       — last 50 filtered log lines (JSON)
    GET  /api/llm/models                — proxy /v1/models from llama-server
    POST /api/llm/load                  — load a model in llama-server
    POST /api/llm/unload                — unload a model from llama-server
    POST /api/llm/mode                  — switch a self-managed llama-server to multi-model mode
    POST /api/llm/settings/save         — save the detected llama-server settings
    GET  /api/llm/config                — read config.ini
    POST /api/llm/config                — write config.ini
    DELETE /api/llm/config/<model>      — remove model section from config.ini
    POST /api/llm/download              — start HuggingFace model download
    GET  /api/llm/download/stream       — SSE: download progress
    GET  /api/llm/cache                 — list HF cache
    GET  /api/llm/cache/gguf            — list .gguf files in the HF cache
    GET  /api/llm/model-meta            — author-recommended sampling for a model (HF sidecar/card)
    GET  /api/llm/draft-candidates      — smallest same-family instruct GGUF on HF for speculative decoding
    POST /api/llm/cache/prune           — prune HF cache detached revisions
    POST /api/llm/cache/rm              — remove HF cached repo
    GET  /api/llm/hf-trending           — top HF models 27-35B by downloads
    POST /api/remote/lmstudio           — receive LM Studio agent payload
    GET  /api/lmstudio/metrics          — latest LM Studio metrics
    GET  /api/lmstudio/models           — proxy /v1/models from LM Studio
    GET  /api/lmstudio/server/status    — lms server status (proxied via primary LMS agent)
    POST /api/lmstudio/server/start     — lms server start (proxied via primary LMS agent)
    POST /api/lmstudio/server/stop      — lms server stop (proxied via primary LMS agent)
    POST /api/lmstudio/server/restart   — lms server stop+start (proxied via primary LMS agent)
    POST /api/lmstudio/settings/save    — save the detected LM Studio settings
    GET  /api/lmstudio/server/log       — recent LMS server log (proxied via primary LMS agent)
    POST /api/lmstudio/load             — load model in LM Studio (saved load preferences fill unset keys)
    GET/PUT/DELETE /api/lmstudio/load-prefs — per-model LM Studio load preferences (tuned load options)
    POST /api/lmstudio/unload           — unload model from LM Studio
    POST /api/lmstudio/download         — start LM Studio model download (proxied via primary LMS agent)
    GET  /api/layout                    — load card layout JSON
    POST /api/layout                    — save card layout JSON
    GET  /proxy/llmchat/<path>          — reverse proxy for LLM Chat UI
    GET  /llm/log                       — standalone llama log viewer page
    GET  /api/benchmark/live/preflight  — live-bench prefetch/setup readiness (proxied)
    POST /api/benchmark/live/setup      — live-bench prefetch a bench binary (proxied)
    POST /api/benchmark/live/run        — start a live-bench run (proxied)
    POST /api/benchmark/live/store      — agent posts a finished live-bench run (bearer-gated)
    GET  /api/benchmark/live/runs       — list stored live-bench runs for a model/agent
    GET  /api/benchmark/live/runs/<id>  — full stored live-bench run
    POST /api/benchmark/live/runs/<id>/baseline — pin a run as the baseline for its model
    DELETE /api/benchmark/live/runs/<id> — delete one stored live-bench run
    DELETE /api/benchmark/live/runs     — delete all stored live-bench runs for a model
    GET  /api/benchmark/live/hosts      — approved llama hosts, marked loaded for a model
    POST /api/benchmark/live/fleet      — run a live-bench preset on every host with a model loaded
    GET  /api/benchmark/live/fleet/<id> — fleet job status, per-host results, ranking
    POST /api/benchmark/live/fleet/<id>/cancel — cancel a running fleet job
    GET  /api/benchmark/live/speed      — newest measured speed per agent for a model
================================================================================
"""

# Defer annotation evaluation on every Python version. Without this, bare
# names in module-level annotations (Any, Optional, etc.) must be imported
# before the line they appear on — Python 3.14+ defers by default (PEP 649),
# pre-3.14 does not, and that split between the dev box (3.14) and the prod
# box (3.13) bit us once already.
from __future__ import annotations

import base64
import contextlib
import functools
import hashlib
import hmac
import secrets
import json
import math
import os
import sys
import time
import sqlite3
import subprocess
import tempfile
import threading
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any  # Required pre-Python 3.14; 3.14+ defers annotation eval (PEP 649).

# ---------------------------------------------------------------------------
# Bootstrap — make the shared schema/loader importable.
# The systemd unit launches this file directly, so Python only puts
# backend/ on sys.path. Add the repo root (/opt/llm-systems-manager) so the
# top-level `config` package resolves. The manager lives at:
#   <repo_root>/llm-systems-manager/backend/llm-systems-manager.py
# so the repo root is three parents up from __file__.
# ---------------------------------------------------------------------------
_REPO_ROOT_PATH = Path(__file__).resolve().parents[2]
_REPO_ROOT = str(_REPO_ROOT_PATH)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from config.unified_config import settings, CONFIG_PATH  # noqa: E402

import logging
import logging.handlers

# ---------------------------------------------------------------------------
# Logging configuration — sourced from settings.paths + settings.logging.
# Per-service override: settings.manager.log_level wins over [logging].level.
# ---------------------------------------------------------------------------
LOG_DIR   = settings.paths.log_dir
LOG_FILE  = os.path.join(LOG_DIR, "llm-systems-manager.log")

os.makedirs(LOG_DIR, exist_ok=True)

_log_formatter = logging.Formatter(
    settings.logging.format,
    datefmt=settings.logging.datefmt,
)

log = logging.getLogger("llm-systems-manager")
log.setLevel(getattr(logging, settings.manager.log_level.upper(), logging.INFO))

_console_handler = logging.StreamHandler()
_console_handler.setFormatter(_log_formatter)
log.addHandler(_console_handler)

_file_handler = logging.handlers.RotatingFileHandler(
    LOG_FILE,
    maxBytes=settings.paths.log_max_bytes,
    backupCount=settings.paths.log_backup_count,
    encoding="utf-8",
)
_file_handler.setFormatter(_log_formatter)
try:
    log.addHandler(_file_handler)
except PermissionError:
    # If we can't write to /var/log, log silently — don't crash the app
    pass

import re
import urllib.parse
import signal

import requests
import socket
from flask import Flask, jsonify, request as flask_request, Response, send_file, redirect, g, has_request_context


_HOSTNAME = socket.gethostname()


def _local_hostname() -> str:
    """Identifies which server produced a metric — flows through to the alarm
    engine so alerts/dropdowns can show the originating device."""
    return _HOSTNAME

# ---------------------------------------------------------------------------
# Version — single source of truth. Update this string only; the startup
# banner reads it. Bump suffix (-1, -2, …) for same-day iterations; roll
# the date for a new day's first change.
# ---------------------------------------------------------------------------
__version__ = "v2026.12.29-1"

# Wall-clock at first import (Cheroot main process); the shutdown banner
# reads it for the uptime line.
_startup_ts: float = time.time()

# Sibling-module imports: provider_state.STORE holds per-(provider, agent_id)
# telemetry; providers registers ProviderSpecs at import time.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import provider_state  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle
from durable_io import copy_private, keep_damaged, read_object, write_durable  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle
from _best_effort import best_effort  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle
from _safe_js import safe_js  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle
import providers       # type: ignore[import-not-found]  # noqa: E402,F401  # side-effect: registers specs
import stream_pool     # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle
import tls_roles       # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle
import stream_health   # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle
import rate_counter    # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #797
import sse_daemon     # type: ignore[import-not-found]  # noqa: E402  # leaf, lazy-aiohttp

# Cheroot servers (HTTP + TLS), appended as each binds — read by stream_health
# for live worker-thread + backlog counts.
_cheroot_servers: list = []
import model_profiles  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle
import lms_load_prefs  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #916
import report_card  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #468
import energy  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #470
import manager_db  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #1036
import model_meta  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #878
import draft_candidates  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #889
import bench_live  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #879
import bench_baseline  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #882
import tool_activity  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #775
import tool_queue  # type: ignore[import-not-found]  # sibling; #897
import gateway_usage  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #502
import discord_bot  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #471
import tower        # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #924
import tower_tools  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #924
import tower_check  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #1039
import tower_eval  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #1047
import tower_watch  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #924
import tower_timers  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #1029
import jobs  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #915
import agent_update_all  # type: ignore[import-not-found]  # noqa: E402  # #1423
import companion  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #522
import manager_users  # type: ignore[import-not-found]  # noqa: E402  # sibling
import export_log  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #797
import settings_catalog  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #606
import settings_toml_io  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #606
import telemetry  # type: ignore[import-not-found]  # noqa: E402  # leaf, no cycle; #1266


def _patch_cheroot_flush_noise() -> None:
    """Quiet 'Exception ignored' tracebacks from cheroot's BufferedWriter on
    Python 3.13+: __del__ → close() → flush of a dead fd raises OSError(EBADF).

    Swallows OSError in close() only. Live write-path errors (EPIPE on a
    disconnected SSE client) must propagate so the stream generator dies and
    its pool slot frees promptly (#453). The raw fd is still closed: _pyio
    close() runs raw.close() in a finally around the failing flush.
    """
    try:
        from cheroot import makefile as _cheroot_makefile
    except ImportError:
        return
    _orig_close = _cheroot_makefile.BufferedWriter.close

    def _quiet_close(self):
        try:
            _orig_close(self)
        except OSError:
            pass

    _cheroot_makefile.BufferedWriter.close = _quiet_close


_patch_cheroot_flush_noise()

# ---------------------------------------------------------------------------
# Paths
#
#   _REPO_ROOT_PATH  → /opt/llm-systems-manager                (data/, agent/, llm-systems-alarm-engine/)
#   _PKG_DIR         → /opt/llm-systems-manager/llm-systems-manager  (this package's backend/ + frontend/)
# ---------------------------------------------------------------------------
_PKG_DIR   = Path(__file__).resolve().parent.parent
STATIC_DIR = _PKG_DIR / "frontend"
DATA_DIR   = _REPO_ROOT_PATH / "data"
# LLMSYS_MANAGER_DB (alias LLMSYS_METRICS_DB) redirects the SQLite files (the test suite uses a temp dir).
_DB_PATHS = manager_db.resolve_paths(DATA_DIR)
DB_PATH        = _DB_PATHS["manager"]
AUDIT_DB_PATH  = _DB_PATHS["audit"]
ENERGY_DB_PATH = _DB_PATHS["energy"]
DATA_DIR.mkdir(parents=True, exist_ok=True)
for _p in _DB_PATHS.values():
    _p.parent.mkdir(parents=True, exist_ok=True)
manager_db.rename_legacy_file(DB_PATH)

# ---------------------------------------------------------------------------
# SQLite setup
# ---------------------------------------------------------------------------
import threading as _threading

_db_tls = _threading.local()

def _db_conn(path: Path):
    """Per-thread SQLite connection for `path`; WAL + busy_timeout."""
    conns = getattr(_db_tls, "conns", None)
    if conns is None:
        conns = _db_tls.conns = {}
    conn = conns.get(str(path))
    if conn is None:
        conn = sqlite3.connect(str(path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conns[str(path)] = conn
    return conn


def get_db():
    """Per-thread connection to manager.db (benchmarks, tower, jobs, report cards)."""
    return _db_conn(DB_PATH)


def get_audit_db():
    """Per-thread connection to audit.db (audit_log only)."""
    return _db_conn(AUDIT_DB_PATH)

def init_db():
    """Create non-metric SQLite tables. Metric data lives in InfluxDB via the alarm engine."""
    conn = get_db()
    # Migrate a pre-multi-agent table (UNIQUE(model_id), no agent_id) to the
    # per-agent shape (UNIQUE(model_id, agent_id)) so two agents keep separate
    # results for a same-named model. Existing rows become legacy agent_id=''.
    existing = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_benchmarks'"
    ).fetchone()
    if existing:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(model_benchmarks)").fetchall()]
        if "agent_id" not in cols:
            conn.executescript("""
                ALTER TABLE model_benchmarks RENAME TO _model_benchmarks_old;
                CREATE TABLE model_benchmarks (
                    id          INTEGER PRIMARY KEY,
                    model_id    TEXT NOT NULL,
                    agent_id    TEXT NOT NULL DEFAULT '',
                    avg_gen_tps REAL,
                    avg_ppt_tps REAL,
                    bench_tool  TEXT,
                    switches    TEXT,
                    ts          TEXT,
                    UNIQUE(model_id, agent_id)
                );
                INSERT INTO model_benchmarks
                    (model_id, agent_id, avg_gen_tps, avg_ppt_tps, bench_tool, switches, ts)
                    SELECT model_id, '', avg_gen_tps, avg_ppt_tps, bench_tool, switches, ts
                    FROM _model_benchmarks_old;
                DROP TABLE _model_benchmarks_old;
            """)
            log.info("model_benchmarks migrated to per-agent schema (model_id, agent_id)")
        if "avg_pg_tps" not in cols:
            conn.execute("ALTER TABLE model_benchmarks ADD COLUMN avg_pg_tps REAL")
        if "extra_json" not in cols:
            conn.execute("ALTER TABLE model_benchmarks ADD COLUMN extra_json TEXT")
        # Per-provider keyspace (#357): UNIQUE gains provider so llama and vllm
        # results for one (model_id, agent_id) coexist; old rows become llama.
        cols2 = [r[1] for r in conn.execute("PRAGMA table_info(model_benchmarks)").fetchall()]
        if "provider" not in cols2:
            conn.executescript("""
                ALTER TABLE model_benchmarks RENAME TO _model_benchmarks_old2;
                CREATE TABLE model_benchmarks (
                    id          INTEGER PRIMARY KEY,
                    model_id    TEXT NOT NULL,
                    agent_id    TEXT NOT NULL DEFAULT '',
                    provider    TEXT NOT NULL DEFAULT 'llama',
                    avg_gen_tps REAL,
                    avg_ppt_tps REAL,
                    avg_pg_tps  REAL,
                    bench_tool  TEXT,
                    switches    TEXT,
                    ts          TEXT,
                    extra_json  TEXT,
                    UNIQUE(model_id, agent_id, provider)
                );
                INSERT INTO model_benchmarks
                    (model_id, agent_id, provider, avg_gen_tps, avg_ppt_tps, avg_pg_tps,
                     bench_tool, switches, ts, extra_json)
                    SELECT model_id, agent_id, 'llama', avg_gen_tps, avg_ppt_tps, avg_pg_tps,
                           bench_tool, switches, ts, extra_json
                    FROM _model_benchmarks_old2;
                DROP TABLE _model_benchmarks_old2;
            """)
            log.info("model_benchmarks migrated to per-provider schema (model_id, agent_id, provider)")
        # Per-build keyspace (#1407): one saved result per build; old rows get build ''.
        cols3 = [r[1] for r in conn.execute("PRAGMA table_info(model_benchmarks)").fetchall()]
        if "build_name" not in cols3:
            conn.executescript("""
                ALTER TABLE model_benchmarks RENAME TO _model_benchmarks_old3;
                CREATE TABLE model_benchmarks (
                    id          INTEGER PRIMARY KEY,
                    model_id    TEXT NOT NULL,
                    agent_id    TEXT NOT NULL DEFAULT '',
                    provider    TEXT NOT NULL DEFAULT 'llama',
                    build_name  TEXT NOT NULL DEFAULT '',
                    avg_gen_tps REAL,
                    avg_ppt_tps REAL,
                    avg_pg_tps  REAL,
                    bench_tool  TEXT,
                    switches    TEXT,
                    ts          TEXT,
                    extra_json  TEXT,
                    UNIQUE(model_id, agent_id, provider, build_name)
                );
                INSERT INTO model_benchmarks
                    (model_id, agent_id, provider, avg_gen_tps, avg_ppt_tps, avg_pg_tps,
                     bench_tool, switches, ts, extra_json)
                    SELECT model_id, agent_id, provider, avg_gen_tps, avg_ppt_tps, avg_pg_tps,
                           bench_tool, switches, ts, extra_json
                    FROM _model_benchmarks_old3;
                DROP TABLE _model_benchmarks_old3;
            """)
            log.info("model_benchmarks migrated to per-build schema (model_id, agent_id, provider, build_name)")
    conn.execute("""
            CREATE TABLE IF NOT EXISTS model_benchmarks (
                id          INTEGER PRIMARY KEY,
                model_id    TEXT NOT NULL,
                agent_id    TEXT NOT NULL DEFAULT '',
                provider    TEXT NOT NULL DEFAULT 'llama',
                build_name  TEXT NOT NULL DEFAULT '',
                avg_gen_tps REAL,
                avg_ppt_tps REAL,
                avg_pg_tps  REAL,
                bench_tool  TEXT,
                switches    TEXT,
                ts          TEXT,
                extra_json  TEXT,
                UNIQUE(model_id, agent_id, provider, build_name)
            )
        """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bench_model ON model_benchmarks(model_id, agent_id)")
    # Cross-tool run ledger (#770): one row per completed benchmark/autotune run.
    had_tool_runs = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tool_runs'"
    ).fetchone() is not None
    conn.execute("""
            CREATE TABLE IF NOT EXISTS tool_runs (
                id       INTEGER PRIMARY KEY,
                tool     TEXT NOT NULL,
                model_id TEXT NOT NULL,
                agent_id TEXT NOT NULL DEFAULT '',
                provider TEXT NOT NULL DEFAULT 'llama',
                ok       INTEGER NOT NULL DEFAULT 1,
                summary  TEXT,
                ts       TEXT NOT NULL,
                run_id   TEXT,
                conditions TEXT,
                build_active INTEGER
            )
        """)
    tr_cols = [r[1] for r in conn.execute("PRAGMA table_info(tool_runs)").fetchall()]
    if "run_id" not in tr_cols:
        conn.execute("ALTER TABLE tool_runs ADD COLUMN run_id TEXT")
    if "conditions" not in tr_cols:
        conn.execute("ALTER TABLE tool_runs ADD COLUMN conditions TEXT")
    if "build_active" not in tr_cols:
        # NULL = no build pick; 0/1 = whether the run's build was the active one, copied once from the summary.
        conn.execute("ALTER TABLE tool_runs ADD COLUMN build_active INTEGER")
        conn.execute("UPDATE tool_runs SET build_active = json_extract(summary, '$.build_active')"
                     " WHERE json_valid(summary) AND json_type(summary, '$.build_active') IN ('true', 'false')")
    # Partial index: identified runs collapse across writers and replays,
    # rows with no run id keep appending as before (#772).
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_tool_runs_run "
                 "ON tool_runs(run_id, model_id) WHERE run_id IS NOT NULL")
    if not had_tool_runs:
        # One-time seed from the saved per-model benchmarks so the ledger
        # isn't empty on first upgrade.
        conn.execute("""
            INSERT INTO tool_runs (tool, model_id, agent_id, provider, ok, summary, ts)
                SELECT 'benchmark', model_id, agent_id, provider, 1,
                       json_object('gen_tps', avg_gen_tps, 'ppt_tps', avg_ppt_tps,
                                   'pg_tps', avg_pg_tps, 'bench_tool', bench_tool),
                       ts
                FROM model_benchmarks WHERE ts IS NOT NULL ORDER BY ts ASC
        """)
    # GPU report card runs (#468); backs the card view and local trending.
    report_card.init_table(conn)
    conn.commit()
    # Hourly per-agent energy/token accounting (#470) lives in energy.db.
    energy.init_table(_db_conn(ENERGY_DB_PATH))
    # Append-only admin action audit log (#217) lives in audit.db; bounded by _AUDIT_MAX_ROWS.
    conn = get_audit_db()
    conn.execute("""
            CREATE TABLE IF NOT EXISTS audit_log (
                id      INTEGER PRIMARY KEY,
                ts      TEXT NOT NULL,
                actor   TEXT,
                role    TEXT,
                ip      TEXT,
                method  TEXT,
                path    TEXT,
                action  TEXT,
                target  TEXT,
                status  INTEGER,
                outcome TEXT
            )
        """)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(audit_log)")}
    if "auth" not in cols:
        conn.execute("ALTER TABLE audit_log ADD COLUMN auth TEXT")
    if "detail" not in cols:
        conn.execute("ALTER TABLE audit_log ADD COLUMN detail TEXT")
    if "event" not in cols:
        conn.execute("ALTER TABLE audit_log ADD COLUMN event TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_log(action)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_actor ON audit_log(actor)")
    conn.commit()
    # One-time move of audit_log / energy_hourly out of manager.db (#1037).
    manager_db.split_write_heavy_tables(_DB_PATHS)
    # A metrics.db left behind by a skipped rename is merged in and moved aside (#1289).
    manager_db.merge_legacy_file(_DB_PATHS)

init_db()

# ---------------------------------------------------------------------------
# Shared state
# ---------------------------------------------------------------------------
# Heartbeat counters / last-emit timestamps. Each long-lived background loop
# emits one INFO line per 60s wall-clock so a tail -F shows continued liveness
# without flooding the file at the 2s collection cadence.
# Forward-success counters reset each heartbeat window
# Process startup epoch — exposed via /api/admin/system-health for the
# admin tab's "uptime" column.
_manager_startup_ts = time.time()

# 60 s sliding windows behind /api/admin/system-health's flow block: agent
# metric pushes received here, and AE reads the history refresher issued.
_AGENT_PUSH_RATE = rate_counter.RateCounter(60.0)
_HISTORY_REQ_RATE = rate_counter.RateCounter(60.0)

# Silence the cheroot/cpython 3.14 finalizer noise that appears as
# "Exception ignored while calling deallocator … OSError: [Errno 9]
# Bad file descriptor" in journalctl. It fires when a client (browser /
# agent / SSE consumer) disconnects mid-stream: the socket FD is closed,
# then the buffered IO wrapper's __del__ tries to flush stale bytes to
# the dead FD. The bytes were never going to be delivered — the client
# already left. Drop only this exact case; everything else still goes to
# the default unraisable hook so real bugs aren't hidden.
_default_unraisable_hook = sys.unraisablehook
def _filter_socket_cleanup_noise(args):
    exc = args.exc_value
    if (isinstance(exc, OSError) and exc.errno == 9
            and "_flush_unlocked" in (args.err_msg or "")):
        return
    obj = args.object
    if (isinstance(exc, OSError) and exc.errno == 9
            and obj is not None
            and type(obj).__module__.startswith(("_pyio", "io", "socket", "cheroot"))):
        return
    _default_unraisable_hook(args)
sys.unraisablehook = _filter_socket_cleanup_noise

# Anti-flap state for /api/admin/system-health's alarm-engine probe.
_ae_health_state: dict[str, Any] = {"consecutive_failures": 0, "last_ok_at": None,
                                    "restart_pending": None}

# WS relay (alarm ws proxy) startup state, surfaced as manager.ws_relay.
_ws_relay_state: dict[str, str] = {"status": "off"}

# Dynamic interval state — driven by primary-llama-agent's reported
# llama_state (awake/sleeping) AND LMS activity. Values come from the
# unified config:
#   [manager] poll_interval        — slow (idle) interval, default 30 s
#   [manager] fast_poll_interval   — fast (busy) interval,  default 2 s
_current_interval  = settings.manager.poll_interval   # seconds
_interval_reason = "idle"
_interval_lock     = threading.Lock()
_lms_active        = False   # True when LMS has a non-IDLE model in ps
_lms_active_lock   = threading.Lock()
_llama_awake       = False
_llama_awake_lock  = threading.Lock()

# Manual interval override — None = auto, positive int = forced seconds (persists until reset)
_interval_override      = None
_interval_override_lock = threading.Lock()

def get_interval() -> int:
    """Return current poll interval. Manual override takes precedence over auto."""
    # Read both variables under a single lock to prevent TOCTOU race where
    # _interval_override is None -> cleared by another thread -> _current_interval
    # is returned even though user set a manual override just microseconds later.
    with _interval_lock:
        with _interval_override_lock:
            override = _interval_override
        if override is not None:
            return override
        return _current_interval

def set_interval(perf_level: str, lms_active: bool | None = None,
                 llama_awake: bool | None = None):
    global _current_interval, _interval_reason
    gpu_wants_fast = (perf_level == "auto")
    if lms_active is None:
        with _lms_active_lock:
            lms_active = _lms_active
    if llama_awake is None:
        with _llama_awake_lock:
            llama_awake = _llama_awake
    # Cached _lms_active goes stale when no LMS agent has pushed in >15s.
    # Re-check against the per-agent store as the authoritative truth.
    if lms_active:
        lms_active = _any_lms_busy()
    new = (settings.manager.fast_poll_interval
           if (gpu_wants_fast or lms_active or llama_awake)
           else settings.manager.poll_interval)
    reason = []
    if gpu_wants_fast: reason.append(f"GPU perf={perf_level}")
    if lms_active:     reason.append("LMS active")
    if llama_awake:    reason.append("llama awake")
    with _interval_lock:
        if new != _current_interval:
            log.info(f"Poll interval: {_current_interval}s → {new}s"
                     + (f" ({', '.join(reason)})" if reason else " (idle)"))
        _current_interval = new
        _interval_reason = ", ".join(reason) if reason else "idle"

def set_lms_active(active: bool):
    """Called by receive_lmstudio_metrics when agent data arrives."""
    global _lms_active
    with _lms_active_lock:
        prev = _lms_active
        _lms_active = active
    if active != prev:
        log.info(f"LMS active state: {'idle' if prev else 'busy'} → {'busy' if active else 'idle'}")
    set_interval("", lms_active=active)


def set_llama_awake(awake: bool):
    global _llama_awake
    with _llama_awake_lock:
        prev = _llama_awake
        _llama_awake = awake
    if awake != prev:
        log.info(f"llama awake state: {'sleeping' if prev else 'awake'} → {'awake' if awake else 'sleeping'}")
    set_interval("", llama_awake=awake)


# ---------------------------------------------------------------------------
# Main metric collection
# ---------------------------------------------------------------------------
# Hostnames that are only meaningful on the local machine. Used wherever
# a URL has to be rewritten for a remote consumer (browser, agent) —
# sending a loopback host to a remote client would resolve to the
# client's own box. 0.0.0.0 (the "all interfaces" bind) and "" (empty
# host after parse failure) are bundled in because they're equally
# unhelpful as broadcast values.
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0", ""})


def _self_host_names() -> "frozenset[str]":
    """Loopback hosts plus this manager's own hostname/FQDN — every name that
    means 'this box'. A co-located AE configured with the manager's hostname
    (not just localhost) still resolves to here, so its advertised URL must be
    rewritten to an address the remote agent can actually reach."""
    names = set(_LOOPBACK_HOSTS)
    for _fn in (socket.gethostname, socket.getfqdn):
        try:
            h = (_fn() or "").lower()
        except Exception:
            continue
        if h:
            names.add(h)
            names.add(h.split(".", 1)[0])
    return frozenset(names)


_SELF_HOSTS = _self_host_names()


def _rewrite_loopback_host(url: str, fallback_host: str) -> str:
    """If url's host points at this manager box (loopback or our own
    hostname/FQDN), return url with the host swapped for fallback_host — the
    address the client used to reach the manager. Otherwise unchanged. Used by
    the heartbeat ack (rewrite for a remote agent) and the alarm-engine
    WebSocket URL builder (rewrite for the browser). Handles IPv6
    bracket syntax via urlsplit (e.g. `[::1]:5000`)."""
    if not url:
        return url
    from urllib.parse import urlsplit, urlunsplit
    try:
        parts = urlsplit(url)
    except ValueError as e:
        log.debug("rewrite_loopback_host: urlsplit failed for %r: %s", url, e)
        return url
    host = (parts.hostname or "").lower()
    if host not in _SELF_HOSTS or not fallback_host:
        return url
    netloc = f"{fallback_host}:{parts.port}" if parts.port else fallback_host
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _request_host_no_port() -> str:
    """flask_request.host without the port. IPv6 hosts come back from
    Flask in `[::1]:port` form — urlsplit handles the brackets so a
    naive split(":") doesn't shear off the leading `[`."""
    raw = (flask_request.host or "")
    if not raw:
        return ""
    from urllib.parse import urlsplit
    try:
        return (urlsplit(f"//{raw}").hostname or "")
    except ValueError:
        return raw.split(":", 1)[0]


def _request_is_https() -> bool:
    """True when the current request arrived on the TLS listener."""
    try:
        return bool(flask_request.is_secure)
    except Exception:
        return False


def _wss_bridge_port() -> int:
    """Port of the bridge's wss listener; 0 when it isn't running
    (no operator cert, or the bridge is disabled)."""
    if int(getattr(settings.manager, "ws_proxy_port", 0) or 0) <= 0:
        return 0
    if _custom_manager_tls_files(quiet=True) is None:
        return 0
    return int(getattr(settings.manager, "ws_proxy_tls_port", 0) or 0)


# Ports the tool-origin listeners actually bound at startup.
_TOOL_LISTENER_PORTS: set[int] = set()


def _tools_ports() -> "tuple[int, int]":
    """(plain, tls) tool-origin ports from config; 0 = disabled."""
    return (int(getattr(settings.manager, "tools_port", 0) or 0),
            int(getattr(settings.manager, "tools_tls_port", 0) or 0))


def _tools_origin_enabled() -> bool:
    return any(p > 0 for p in _tools_ports())


def _tools_port_for_request() -> int:
    """Tool port matching this request's scheme (tls on https); the other one when only it is set."""
    plain, tls = _tools_ports()
    return (tls or plain) if _request_is_https() else (plain or tls)


def _listener_kind() -> str:
    """"tools" when the request arrived on a started tool-origin port, else "dashboard"."""
    try:
        port = int(flask_request.environ.get("SERVER_PORT") or 0)
    except (TypeError, ValueError):
        return "dashboard"
    return "tools" if port in _TOOL_LISTENER_PORTS else "dashboard"


def _host_for_url(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def _tool_frame_ancestors() -> str:
    """frame-ancestors sources for tool pages: this request's host, any port, either scheme."""
    host = _host_for_url(_request_host_no_port())
    if not host:
        return "'self'"
    return f"http://{host} https://{host} http://{host}:* https://{host}:*"


# ---------------------------------------------------------------------------
# Alarm Engine — reachable for read-only queries from /api/admin/system-health,
# /api/history, and /api/alert.
# ---------------------------------------------------------------------------
_alarm_engine_url = os.environ.get("ALARM_ENGINE_URL", settings.manager.alarm_engine_url)
# When [alarm_engine].tls_enabled is on, the AE serves HTTPS only — flip our
# outbound URL from http:// to https:// so the proxy / probes / history fan-out
# all hit the right scheme, and route them through a Session whose `verify`
# points at the internal CA (the AE's cert is signed by it).
# IMPORTANT activation order: update the AE systemd unit FIRST (`update.sh`),
# then turn this flag on — otherwise the launcher that actually serves TLS
# never runs and these https calls hit a plain-HTTP socket → 502.
_AE_CA_PATH = str((DATA_DIR / "internal-ca.crt").resolve())
if (bool(settings.alarm_engine.tls_enabled)
        and _alarm_engine_url and _alarm_engine_url.startswith("http://")):
    _alarm_engine_url = "https://" + _alarm_engine_url[len("http://"):]
    log.info("AE TLS on — flipped outbound _alarm_engine_url to %s", _alarm_engine_url)
_ae_session = requests.Session()
# Connection pool sized to the HTTP worker fleet plus background-poller
# headroom; the urllib3 default (10) is exceeded routinely and discards.
_AE_POOL_MAXSIZE = int(getattr(settings.manager, "http_threads", 64) or 64) + 8
# Idempotent requests retry once on a fresh connection when a pooled
# keep-alive died server-side (#534); writes stay non-retried.
_AE_RETRY = requests.adapters.Retry(
    total=2, connect=2, read=2, status=0, backoff_factor=0.1,
    allowed_methods=frozenset({"GET", "HEAD", "OPTIONS"}),
    raise_on_status=False)
_ae_adapter = requests.adapters.HTTPAdapter(
    pool_connections=4, pool_maxsize=_AE_POOL_MAXSIZE, max_retries=_AE_RETRY)
_ae_session.mount("http://", _ae_adapter)
_ae_session.mount("https://", _ae_adapter)
if bool(settings.alarm_engine.tls_enabled):
    _ae_session.verify = _AE_CA_PATH
# Alarm-engine role lock (#1161): once its role certificate is seen, the role is required.
_TLS_ROLE_LOCKS = DATA_DIR / "tls-roles.json"
_AE_ROLES = ("alarm_engine",)
_AE_ROLE_NAME = "alarm-engine.role.llmsys.internal"
_ae_role_state = {"locked": False}


def _ae_role_locked() -> bool:
    return bool(_ae_role_state["locked"])


def _ae_require_role() -> None:
    """Mounts the role-requiring adapter on the alarm-engine session."""
    adapters = type(_ae_session.adapters)(_ae_session.adapters)
    adapters["https://"] = tls_roles.RoleAdapter(
        _AE_ROLE_NAME, pool_connections=4, pool_maxsize=_AE_POOL_MAXSIZE, max_retries=_AE_RETRY)
    _ae_session.adapters = adapters
    _ae_role_state["locked"] = True


def _ae_ws_tls_extra(up_ssl) -> dict:
    """websockets.connect arguments that make a TLS upstream prove the alarm-engine role once locked."""
    return {"server_hostname": _AE_ROLE_NAME} if (up_ssl is not None and _ae_role_locked()) else {}


def _ae_require_role_if_locked() -> None:
    if tls_roles.load_locks(_TLS_ROLE_LOCKS, _AE_ROLES).get("alarm_engine"):
        _ae_require_role()


def _ae_role_probe() -> bool:
    """Locks the alarm engine's role when its certificate carries it; True once locked."""
    if _ae_role_locked():
        return True
    base = (_alarm_engine_url or "").rstrip("/")
    if not base.startswith("https://"):
        return False
    try:
        ok = tls_roles.role_session(_AE_ROLE_NAME, quiet=True).get(f"{base}/health", timeout=3, verify=_AE_CA_PATH).ok
    except Exception as e:
        if tls_roles.is_name_mismatch(e) and not _ae_role_state.get("warned"):
            _ae_role_state["warned"] = True
            log.warning("alarm engine has no role yet in the certificate it serves — "
                        "restart it (split install: copy ae-tls.* across first)")
        return False
    if not ok:
        return False
    try:
        tls_roles.lock_role(_TLS_ROLE_LOCKS, "alarm_engine", _AE_ROLES)
    except OSError as e:
        log.warning("alarm engine: could not save the role lock (%s) — required until the next restart", e)
    _ae_require_role()
    log.info("alarm engine: certificate role checked — required from now on")
    return True


def _ae_role_watcher() -> None:
    """Probes once a minute until the alarm engine's role is locked."""
    while not _ae_role_probe():
        time.sleep(60)


_ae_require_role_if_locked()
# Session-level bearer for the AE's token-gated routes; "" when unset.
import ae_auth  # noqa: E402  # sibling
_AE_BEARER = ae_auth.effective_bearer(settings)
if _AE_BEARER:
    _ae_session.headers["Authorization"] = f"Bearer {_AE_BEARER}"


def _detect_containerized() -> bool:
    """True when running inside a Docker/Podman/k8s container. Honors an
    explicit LSM_CONTAINERIZED override, else mirrors the installer guard
    (tools/installer/lib-common.sh): container markers or a container cgroup
    in /proc/1/cgroup. Picks process-exit restart over systemctl (absent in
    containers) in admin_service_restart."""
    override = os.environ.get("LSM_CONTAINERIZED")
    if override is not None:
        return override.strip().lower() in ("1", "true", "yes")
    with best_effort("containerized probe: markers"):
        if os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv"):
            return True
    with best_effort("containerized probe: cgroup"):
        with open("/proc/1/cgroup", encoding="utf-8") as fh:
            cg = fh.read()
        if any(m in cg for m in ("docker", "containerd", "kubepods")):
            return True
    return False


_CONTAINERIZED = _detect_containerized()


def _detect_brew_keg() -> bool:
    """True when this file runs out of a Homebrew keg (…/Cellar/… path).
    Honors an explicit LSM_BREW override for tests/CI."""
    override = os.environ.get("LSM_BREW")
    if override is not None:
        return override.strip().lower() in ("1", "true", "yes")
    return "/Cellar/" in os.path.realpath(__file__)


_BREW_KEG = _detect_brew_keg()


def _brew_prefix() -> str:
    """Homebrew prefix derived from this file's realpath ($PREFIX/Cellar/…).
    LSM_BREW_PREFIX overrides for tests; empty when not a brew install."""
    override = os.environ.get("LSM_BREW_PREFIX")
    if override:
        return override
    real = os.path.realpath(__file__)
    return real.split("/Cellar/")[0] if "/Cellar/" in real else ""


def install_topology() -> dict:
    """One-stop snapshot of this host's deployment shape.

    Returns:
      {
        "ae_local_disk":  bool,   # llm-systems-alarm-engine/ deployed on disk
        "ae_local_unit":  bool,   # AE service unit installed (or brew AE keg)
        "ae_local_url":   bool,   # configured _alarm_engine_url points at localhost
        "split":          bool,   # any signal says the AE is somewhere else
      }

    "split" is the conservative OR: any one disagreement (config points
    remote, or local AE bits absent) flips it true. Used by the various
    proxy / frontend-injection sites so they stop ad-hoc-checking on
    their own. None of these helpers raise — they all degrade to False.
    """
    from urllib.parse import urlsplit
    ae_local_disk = False
    with best_effort("install topology: probe AE frontend dir"):
        ae_local_disk = (_REPO_ROOT_PATH / "llm-systems-alarm-engine"
                                         / "frontend").is_dir()
    # Script installs write /etc/systemd/system; deb/rpm packages ship the
    # unit in /usr/lib/systemd/system — both are local-AE signals.
    ae_local_unit = any(
        os.path.isfile(os.path.join(d, "llm-systems-alarm-engine.service"))
        for d in ("/etc/systemd/system", "/usr/lib/systemd/system",
                  "/lib/systemd/system")
    )
    # Brew installs have no system unit — an installed AE keg is the local signal.
    if not ae_local_unit and _BREW_KEG:
        pfx = _brew_prefix()
        ae_local_unit = bool(pfx) and os.path.isdir(
            os.path.join(pfx, "opt", "llm-systems-alarm-engine"))
    ae_local_url = False
    if _alarm_engine_url:
        with best_effort("install topology: classify AE url host"):
            host = (urlsplit(_alarm_engine_url).hostname or "").lower()
            ae_local_url = host in _LOOPBACK_HOSTS
    split = not (ae_local_disk and ae_local_unit and ae_local_url)
    return {
        "ae_local_disk": ae_local_disk,
        "ae_local_unit": ae_local_unit,
        "ae_local_url":  ae_local_url,
        "split":         split,
    }

# ---------------------------------------------------------------------------
# Background collector thread — dynamic sleep
# ---------------------------------------------------------------------------
# Flask app
# ---------------------------------------------------------------------------
app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")
# Cap request body size — agent payloads are ~30KB, layout.json ~5KB.
# Rejects runaway/malicious POSTs before they reach request handlers.
app.config["MAX_CONTENT_LENGTH"] = settings.manager.uploads.max_content_length

# ---------------------------------------------------------------------------
# Request-logging middleware
#   - Mutating methods (POST/PUT/DELETE/PATCH): always logged at INFO
#   - GETs: logged only if duration >500ms or status >=400 (keeps the 2s
#     /api/metrics poll out of the log)
#   - Status >=400: logged at WARNING with traceback if exception
#   - Unhandled exceptions: caught by errorhandler → ERROR with stack
# ---------------------------------------------------------------------------
from flask import request as _flask_request, g as _flask_g, session as _flask_session

@app.before_request
def _log_request_start():
    _flask_g._t0 = time.perf_counter()

@app.after_request
def _log_request_end(resp):
    try:
        t0 = getattr(_flask_g, "_t0", None)
        dur_ms = (time.perf_counter() - t0) * 1000 if t0 else 0.0
        method, path, status = _flask_request.method, _flask_request.path, resp.status_code
        is_mut  = method in ("POST", "PUT", "DELETE", "PATCH")
        is_slow = dur_ms > 500
        is_err  = status >= 400
        if is_err:
            # Carry the client identity on errors so "who's the 401 source?"
            # questions answer themselves without an ss correlation. UA is
            # truncated because some scrapers ship multi-kilobyte strings.
            remote = _flask_request.remote_addr or "?"
            ua = (_flask_request.headers.get("User-Agent") or "")[:80]
            log.warning("%s %s -> %s (%.0fms) from=%s ua=%r",
                        method, path, status, dur_ms, remote, ua)
        elif is_mut or is_slow:
            log.info("%s %s -> %s (%.0fms)", method, path, status, dur_ms)
    except Exception:
        # Never let logging break a response
        log.debug("request-log hook failed", exc_info=True)
    return resp

@app.after_request
def _hsts_header(resp):
    """Opt-in Strict-Transport-Security on TLS responses ([manager].hsts_max_age_s > 0)."""
    max_age = getattr(settings.manager, "hsts_max_age_s", 0)
    if max_age > 0 and _request_is_https():
        resp.headers["Strict-Transport-Security"] = f"max-age={max_age}"
    return resp


# Baseline hardening headers on every response; a header the route already set wins.
_BASELINE_SECURITY_HEADERS = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "SAMEORIGIN"),
    ("Referrer-Policy", "strict-origin-when-cross-origin"),
    ("Content-Security-Policy", "frame-ancestors 'self'"),
)


@app.after_request
def _baseline_security_headers(resp):
    """Adds the baseline security headers unless the response already carries one.
    Tool-listener HTML frames from the dashboard host and skips X-Frame-Options."""
    on_tools = has_request_context() and g.get("listener") == "tools"
    for name, value in _BASELINE_SECURITY_HEADERS:
        if on_tools and name == "X-Frame-Options":
            continue
        if on_tools and name == "Content-Security-Policy" and "text/html" in (resp.content_type or "").lower():
            value = f"frame-ancestors {_tool_frame_ancestors()}"
        resp.headers.setdefault(name, value)
    return resp


# Versioned /static URLs (?v=<content hash>) may be cached for a year; fonts
# and icons carry no stamp and get a day.
_STATIC_IMMUTABLE_CC = "private, max-age=31536000, immutable"
_STATIC_DAY_CC = "private, max-age=86400"
_STATIC_DAY_PREFIXES = ("/static/fonts/", "/static/icons/")


@app.after_request
def _static_cache_headers(resp):
    path = _flask_request.path
    if not path.startswith("/static/") or resp.status_code not in (200, 304):
        return resp
    if "v" in _flask_request.args:
        resp.headers["Cache-Control"] = _STATIC_IMMUTABLE_CC
    elif path.startswith(_STATIC_DAY_PREFIXES):
        resp.headers["Cache-Control"] = _STATIC_DAY_CC
    return resp


@app.after_request
def _track_open_response(resp):
    """Lists a signed-in user's streamed response so it ends with their access."""
    return open_connections.track_response(resp, _flask_request.path)


@app.errorhandler(Exception)
def _log_unhandled(e):
    # Werkzeug HTTPExceptions carry their own status code; let them through.
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e
    log.exception("unhandled exception in %s %s", _flask_request.method, _flask_request.path)
    telemetry.report_exception(e, e.__traceback__, component="manager")
    return jsonify({"ok": False, "error": "internal server error"}), 500

# ---------------------------------------------------------------------------
# PTY terminal sessions — every route + helper lives in the dedicated
# `terminal` module (Tier 3 / PR M3). Main no longer holds any terminal
# state. It's wired further down via `terminal.register_routes(app, ctx)`
# alongside auth + agent_registry, after the shared Context is built.
# ---------------------------------------------------------------------------

@app.teardown_request
def _close_db(exc):
    """Close the per-thread SQLite connection after every request.
    Flask creates a new thread per request in threaded mode; without this each
    thread's connection (and its 3 WAL FDs) would leak until GC runs."""
    conns = getattr(_db_tls, "conns", None)
    if conns:
        for conn in conns.values():
            with best_effort("teardown: close per-thread sqlite conn", log=log):
                conn.close()
        conns.clear()

_INITIAL_HIDE_IDS = (
    # (id, capability-key — element is hidden when the cap is missing)
    ("tabBtnOverall",         "either"),  # Overall — needs llama OR lms
    ("tabBtnLlmControl",      "either"),
    ("serverStateBanner",     "llama"),   # LLCPP pill
    ("lmsStateBanner",        "lms"),
    ("subTabBtnDashLlamacpp", "llama"),
    ("subTabBtnDashLmstudio", "lms"),
    ("subTabBtnLlmLlamacpp",  "llama"),
    ("subTabBtnLlmLmstudio",  "lms"),
)

# rel path -> ((mtime_ns, size), 10-hex sha256 prefix) for serve-time ?v= stamps.
_ASSET_HASH_CACHE: dict[str, tuple[tuple[int, int], str]] = {}
_STATIC_URL_RE = re.compile(r'((?:src|href)=")(/static/[^"?#]+)(?:\?[^"#]*)?(")')


def _asset_stamp(rel: str) -> str | None:
    """Short content hash of STATIC_DIR/<rel>, cached until the file's mtime or size changes."""
    path = STATIC_DIR / rel
    try:
        st = path.stat()
    except OSError:
        return None
    key = (st.st_mtime_ns, st.st_size)
    hit = _ASSET_HASH_CACHE.get(rel)
    if hit and hit[0] == key:
        return hit[1]
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:10]
    _ASSET_HASH_CACHE[rel] = (key, digest)
    return digest


def _stamp_static_urls(html: str) -> str:
    """Rewrites every src/href /static URL to ?v=<content hash>; unknown files are left as-is."""
    def _sub(m: re.Match) -> str:
        stamp = _asset_stamp(m.group(2)[len("/static/"):])
        if stamp is None:
            return m.group(0)
        return f"{m.group(1)}{m.group(2)}?v={stamp}{m.group(3)}"
    return _STATIC_URL_RE.sub(_sub, html)


# "page" -> stamped index.html plus the (tag, hidden tag) pair per hide id;
# rebuilt when index.html or any referenced /static asset changes.
_PAGE_CACHE: dict[str, dict] = {}
_STYLE_ATTR_RE = re.compile(r'(\bstyle=")([^"]*)(")')


def _file_key(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _hidden_tag(tag: str, el_id: str) -> str:
    """`tag` with display:none appended to its style attribute (or a new one after the id)."""
    if _STYLE_ATTR_RE.search(tag):
        return _STYLE_ATTR_RE.sub(r'\1\2;display:none\3', tag, count=1)
    return tag.replace(f'id="{el_id}"', f'id="{el_id}" style="display:none"', 1)


def _prepared_page() -> dict:
    """Cached {deps, html, hides} for index.html; validated by stat of every dependency."""
    cache = _PAGE_CACHE.get("page")
    if cache and all(_file_key(STATIC_DIR / rel) == key for rel, key in cache["deps"].items()):
        return cache
    deps = {"index.html": _file_key(STATIC_DIR / "index.html")}
    raw = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    for m in _STATIC_URL_RE.finditer(raw):
        rel = m.group(2)[len("/static/"):]
        deps.setdefault(rel, _file_key(STATIC_DIR / rel))
    html = _stamp_static_urls(raw)
    hides: dict[str, tuple[str, str]] = {}
    for el_id, _cap in _INITIAL_HIDE_IDS:
        m = re.search(rf'<[a-zA-Z][^<>]*\bid="{re.escape(el_id)}"[^<>]*>', html)
        if m:
            hides[el_id] = (m.group(0), _hidden_tag(m.group(0), el_id))
    cache = {"deps": deps, "html": html, "hides": hides}
    _PAGE_CACHE["page"] = cache
    return cache


@app.route("/")
def index():
    """Serves index.html with conditional tabs/pills pre-hidden inline so the
    browser paints the correct state immediately — checkConfig() polling
    continues to handle dynamic updates while the page is open. Avoids the
    visible-then-hidden flash on fresh installs with no approved agents."""
    page = _prepared_page()
    html = page["html"]
    with best_effort("index: session user"):
        tower.session_user(_flask_session)   # one id per bypass session before any parallel API call
    visible = agent_registry.approved_agent_caps()
    # Inject the manager's agent id so client code scopes alarm-engine catalog reads by agent,
    # never by a browser-held hostname; json.dumps + `</` → `<\/` keeps values inside the script.
    _safe_js = safe_js
    # Same alarm-engine WS URL the AE iframe gets via _inject_alarm_ws_url —
    # the manager frontend's toast bus needs it too, otherwise it falls back
    # to a hardcoded ws://<host>:8081/ws that breaks the moment AE TLS is on
    # (because the AE then only speaks wss with an internal-CA cert).
    globals_js = (
        f"window.__MGR_AGENT={_safe_js(agent_registry.self_agent_id())};"
        f"window.__AE_WS_URL__={_safe_js(proxies.ae_ws_url_for_browser())};"
    )
    html = html.replace("</head>", f"<script>{globals_js}</script>\n</head>", 1)
    # Brand palette → :root vars consumed by the header logo, so the logged-in
    # dashboard matches the login page's chosen palette ([manager.branding]).
    html = html.replace(
        "</head>", f"<style>{_brand_css_vars(_brand_palette())}</style>\n</head>", 1)
    for el_id, cap in _INITIAL_HIDE_IDS:
        pair = page["hides"].get(el_id)
        if visible[cap] or pair is None:
            continue
        html = html.replace(pair[0], pair[1], 1)
    resp = Response(html, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    return resp

@app.route("/api/metrics")
def get_latest():
    data = dict(_llama_sample_for_request())
    if data:
        win = _rate_window_for("llama", [_agent_hostname(_llama_agent_id_for_request())])
        if win:
            data["throughput_window"] = win
    return jsonify(data)

# Maps the legacy /api/history row-field name (what the frontend pushes into
# Chart.js datasets) to the (source, metric_name) pair the alarm engine
# actually stores. Everything now lives under source="system" except
# llama (own source) and the UPS (not currently reporting). Drift here
# silently empties the history ring — verify after agent renames by running
# tools/llm-systems-manager_smoke_test.sh (it checks the ring).
_HISTORY_LEGACY_FIELD_MAP = [
    # (alarm-engine source, alarm-engine metric_name,        legacy field name)
    # Core OS/hardware (all under source="system" after the agent rename)
    ("system",  "cpu_total",                                  "cpu_total"),
    ("system",  "ram_percent",                                "ram_percent"),
    ("system",  "gpu_gpu_util_percent",                       "gpu_util"),
    ("system",  "gpu_vram_usage_percent",                     "gpu_vram"),
    # Absolute VRAM, so a percent can be shown as GB on a host whose GPU
    # block never reaches the companion's live provider payloads.
    ("system",  "gpu_vram_used_bytes",                        "gpu_vram_used"),
    ("system",  "gpu_vram_total_bytes",                       "gpu_vram_total"),
    ("system",  "gpu_gtt_usage_percent",                      "gpu_gtt"),
    ("system",  "gpu_temperature_c",                          "gpu_temp"),
    ("system",  "gpu_power_watts",                            "gpu_power"),
    ("system",  "net_bytes_sent_per_s",                       "net_sent"),
    ("system",  "net_bytes_recv_per_s",                       "net_recv"),
    ("system",  "disk_io_read_bytes_per_sec",                 "io_read"),
    ("system",  "disk_io_write_bytes_per_sec",                "io_write"),
    ("system",  "ups_percent",                                "ups_percent"),
    # Disk usage % for the two mounts plotted on the disk-usage chart.
    # The third tracked mount (/media/USB) was retired — the per-mount
    # bar list still iterates m.disk so any mount continues to show as
    # a bar in the current snapshot.
    ("system",  "disk_root_percent",                          "disk_root_pct"),
    ("system",  "disk_mnt_iscsi_percent",                     "disk_iscsi_pct"),
    # liquidctl AIO + Corsair PSU — names contain spaces because the
    # agent flattens liquidctl's nested dict keys verbatim; the REST
    # validator on the alarm engine was updated to allow spaces so these
    # round-trip cleanly. urlencoded by _fetch_history_series.
    ("system",  "liquidctl_aio_Liquid temperature_value",  "aio_temp"),
    ("system",  "liquidctl_psu_Total power output_value",     "psu_out"),
    ("system",  "liquidctl_psu_Estimated input power_value",  "psu_in"),
    # Apple-silicon GPU residency for the powermetrics card's chart (#502).
    ("mac_power", "gpu_busy_pct",                              "mac_gpu_busy"),
    # Gateway-counted LMS token rates, pushed per LMS host by the
    # gateway_usage pusher (#502) — history + alarm rules live in the AE.
    ("gateway", "lms_tokens_per_second",                       "lms_tps"),
    ("gateway", "lms_prompt_tokens_per_second",                "lms_pps"),
    # Llama-server stats, ingested under source="llama".
    ("llama",   "tokens_per_second",                          "llama_tps"),
    ("llama",   "prompt_tokens_per_second",                   "llama_pps"),
    ("llama",   "n_tokens_max",                               "llama_ctx"),
    ("llama",   "total_tokens_generated",                     "llama_gen_tokens"),
    # Windowed prompt-cache reuse + speculative acceptance ratios (#1303).
    ("llama",   "cache_reuse_ratio",                          "llama_cache_reuse"),
    ("llama",   "spec_accept_ratio",                          "llama_spec_accept"),
    # vLLM stats (#358) — flattened by the AE ingest under source="vllm".
    ("vllm",    "kv_cache_usage_pct",                         "vllm_kv"),
    ("vllm",    "tokens_per_second",                          "vllm_tps"),
    ("vllm",    "prompt_tokens_per_second",                   "vllm_pps"),
    ("vllm",    "requests_running",                           "vllm_req_running"),
    ("vllm",    "requests_waiting",                           "vllm_req_waiting"),
]

# /api/alert's sustained-CPU probe reads the same series the history ring
# maps to the legacy "cpu_total" field.
_CPU_ALERT_SOURCE, _CPU_ALERT_METRIC = next(
    (s, n) for s, n, f in _HISTORY_LEGACY_FIELD_MAP if f == "cpu_total")

# Throughput fields fetched with agg=max (#596): long-window AE reads then
# hit the max rollup so burst peaks survive downsampling.
_HISTORY_PEAK_FIELDS = frozenset({
    "llama_tps", "llama_pps", "vllm_tps", "vllm_pps", "lms_tps", "lms_pps",
})


# ---------------------------------------------------------------------------
# /api/history — 60-minute in-memory ring buffer.
#
# A background thread queries the alarm engine for the last 60 min of every
# legacy field every HISTORY_REFRESH_INTERVAL_S seconds, merges the points
# into a single sorted row list, and caches it. /api/history reads the cached
# list with zero outbound I/O on the hot path.
#
# Memory cost: ~12 fields × 720 rows × ~80 bytes ≈ <1 MB.
# Staleness ceiling: HISTORY_REFRESH_INTERVAL_S (default 5 s) — invisible at
# the dashboard's 2 s redraw cadence.
# ---------------------------------------------------------------------------
from concurrent.futures import ThreadPoolExecutor as _HistoryExecutor

HISTORY_WINDOW_MINUTES = settings.manager.history.window_minutes
HISTORY_REFRESH_INTERVAL_S = settings.manager.history.refresh_interval_s
HISTORY_FETCH_LIMIT = settings.manager.history.fetch_limit

_history_rows: list[dict] = []
_history_lock = _threading.Lock()
_history_pool = _HistoryExecutor(max_workers=min(12, len(_HISTORY_LEGACY_FIELD_MAP)))

# Long-window response cache: keyed by (since_minutes, limit). The default
# /api/history hot path (<= window_minutes) is served from the in-memory
# ring above; longer windows (4 h, 24 h, 7 d…) fan out to the alarm engine
# and then to InfluxDB, which is expensive enough that bench mode at 16-
# way concurrency could saturate Influx with 12 parallel queries × N
# concurrent UI clients. A short TTL on the merged response collapses
# repeat clients onto one upstream call.
_HISTORY_LONG_TTL_S: float = 30.0
_HISTORY_LONG_MAX_ENTRIES = 16
_history_long_cache: dict[tuple[int, int], tuple[float, list[dict]]] = {}
_history_long_lock = _threading.Lock()


def _history_long_put(key: tuple[int, int], rows: list[dict], now_ts: float) -> None:
    """Store one long-history page; evicts the oldest entries past the cap."""
    with _history_long_lock:
        _history_long_cache[key] = (now_ts, rows)
        while len(_history_long_cache) > _HISTORY_LONG_MAX_ENTRIES:
            oldest = min(_history_long_cache.items(), key=lambda kv: kv[1][0])[0]
            _history_long_cache.pop(oldest, None)

# Scoped history cache for ?agent= / ?fleet= requests. Keyed by
# (scope, since, limit) so concurrent pickers of the same agent/fleet collapse
# onto one upstream fan-out. Short TTL — same rationale as the long cache.
_HISTORY_SCOPED_TTL_S: float = 5.0
_history_scoped_cache: dict[tuple, tuple[float, list[dict]]] = {}
_history_scoped_lock = _threading.Lock()


def _history_scoped(scope: tuple, since_minutes: int, limit: int,
                    builder, ttl: float = _HISTORY_SCOPED_TTL_S, keep=None):
    """TTL-cached wrapper for a scoped (agent/fleet) history build; a result keep() rejects is not cached."""
    key = (scope, since_minutes, limit)
    now_ts = time.time()
    with _history_scoped_lock:
        cached = _history_scoped_cache.get(key)
        if cached and (now_ts - cached[0]) < ttl:
            return cached[1]
    rows = builder()
    if keep is not None and not keep(rows):
        return rows
    with _history_scoped_lock:
        _history_scoped_cache[key] = (now_ts, rows)
        # Bound the cache — at most ~16 distinct scope/window combos.
        if len(_history_scoped_cache) > 16:
            oldest = min(_history_scoped_cache.items(), key=lambda kv: kv[1][0])[0]
            _history_scoped_cache.pop(oldest, None)
    return rows

def _fetch_history_series(base: str, source: str, metric_name: str, field: str,
                          since_minutes: int, limit: int,
                          hostname: "str | None" = None):
    # URL-encode the path components — some agent-emitted metric names
    # contain spaces (e.g. liquidctl_aio_Liquid temperature_value), and
    # `requests` doesn't auto-quote path parts.
    src_enc = urllib.parse.quote(source, safe="")
    name_enc = urllib.parse.quote(metric_name, safe="")
    params = {"since_minutes": since_minutes, "limit": limit}
    # Older AEs without the agg param ignore it (FastAPI drops unknown
    # query params) and keep serving mean — safe on mixed versions.
    if field in _HISTORY_PEAK_FIELDS:
        params["agg"] = "max"
    if hostname:
        params["hostname"] = hostname
    try:
        r = _ae_session.get(
            f"{base}/api/alarm/metrics/{src_enc}/{name_enc}",
            params=params,
            timeout=5,
        )
        if r.status_code >= 500:
            return field, None
        if r.status_code != 200:
            return field, []
        return field, r.json()
    except Exception as e:
        log.debug(f"history fetch failed for {source}/{metric_name}: {e}")
        return field, None

def _build_history_rows(since_minutes: int, limit: int,
                        hostname: "str | None" = None,
                        aggregate: bool = False,
                        failed: "set[str] | None" = None) -> list[dict]:
    """Fan out parallel reads against the alarm engine and merge into rows.
    When hostname is set, every series is filtered to that one host (the AE's
    /api/alarm/metrics/<source>/<name> endpoint takes a hostname query param).

    aggregate=True combines every host reporting a field at the same timestamp
    via _FLEET_FIELD_AGG instead of letting the last one written win. The AE
    downsamples onto wall-clock boundaries, so all hosts share timestamps.

    failed, when given, collects the fields whose fetch did not reach the AE."""
    if not _alarm_engine_url:
        return []
    base = _alarm_engine_url.rstrip("/")
    # Skip provider-sourced series with no approved capable agent — they
    # can only come back empty.
    try:
        caps = agent_registry.approved_agent_caps()
        fields = [(s, n, f) for s, n, f in _HISTORY_LEGACY_FIELD_MAP
                  if s not in providers.PROVIDERS or caps.get(s)]
    except Exception:
        fields = _HISTORY_LEGACY_FIELD_MAP
    rows_by_ts: dict[str, dict] = {}
    futures = [
        _history_pool.submit(_fetch_history_series, base, src, name, field,
                             since_minutes, limit, hostname)
        for src, name, field in fields
    ]
    _HISTORY_REQ_RATE.add(len(futures))
    # accum[field][ts] = one value per reporting host, for the aggregate path.
    accum: dict[str, dict[str, dict]] = {}
    for fut in futures:
        field, points = fut.result()
        if points is None:
            if failed is not None:
                failed.add(field)
            continue
        for p in points:
            ts = p.get("timestamp")
            if not ts:
                continue
            if aggregate:
                host = p.get("hostname") or ""
                accum.setdefault(field, {}).setdefault(ts, {})[host] = p.get("value")
            else:
                rows_by_ts.setdefault(ts, {"ts": ts})[field] = p.get("value")
    for field, by_ts in accum.items():
        agg = _FLEET_ALL_AGG.get(field) or _FLEET_FIELD_AGG.get(field, "mean")
        for ts, per_host in by_ts.items():
            v = _agg_values(agg, list(per_host.values()))
            if v is not None:
                rows_by_ts.setdefault(ts, {"ts": ts})[field] = v
    return sorted(rows_by_ts.values(), key=lambda r: r["ts"])


# Per-field aggregation for fleet history: how to combine the same field
# across hosts at one time bucket. Defaults to "mean" for anything unlisted.
_FLEET_FIELD_AGG: dict[str, str] = {
    "cpu_total": "mean", "ram_percent": "mean", "ups_percent": "mean",
    "gpu_util": "mean",
    "gpu_temp": "max", "gpu_vram": "max", "aio_temp": "max",
    "gpu_vram_used": "max", "gpu_vram_total": "max", "gpu_gtt": "max",
    "disk_root_pct": "max", "disk_iscsi_pct": "max",
    "gpu_power": "sum", "psu_out": "sum", "psu_in": "sum",
    "net_sent": "sum", "net_recv": "sum", "io_read": "sum", "io_write": "sum",
    "llama_tps": "sum", "llama_pps": "sum", "llama_ctx": "sum",
    "llama_gen_tokens": "sum",
    "llama_cache_reuse": "mean", "llama_spec_accept": "mean",
    "lms_tps": "sum", "lms_pps": "sum",
    "vllm_tps": "sum", "vllm_pps": "sum", "vllm_kv": "max",
    "vllm_req_running": "sum", "vllm_req_waiting": "sum",
}
_FLEET_BUCKET_S = 5.0

# Overrides applied ONLY to the every-host (?fleet=all) view. A mean over a
# fleet of mostly-idle hosts hides the one that is working: 8 hosts averaged
# 2.4% CPU while the two doing inference sat at 6-7%. For utilization the
# useful question is "how loaded is the busiest host", so these take the max.
_FLEET_ALL_AGG: dict[str, str] = {
    "cpu_total": "max", "ram_percent": "max",
    "gpu_util": "max", "mac_gpu_busy": "max",
}


def _bucket_iso(iso_ts: str, bucket_s: float) -> str:
    """Round an ISO timestamp to the nearest bucket_s seconds so points from
    different hosts (which tick independently) line up for aggregation."""
    try:
        t = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
    except Exception:
        return iso_ts
    bucketed = round(t.timestamp() / bucket_s) * bucket_s
    return datetime.fromtimestamp(bucketed, tz=timezone.utc).isoformat()


def _agg_values(kind: str, vals: list) -> "float | None":
    nums = [v for v in vals if isinstance(v, (int, float))]
    if not nums:
        return None
    if kind == "sum":
        return sum(nums)
    if kind == "max":
        return max(nums)
    return sum(nums) / len(nums)  # mean


def _provider_hosts(provider: str) -> list[str]:
    """Sorted hostnames of approved agents carrying the provider's capability."""
    spec = providers.get(provider)
    cap_key = spec.capability_key if spec else provider
    data = agent_registry.load_agents()
    return sorted({
        (a.get("hostname") or "").strip()
        for a in (data.get("agents") or {}).values()
        if a.get("status") == "approved"
        and (a.get("capabilities") or {}).get(cap_key)
        and (a.get("hostname") or "").strip()
    })


def _agent_hostname(agent_id: "str | None") -> "str | None":
    agent = agent_registry.resolve_agent_by_id(agent_id) if agent_id else None
    return ((agent or {}).get("hostname") or "").strip() or None


def _build_fleet_history_rows(provider: str, since_minutes: int,
                              limit: int) -> list[dict]:
    """Aggregate per-host history across every approved+capable agent of a
    provider. Per host+bucket we keep the last value, then combine across
    hosts with each field's _FLEET_FIELD_AGG function."""
    if not _alarm_engine_url:
        return []
    hosts = _provider_hosts(provider)
    if not hosts:
        return []
    base = _alarm_engine_url.rstrip("/")
    # accum[field][bucket_ts] = list of one value per host (host-deduped).
    accum: dict[str, dict[str, list]] = {}
    futures = [
        _history_pool.submit(_fetch_history_series, base, src, name, field,
                             since_minutes, limit, host)
        for host in hosts
        for src, name, field in _HISTORY_LEGACY_FIELD_MAP
    ]
    # Each future returns its own field, so one value per host lands in
    # accum[field][bucket] regardless of iteration order.
    for fut in futures:
        f, points = fut.result()
        hb: dict[str, object] = {}
        for p in points or []:
            ts = p.get("timestamp")
            if not ts:
                continue
            hb[_bucket_iso(ts, _FLEET_BUCKET_S)] = p.get("value")
        for bts, val in hb.items():
            accum.setdefault(f, {}).setdefault(bts, []).append(val)
    rows_by_ts: dict[str, dict] = {}
    for field, buckets in accum.items():
        agg = _FLEET_FIELD_AGG.get(field, "mean")
        for bts, vals in buckets.items():
            v = _agg_values(agg, vals)
            if v is not None:
                rows_by_ts.setdefault(bts, {"ts": bts})[field] = v
    return sorted(rows_by_ts.values(), key=lambda r: r["ts"])


# ── 60-min rate window stats (#745) ─────────────────────────────────────────
# Served with the fleet aggregate and the per-agent metrics payloads so every
# rate tile reads the same avg/peak instead of computing its own in-browser.
_RATE_WINDOW_MIN = 60
_RATE_WINDOW_GRAIN_S = 15.0
_RATE_WINDOW_TTL_S = 15.0
_RATE_WINDOW_LIMIT = 10000
_RATE_WINDOW_KEYS = (("gen", "tps"), ("prompt", "pps"))


def _rate_window_metrics(provider: str) -> "dict[str, tuple[str, str, str]] | None":
    """{gen|prompt: (ae_source, ae_metric, legacy_field)} via the legacy field map."""
    out = {}
    for key, suffix in _RATE_WINDOW_KEYS:
        legacy = f"{provider}_{suffix}"
        hit = next(((s, n) for s, n, f in _HISTORY_LEGACY_FIELD_MAP if f == legacy), None)
        if hit is None:
            return None
        out[key] = (hit[0], hit[1], legacy)
    return out


def _rate_window_buckets(points: list) -> dict[str, float]:
    """One host's series → {bucketed ISO ts: max value in that bucket}."""
    hb: dict[str, float] = {}
    for p in points or []:
        ts = p.get("timestamp")
        v = p.get("value")
        if not ts or not isinstance(v, (int, float)):
            continue
        b = _bucket_iso(ts, _RATE_WINDOW_GRAIN_S)
        if b not in hb or v > hb[b]:
            hb[b] = float(v)
    return hb


def _rate_window_stats(buckets_by_host: dict[str, dict[str, float]]) -> dict:
    """Fleet sum per bucket → {avg: mean of active buckets, peak: {v, ts}}."""
    totals: dict[str, float] = {}
    for hb in buckets_by_host.values():
        for bts, v in hb.items():
            totals[bts] = totals.get(bts, 0.0) + v
    active = [(bts, v) for bts, v in totals.items() if v > 0]
    if not active:
        return {"avg": None, "peak": None}
    peak_ts, peak_v = max(active, key=lambda kv: (kv[1], kv[0]))
    return {"avg": round(sum(v for _, v in active) / len(active), 3),
            "peak": {"v": round(peak_v, 3), "ts": peak_ts}}


def _build_rate_window(provider: str, hosts: list[str]) -> "dict | None":
    metrics = _rate_window_metrics(provider)
    if not metrics or not hosts or not _alarm_engine_url:
        return None
    base = _alarm_engine_url.rstrip("/")
    futures = {
        (key, host): _history_pool.submit(
            _fetch_history_series, base, src, name, legacy,
            _RATE_WINDOW_MIN, _RATE_WINDOW_LIMIT, host)
        for key, (src, name, legacy) in metrics.items()
        for host in hosts
    }
    out: dict = {"window_s": _RATE_WINDOW_MIN * 60,
                 "grain_s": int(_RATE_WINDOW_GRAIN_S), "hosts": len(hosts)}
    for key in metrics:
        per_host = {h: _rate_window_buckets(futures[(key, h)].result()[1]) for h in hosts}
        out[key] = _rate_window_stats(per_host)
    return out


def _rate_window_for(provider: str, hosts) -> "dict | None":
    """TTL-cached 60-min window stats for a provider over the given hostnames."""
    hosts = sorted({(h or "").strip() for h in (hosts or []) if (h or "").strip()})
    if not hosts or not _alarm_engine_url:
        return None
    try:
        return _history_scoped(("ratewin", provider, tuple(hosts)), _RATE_WINDOW_MIN, 0,
                               lambda: _build_rate_window(provider, hosts),
                               ttl=_RATE_WINDOW_TTL_S)
    except Exception as e:
        log.debug(f"rate window {provider} failed: {e}")
        return None

_OFFLINE_SWEEP_INTERVAL_S = 5.0


_PULL_MIN_INTERVAL_S = 30.0
_PULLS_PER_SWEEP = 2
_pull_last: dict[str, float] = {}


def _pull_gate_open(agent_id: str) -> bool:
    """True when the agent is past its per-agent pull interval."""
    return time.monotonic() - _pull_last.get(agent_id, 0.0) >= _PULL_MIN_INTERVAL_S


def _pull_llama_state_if_stale(agent_id: str) -> None:
    """Refresh a stale sample from GET /llama/state when the agent is still reachable."""
    if not _pull_gate_open(agent_id):
        return
    _pull_last[agent_id] = time.monotonic()
    agent = agent_registry.resolve_agent_by_id(agent_id)
    if not agent:
        return
    for url in agent_registry.agent_callback_urls(agent):
        try:
            r = agent_registry.agent_http(agent).get(f"{url.rstrip('/')}/llama/state", timeout=4,
                             headers={"Authorization": f"Bearer {agent.get('token', '')}"},
                             **agent_registry.agent_tls_kwargs(url))
            if not r.ok:
                continue
            body = r.json() or {}
            wrap = provider_state.STORE.get("llama", agent_id) or {}
            sample = dict(wrap.get("sample") or {})
            llama = dict(sample.get("llama") or {})
            llama.update({"state": body.get("state") or llama.get("state"),
                          "residency": body.get("residency") or llama.get("residency"),
                          "power": body.get("power") or llama.get("power"), "pulled_at": time.time()})
            sample["llama"] = llama
            provider_state.STORE.put("llama", agent_id, sample, touch=False)
            _broadcast_llama_state_if_changed(agent_id)
            log.info("llama-state pulled from stale agent %s (aggregate=%s)", agent_id[:8],
                     (body.get("residency") or {}).get("aggregate"))
            return
        except Exception as e:
            log.debug("llama-state pull %s failed: %s", url, e)


def _offline_sweep_once(now: float) -> None:
    """One sweep pass: fires the True→False latch transition for any agent
    whose last_seen exceeds the provider's online_threshold_s, and — for
    llama — broadcasts + pulls a fresh sample once a sample goes stale, up to
    _PULLS_PER_SWEEP pulls per pass so a flood of stale agents can't stack up
    blocking HTTP calls on the sweep thread."""
    pulls_this_sweep = 0
    for prov in providers.names():
        spec = providers.get(prov)
        threshold = spec.online_threshold_s if spec else 30.0
        for aid, wrap in provider_state.STORE.all_for(prov).items():
            last_seen = float(wrap.get("last_seen") or 0)
            if not last_seen:
                continue
            age = now - last_seen
            if prov == "llama" and age > provider_state.STALE_AFTER_S:
                _broadcast_llama_state_if_changed(aid)
                if pulls_this_sweep < _PULLS_PER_SWEEP and _pull_gate_open(aid):
                    pulls_this_sweep += 1
                    _pull_llama_state_if_stale(aid)
            if age <= threshold:
                continue
            if provider_state.STORE.mark_offline(prov, aid):
                log.warning("%s agent offline — last seen %.0fs ago [agent %s]",
                            prov, age, aid[:8])
    # Fleet-aware lms_active demotion: if no LMS agent is fresh+busy,
    # flip the dynamic poll interval back to slow.
    if not _any_lms_busy():
        set_lms_active(False)


def _offline_sweep_loop():
    """Background sweep that fires the True→False latch transition for any
    agent whose last_seen exceeds the provider's online_threshold_s. Closes
    the pre-PR1 gap where LMS offline logs only fired when /api/lmstudio/metrics
    was polled. Also de-activates set_lms_active when the fleet goes idle."""
    while not _shutting_down:
        try:
            _offline_sweep_once(time.time())
        except Exception as e:
            log.warning("offline sweep iteration failed: %s", e)
        # Sleep in short slices so shutdown wakes within ~0.5s.
        slept = 0.0
        while slept < _OFFLINE_SWEEP_INTERVAL_S and not _shutting_down:
            time.sleep(0.5)
            slept += 0.5


def _carry_forward_fields(rows: list[dict], prior: list[dict],
                          fields: "set[str]", cutoff: float) -> list[dict]:
    """Copy prior-ring values for the given fields onto rows, by timestamp,
    skipping prior rows older than cutoff (epoch seconds)."""
    by_ts: dict[str, dict] = {r["ts"]: r for r in rows}
    for p in prior:
        ts = p.get("ts")
        if not ts:
            continue
        try:
            if datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() < cutoff:
                continue
        except Exception:
            continue
        for f in fields:
            if f in p and f not in by_ts.get(ts, {}):
                by_ts.setdefault(ts, {"ts": ts})[f] = p[f]
    return sorted(by_ts.values(), key=lambda r: r["ts"])


def _history_refresh_tick() -> "tuple[list[dict], set[str]]":
    """One ring refill: fetch every field, carry the prior ring's rows forward
    for fields whose fetch failed, then store. Returns (rows, failed_fields)."""
    global _history_rows
    failed: set[str] = set()
    rows = _build_history_rows(HISTORY_WINDOW_MINUTES, HISTORY_FETCH_LIMIT,
                               failed=failed)
    with _history_lock:
        prior = _history_rows
    if rows and failed and prior:
        rows = _carry_forward_fields(
            rows, prior, failed, time.time() - HISTORY_WINDOW_MINUTES * 60)
    with _history_lock:
        if rows or not _history_rows:
            _history_rows = rows
    return rows, failed


def _history_refresher_loop():
    """Refill the in-memory 60-min ring every HISTORY_REFRESH_INTERVAL_S.

    A transient alarm-engine hiccup (e.g. a long Flux query holding the
    event loop, or a cache sweep in progress) can make the 12-parallel
    fan-out come back with zero rows. The previous version overwrote the
    ring with that empty result, blanking the dashboard for one full
    refresh cycle. We now keep the prior ring on empty fetches so a
    transient failure can't blank good data.
    """
    consecutive_empties = 0
    while True:
        try:
            rows, failed = _history_refresh_tick()
            if rows:
                consecutive_empties = 0
            if rows and failed:
                log.info("history refresher: %d field(s) unreachable this tick; "
                         "carried prior rows forward: %s",
                         len(failed), ", ".join(sorted(failed)))
            if not rows:
                consecutive_empties += 1
                if consecutive_empties == 1:
                    log.info("history refresher: 0 rows this tick; keeping prior ring")
                elif consecutive_empties % 20 == 0:
                    log.warning(
                        "history refresher: still 0 rows after %d ticks "
                        "(~%ds); alarm engine may be misbehaving",
                        consecutive_empties,
                        consecutive_empties * int(HISTORY_REFRESH_INTERVAL_S),
                    )
        except Exception as e:
            log.debug("history refresher: %s", e)
        time.sleep(HISTORY_REFRESH_INTERVAL_S)

# Started below in __main__ — see the startup block at the bottom of the file.

# getattr guard: field may be absent from an older unified_config.py.
_HISTORY_MAX_ROWS = int(getattr(settings.manager.history, "max_response_rows", 1200) or 0)


def _thin_history_rows(rows: "list[dict]", max_rows: int) -> "list[dict]":
    """Uniform-stride thin a time-ordered row list down to max_rows, keeping
    the first and last rows; max_rows<=0 or under-cap returns rows as-is."""
    n = len(rows)
    if max_rows <= 0 or n <= max_rows:
        return rows
    if max_rows == 1:
        return [rows[-1]]
    idx = sorted({round(i * (n - 1) / (max_rows - 1)) for i in range(max_rows)})
    return [rows[i] for i in idx]


@app.route("/api/history")
def get_history():
    """Serve metric history with a split data path:

      - since_minutes <= 60  →  in-memory ring (built by _history_refresher_loop).
        Hot path; no outbound I/O.
      - since_minutes  > 60  →  passthrough to the alarm engine, which queries
        InfluxDB live. Slower (1 round-trip × 12 parallel field-fetches) but
        unbounded by retention. Not cached because the use case is one-off
        (ad-hoc deep dives), and caching long windows would dwarf the ring.

    On cold start, if the ring is empty for an in-window request, fall back to
    a synchronous fetch so first paint doesn't see blank charts.
    """
    # The cold-start fallback below assigns to these module-level names,
    # which would otherwise make Python treat them as locals for the whole
    # function and raise UnboundLocalError on the read at line ~782.
    global _history_rows

    # Parse query params first — they determine which path we take.
    try:
        since_minutes = int(flask_request.args.get("since_minutes", HISTORY_WINDOW_MINUTES))
    except (TypeError, ValueError):
        since_minutes = HISTORY_WINDOW_MINUTES
    try:
        limit = int(flask_request.args.get("limit", 0))
    except (TypeError, ValueError):
        limit = 0
    try:
        max_rows = int(flask_request.args.get("max_rows", _HISTORY_MAX_ROWS))
    except (TypeError, ValueError):
        max_rows = _HISTORY_MAX_ROWS
    # Guard against pathological inputs.
    if since_minutes < 1:
        since_minutes = HISTORY_WINDOW_MINUTES
    if limit < 0:
        limit = 0
    if max_rows < 0:
        max_rows = _HISTORY_MAX_ROWS

    # ── Scoped: per-agent (?agent=) or fleet (?fleet=) history ──
    # These bypass the shared ring (which is default-agent-only) and fan out
    # host-filtered reads on demand, collapsed by a short TTL cache.
    agent_id = flask_request.args.get("agent")
    fleet = flask_request.args.get("fleet")
    if agent_id or fleet:
        if not _alarm_engine_url:
            return jsonify([])
        fetch_since = min(since_minutes, 43200)
        fetch_limit = min(limit, 10000) if limit > 0 else HISTORY_FETCH_LIMIT
        # fleet wins if both params are sent (the frontend never sends both).
        if fleet == "all":
            # Every reporting host, provider-agnostic: one fetch per field
            # (each response already carries every host) aggregated per
            # _FLEET_FIELD_AGG. Costs the same as the unscoped path.
            rows = _history_scoped(
                ("fleet", "all"), fetch_since, fetch_limit,
                lambda: _build_history_rows(fetch_since, fetch_limit,
                                            aggregate=True))
        elif fleet:
            if fleet not in providers.names():
                return jsonify({"ok": False, "error": f"unknown provider: {fleet}"}), 400
            rows = _history_scoped(
                ("fleet", fleet), fetch_since, fetch_limit,
                lambda: _build_fleet_history_rows(fleet, fetch_since, fetch_limit))
        else:
            # Host-wide, provider-agnostic: no capability filter (a host's full
            # metric set is valid history) and scoped by hostname, so distinct
            # agent_ids on one host share the series.
            agent = agent_registry.resolve_agent_by_id(agent_id)
            hostname = (agent or {}).get("hostname")
            if not hostname:
                return jsonify([])
            rows = _history_scoped(
                ("agent", hostname), fetch_since, fetch_limit,
                lambda: _build_history_rows(fetch_since, fetch_limit, hostname))
        if limit and len(rows) > limit:
            rows = rows[-limit:]
        return jsonify(_thin_history_rows(rows, max_rows))

    # ── Beyond-window: passthrough to alarm engine / InfluxDB ──
    if since_minutes > HISTORY_WINDOW_MINUTES:
        if not _alarm_engine_url:
            return jsonify([])
        # The alarm engine caps since_minutes at 43200 (30d) and limit at 10000;
        # clamp before delegating so requests outside that range don't 422.
        alarm_since = min(since_minutes, 43200)
        # Default to the per-series cap; user-supplied limit is honored when
        # it fits. The alarm engine returns rows per series and the manager
        # merges them by timestamp, so this cap is per-field, not total.
        alarm_limit = min(limit, 10000) if limit > 0 else 10000

        # Per-(since, limit) TTL cache. A 30-s collapse keeps concurrent
        # clients from each firing the full 12-fanout against AE+Influx —
        # the bench saw 95/109 errors on this path because every parallel
        # caller was its own InfluxDB query.
        cache_key = (alarm_since, alarm_limit)
        now_ts = time.time()
        with _history_long_lock:
            cached = _history_long_cache.get(cache_key)
            if cached and (now_ts - cached[0]) < _HISTORY_LONG_TTL_S:
                rows = cached[1]
            else:
                cached = None

        if cached is None:
            rows = _build_history_rows(alarm_since, alarm_limit)
            _history_long_put(cache_key, rows, now_ts)

        if limit and len(rows) > limit:
            rows = rows[-limit:]
        return jsonify(_thin_history_rows(rows, max_rows))

    # ── In-window: serve from the ring ──
    with _history_lock:
        rows = _history_rows
    if not rows and _alarm_engine_url:
        rows = _build_history_rows(HISTORY_WINDOW_MINUTES, HISTORY_FETCH_LIMIT)
        # Only adopt the fetched rows if (a) the ring is still empty AND
        # (b) we actually got data. Otherwise leave the ring alone — a
        # background refresher tick might land a non-empty result first
        # and we'd race over each other otherwise.
        if rows:
            with _history_lock:
                if not _history_rows:
                    _history_rows = rows
    # Filter to the requested sub-window if the caller asked for less than 60m.
    if since_minutes < HISTORY_WINDOW_MINUTES:
        cutoff = time.time() - (since_minutes * 60)
        def _ts_after(r):
            ts = r.get("ts")
            try:
                t = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
            except Exception:
                return True
            return t >= cutoff
        rows = [r for r in rows if _ts_after(r)]
    if limit and len(rows) > limit:
        rows = rows[-limit:]
    return jsonify(_thin_history_rows(rows, max_rows))

# /api/history/hosts: the fields it accepts, its default set (the All hosts charts) and the most per request.
_HISTORY_HOSTS_FIELDS = {f: (s, n) for s, n, f in _HISTORY_LEGACY_FIELD_MAP}
_HISTORY_HOSTS_DEFAULT = ("cpu_total", "ram_percent", "disk_root_pct", "net_recv", "io_write")
_HISTORY_HOSTS_MAX_FIELDS = 8


def _approved_hostnames() -> "set[str]":
    """Hostnames of approved agents in the registry."""
    data = agent_registry.load_agents()
    return {(a.get("hostname") or "").strip()
            for a in (data.get("agents") or {}).values()
            if a.get("status") == "approved" and (a.get("hostname") or "").strip()}


def _build_hosts_history(fields: "tuple[str, ...]", since_minutes: int, limit: int,
                         hostnames: "set[str]") -> dict:
    """One alarm-engine read per field across every host, split into per-host rows sorted by ts and
    kept for the given hostnames: {"hosts": {hostname: rows}, "failed": [fields whose read failed]}."""
    if not _alarm_engine_url:
        return {"hosts": {}, "failed": []}
    base = _alarm_engine_url.rstrip("/")
    futures = [
        _history_pool.submit(_fetch_history_series, base, *_HISTORY_HOSTS_FIELDS[f], f,
                             since_minutes, limit)
        for f in fields
    ]
    _HISTORY_REQ_RATE.add(len(futures))
    by_host: "dict[str, dict[str, dict]]" = {}
    failed: "list[str]" = []
    for fut in futures:
        field, points = fut.result()
        if points is None:
            failed.append(field)
            continue
        for p in points:
            ts, host = p.get("timestamp"), p.get("hostname")
            if not ts or host not in hostnames:
                continue
            by_host.setdefault(host, {}).setdefault(ts, {"ts": ts})[field] = p.get("value")
    return {"hosts": {h: sorted(rows.values(), key=lambda r: r["ts"]) for h, rows in by_host.items()},
            "failed": failed}


@app.route("/api/history/hosts")
def get_history_hosts():
    """Approved hosts' history for up to 8 fields as {"hosts": {hostname: rows}}, thinned per host;
    one alarm-engine read per field, cached unless a read failed (listed in "failed")."""
    raw = flask_request.args.get("fields")
    if raw is None:
        fields = list(_HISTORY_HOSTS_DEFAULT)
    else:
        fields = list(dict.fromkeys(f.strip() for f in raw.split(",") if f.strip()))
    if not fields or len(fields) > _HISTORY_HOSTS_MAX_FIELDS:
        return jsonify({"ok": False, "error": f"fields: 1 to {_HISTORY_HOSTS_MAX_FIELDS} names"}), 400
    unknown = [f for f in fields if f not in _HISTORY_HOSTS_FIELDS]
    if unknown:
        return jsonify({"ok": False, "error": "unknown field: " + ", ".join(unknown)}), 400
    try:
        since_minutes = int(flask_request.args.get("since_minutes", HISTORY_WINDOW_MINUTES))
    except (TypeError, ValueError):
        since_minutes = HISTORY_WINDOW_MINUTES
    try:
        limit = int(flask_request.args.get("limit", 0))
    except (TypeError, ValueError):
        limit = 0
    try:
        max_rows = int(flask_request.args.get("max_rows", _HISTORY_MAX_ROWS))
    except (TypeError, ValueError):
        max_rows = _HISTORY_MAX_ROWS
    if since_minutes < 1:
        since_minutes = HISTORY_WINDOW_MINUTES
    if limit < 0:
        limit = 0
    if max_rows < 0:
        max_rows = _HISTORY_MAX_ROWS
    if not _alarm_engine_url:
        return jsonify({"hosts": {}})
    fetch_since = min(since_minutes, 43200)
    names = _approved_hostnames()
    # Each read covers every host, so the per-series limit scales with the approved host count.
    fetch_limit = min(10000, (min(limit, 10000) if limit > 0 else HISTORY_FETCH_LIMIT) * max(1, len(names)))
    key = tuple(fields)
    got = _history_scoped(("hosts", key), fetch_since, fetch_limit,
                          lambda: _build_hosts_history(key, fetch_since, fetch_limit, names),
                          keep=lambda r: not r["failed"])
    out = {"hosts": {h: _thin_history_rows(rows[-limit:] if limit else rows, max_rows)
                     for h, rows in got["hosts"].items()}}
    if got["failed"]:
        out["failed"] = got["failed"]
    return jsonify(out)


@app.route("/api/llama-state")
def get_llama_state():
    """Lightweight endpoint polled every 2s. Reads state + model from the
    primary llama agent's most recent host-metrics push. Optional ?agent=
    targets a specific agent (PR1: only the primary writes to STORE so
    this is forward-compat plumbing)."""
    aid = flask_request.args.get("agent") or _primary_llama_agent_id()
    return jsonify(_build_llama_state_payload(aid))

@app.route("/api/llm/server/svcconfig")
def get_server_svcconfig():
    """Read and parse llama_server.service ExecStart args."""
    return proxies.proxy_to_primary("llama", "GET", "/llama/server/svcconfig")
@app.route("/api/llm/server/svcconfig", methods=["POST"])
def save_server_svcconfig():
    """Write updated ExecStart args back to llama_server.service, daemon-reload, optionally restart."""
    if auth.effective_role() != "admin":
        return jsonify({"ok": False, "error": "admin role required", "role_denied": True}), 403
    return proxies.proxy_to_primary("llama", "POST", "/llama/server/svcconfig",
                                json=flask_request.get_json() or {})
@app.route("/api/config")
def get_config():
    """Frontend bootstrap: poll interval, mode, proxy-tab visibility,
    agent-capability presence (drives LLM-related tab/pill visibility on
    fresh installs that have no llama or LMS agent approved yet)."""
    with _interval_override_lock:
        override = _interval_override
    caps = agent_registry.approved_agent_caps()
    with _interval_lock:
        reason = _interval_reason
    return jsonify({
        "poll_interval":    get_interval(),
        "interval_mode":    "manual" if override is not None else "auto",
        "interval_override": override,
        "interval_reason":  reason,
        "poll_interval_idle":   int(settings.manager.poll_interval),
        "poll_interval_active": int(settings.manager.fast_poll_interval),
        "proxies": {
            "llm_chat":  proxies.resolve_proxy_target("llm_chat")  is not None,
            "openclaw":  proxies.resolve_proxy_target("openclaw")  is not None,
            "image_gen": proxies.resolve_proxy_target("image_gen") is not None,
        },
        "agents": {
            "llama_present": caps["llama"],
            "lms_present":   caps["lms"],
            "vllm_present":  caps.get("vllm", False),
        },
    })

@app.route("/api/config/interval", methods=["POST"])
def set_interval_endpoint():
    """Set polling interval mode: auto (dynamic) or manual (fixed seconds)."""
    global _interval_override
    data = flask_request.get_json(force=True)
    mode = data.get("mode", "auto")
    if mode == "manual":
        val = int(data.get("value", 30))
        val = max(5, min(300, val))
        with _interval_override_lock:
            _interval_override = val
        log.info(f"Poll interval set to manual {val}s")
        return jsonify({"ok": True, "mode": "manual", "value": val})
    else:
        with _interval_override_lock:
            _interval_override = None
        set_interval("")
        log.info("Poll interval set to auto")
        return jsonify({"ok": True, "mode": "auto", "value": None})

@app.route("/api/alert")
def get_alert():
    latest = dict(_llama_sample_for_request())
    if not latest:
        return jsonify({"cpu": False, "cpu_cores": False,
                        "gpu_temp": False, "gpu_vram": False,
                        "disk": False, "ups": False})

    # CPU sustained > 95% — check last 30 seconds via alarm engine (InfluxDB-backed)
    cpu_sustained = False
    if _alarm_engine_url:
        with best_effort("interval: probe sustained CPU from AE", log=log):
            r = _ae_session.get(
                f"{_alarm_engine_url.rstrip('/')}/api/alarm/metrics/{_CPU_ALERT_SOURCE}/{_CPU_ALERT_METRIC}",
                params={"since_minutes": 1, "limit": 100},
                timeout=2,
            )
            if r.status_code == 200:
                cutoff = time.time() - 30
                points = r.json()
                recent = []
                for p in points:
                    ts_raw = p.get("timestamp", "")
                    try:
                        ts_val = datetime.fromisoformat(ts_raw).timestamp()
                    except (ValueError, TypeError):
                        continue
                    if ts_val >= cutoff:
                        recent.append(p)
                if recent and all((p.get("value") or 0) > 95.0 for p in recent):
                    cpu_sustained = True

    cpu_cores = latest.get("cpu_per_core", [])
    cores_at_max = sum(1 for c in cpu_cores if c >= 99.0)

    disk_alert = any(d["percent"] > 90.0 for d in latest.get("disk", []))

    ups = latest.get("ups", {})
    ups_alert = ups.get("on_battery") is True or (
        ups.get("warning_level") not in (None, "none", "")
        and ups.get("warning_level") != "none"
    )

    g = latest.get("gpu", {})
    gpu_temp = g.get("temperature_c") or 0
    lq = latest.get("liquidctl", {})
    aio = lq.get("aio", {})
    aio_temp_entry = aio.get("Liquid temperature")
    if isinstance(aio_temp_entry, dict):
        aio_temp = aio_temp_entry.get("value") or 0
    elif isinstance(aio_temp_entry, (int, float)):
        aio_temp = aio_temp_entry
    else:
        aio_temp = 0

    return jsonify({
        "cpu":              cpu_sustained,
        "cpu_cores":        cores_at_max > 12,
        "gpu_temp":         gpu_temp > 85.0,
        "gpu_temp_crit":    gpu_temp > 90.0,
        "gpu_vram":         (g.get("vram_usage_percent") or 0) > 96.0,
        "disk":             disk_alert,
        "ups":              ups_alert,
        "aio_temp_warn": aio_temp > 38.0,
        "aio_temp_crit": aio_temp > 40.0,
    })

# ---------------------------------------------------------------------------
# LLM Control
# ---------------------------------------------------------------------------
import configparser
import queue as _queue

CONFIG_INI   = Path("/usr/local/llama-server/config.ini")


@app.route("/api/llm/server/log/tail")
def llama_log_tail():
    """Return last 50 filtered lines of the llama log file (no streaming).

    Reads only the tail of the file (~128KB) — llama-server logs can grow to
    hundreds of MB, and loading the whole file into memory would balloon the
    process. Using a bounded deque also caps memory at <50 filtered lines.
    """
    return proxies.proxy_to_primary("llama", "GET", "/llama/log/tail")


def _request_agent(kind: str) -> "dict | None":
    """Resolve the agent a request targets: the picker ?agent= (capability-
    checked) else the provider default — matching proxy_to_primary's routing.
    Used by the *-stream-info direct-SSE URLs and the config.ini reader, so a
    picker selection follows through to the same host the proxies pick.
    Defensive: outside a request context (no flask_request) it returns the
    default, so module-level / non-HTTP callers stay safe."""
    aid = None
    try:
        aid = flask_request.args.get("agent")
    except Exception:
        aid = None
    if aid:
        spec = providers.get(kind)
        cap = spec.capability_key if spec else kind
        a = agent_registry.resolve_agent_by_id(aid, capability=cap)
        if a:
            return a
    did = agent_registry.default_agent_id_for(kind)
    return (agent_registry.resolve_agent_by_id(did) if did else None) \
        or agent_registry.primary_agent(kind)


@app.route("/api/llm/server/log/stream-info")
def llama_log_stream_info():
    agent = _request_agent("llama")
    if not agent:
        return jsonify({"ok": False, "error": "no primary llama agent set"}), 503
    refused = agent_registry.plain_http_refusal(agent)
    if refused:
        return jsonify({"ok": False, "error": refused}), 409
    path = "/llama/log/stream"
    token = agent_registry.issue_stream_token(agent["agent_id"], path, ttl=300)
    return jsonify({
        "ok": True,
        "url": f"{agent_registry.browser_reachable_bind_url(agent)}{path}?token={token}",
        "expires_in": 300,
    })


@app.route("/api/llm/server/log/stream")
def llama_log_stream():
    """SSE endpoint streaming llama-server log lines."""
    # Tight reap: the agent log keepalive is 15s, so 30s never kills a live
    # stream but quickly frees the worker when an agent goes silent — the
    # dominant thread-leak source under multi-agent log switching.
    return proxies.proxy_stream_to_primary("llama", "/llama/log/stream", read_timeout=30)
@app.route("/llm/log")
def llm_log_page():
    """Standalone pop-out llama-server log viewer."""
    html = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>Llama Server Log</title>
<style>
* { box-sizing: border-box; margin: 0; padding: 0; }
body { background: #0a0a0a; color: #8a8; font-family: monospace; font-size: 0.88em; display: flex; flex-direction: column; height: 100vh; }
#toolbar { background: #111; border-bottom: 1px solid #222; display: flex; align-items: center; gap: 10px; padding: 8px 12px; flex-shrink: 0; }
#toolbar span { color: #666; font-size: 0.85em; }
#autoScroll { accent-color: #7af; }
#log { flex: 1; overflow-y: auto; padding: 12px; white-space: pre-wrap; word-break: break-all; }
</style>
</head>
<body>
<div id="toolbar">
  <span>Llama Server Log — live</span>
  <label style="display:flex;align-items:center;gap:5px;color:#666;font-size:0.85em;cursor:pointer;margin-left:auto;">
    <input type="checkbox" id="autoScroll" checked> Auto-scroll
  </label>
  <button onclick="document.getElementById('log').textContent=''" style="background:#222;border:1px solid #333;border-radius:4px;color:#888;cursor:pointer;font-size:0.8em;padding:3px 10px;">Clear</button>
</div>
<div id="log"></div>
<script>
const log = document.getElementById('log');
const _ag = new URLSearchParams(location.search).get('agent');
const src = new EventSource('/api/llm/server/log/stream' + (_ag ? ('?agent=' + encodeURIComponent(_ag)) : ''));
src.onmessage = e => {
  const msg = JSON.parse(e.data);
  if (msg.keepalive) return;
  log.textContent += msg.line + '\\n';
  if (document.getElementById('autoScroll').checked) log.scrollTop = log.scrollHeight;
};
src.onerror = () => { log.textContent += '\\n[stream disconnected]\\n'; };
</script>
</body>
</html>"""
    resp = app.response_class(html, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/llm/server/status")
def llama_server_status():
    return proxies.proxy_to_primary("llama", "GET", "/llama/server/status")
@app.route("/api/llm/server/stop", methods=["POST"])
def llama_server_stop():
    return proxies.proxy_to_primary("llama", "POST", "/llama/server/stop")
@app.route("/api/llm/server/start", methods=["POST"])
def llama_server_start():
    return proxies.proxy_to_primary("llama", "POST", "/llama/server/start")
@app.route("/api/llm/server/restart", methods=["POST"])
def llama_server_restart():
    return proxies.proxy_to_primary("llama", "POST", "/llama/server/restart")


# Longer than the agent's own 300 s warm-up read timeout.
WAKE_TIMEOUT_S = 320


@app.route("/api/llm/server/wake", methods=["POST"])
def llama_server_wake():
    # Generous timeout — when --sleep-idle-seconds has unloaded the model,
    # the wake forces a reload from disk that can take many seconds.
    data     = flask_request.get_json(silent=True) or {}
    model_id = data.get("model_id") or data.get("model")
    forecast_wiring.count("model_wakes")
    return proxies.proxy_to_primary("llama", "POST", "/llama/server/wake",
                                    json=(data or None), timeout=WAKE_TIMEOUT_S, model_id=model_id)
def _read_ini():
    cp = configparser.ConfigParser(default_section="__DEFAULTS__", interpolation=None)
    cp.optionxform = str
    agent = _request_agent("llama")
    if agent:
        resp, _tried, _err = agent_registry.agent_request(
            "GET", agent, "/llama/config",
            headers={"Authorization": f"Bearer {agent['token']}"},
            timeout=5,
        )
        if resp is not None and resp.ok:
            data = resp.json() or {}
            for section, kv in data.items():
                cp.add_section(section)
                for k, v in (kv or {}).items():
                    cp.set(section, k, str(v) if v is not None else "")
            return cp
    cp.read(str(CONFIG_INI))
    return cp


@app.route("/api/llm/models")
def llm_models():
    return proxies.proxy_to_primary("llama", "GET", "/llama/models")
@app.route("/api/llm/mode", methods=["POST"])
def llm_mode():
    if auth.effective_role() != "admin":
        return jsonify({"ok": False, "error": "admin role required", "role_denied": True}), 403
    body = flask_request.get_json(silent=True) or {}
    return proxies.proxy_to_primary("llama", "POST", "/llama/mode", json=body, timeout=240)
@app.route("/api/llm/settings/save", methods=["POST"])
def llm_settings_save():
    if auth.effective_role() != "admin":
        return jsonify({"ok": False, "error": "admin role required", "role_denied": True}), 403
    return proxies.proxy_to_primary("llama", "POST", "/llama/settings/save", json={})
@app.route("/api/llm/load", methods=["POST"])
def llm_load():
    data     = flask_request.get_json(force=True)
    model_id = (data or {}).get("model_id") or (data or {}).get("model")
    forecast_wiring.count("model_loads")
    return proxies.proxy_to_primary("llama", "POST", "/llama/load",
                                 json=data, timeout=60, model_id=model_id)
@app.route("/api/llm/unload", methods=["POST"])
def llm_unload_model():
    data     = flask_request.get_json(force=True)
    model_id = (data or {}).get("model_id") or (data or {}).get("model")
    forecast_wiring.count("model_unloads")
    return proxies.proxy_to_primary("llama", "POST", "/llama/unload",
                                 json=data, model_id=model_id)
@app.route("/api/llm/config", methods=["GET"])
def llm_get_config():
    return proxies.proxy_to_primary("llama", "GET", "/llama/config")
@app.route("/api/llm/config", methods=["POST"])
def llm_save_config():
    body = flask_request.get_json(force=True)
    return proxies.proxy_to_primary("llama", "POST", "/llama/config", json=body)
def _traversal_in_path(value: str) -> bool:
    """True when a URL path fragment could escape its prefix once `..`/`.` are normalized."""
    if not value or "\\" in value or value.startswith("/"):
        return True
    return any(seg in ("", ".", "..") or urllib.parse.unquote(seg) in (".", "..")
               for seg in value.split("/"))


@app.route("/api/llm/config/<path:model_id>", methods=["DELETE"])
def llm_delete_config(model_id):
    """Remove a model from config.ini.

    If `?delete_cache=true` is passed, also unlink the specific quant's
    .gguf file from the HuggingFace cache. We delete only the quant-matching
    file (and its underlying blob) — never the whole repo — so a repo with
    multiple quants (e.g. Q4_K_M and Q5_K_M) loses only the one being deleted.
    Sharded quants (foo-Q4_K_M-00001-of-00003.gguf etc.) are matched by glob.
    """
    if _traversal_in_path(model_id):
        return jsonify({"ok": False, "error": "invalid model id"}), 400

    def _cascade(agent, r):
        if getattr(r, "ok", False):
            _store_reconciler.on_model_deleted(agent["agent_id"], model_id)

    return proxies.proxy_to_primary(
        "llama", "DELETE",
        f"/llama/config/{model_id}",
        params={"delete_cache": "true"} if (flask_request.args.get("delete_cache") or "").lower() == "true" else {},
        on_target=_cascade,
    )

# ---------------------------------------------------------------------------
# Benchmark (llama-bench) — proxied to the primary
# llama agent; the bench binaries live on the inference host.
# ---------------------------------------------------------------------------


@app.route("/api/llm/download", methods=["POST"])
def llm_download():
    data     = flask_request.get_json(force=True)
    return proxies.proxy_to_primary("llama", "POST", "/llama/download", json=data)


@app.route("/api/llm/download/cancel", methods=["POST"])
def llm_download_cancel():
    """Kill the running hf download / cache-prune subprocess on the primary
    llama agent. No body required."""
    return proxies.proxy_to_primary("llama", "POST", "/llama/download/cancel")
@app.route("/api/llm/download/stream-info")
def llm_download_stream_info():
    """Direct-agent SSE URL for HF download progress."""
    agent = _request_agent("llama")
    if not agent:
        return jsonify({"ok": False, "error": "no primary llama agent set"}), 503
    refused = agent_registry.plain_http_refusal(agent)
    if refused:
        return jsonify({"ok": False, "error": refused}), 409
    path = "/llama/download/stream"
    token = agent_registry.issue_stream_token(agent["agent_id"], path, ttl=900)  # downloads can be long
    return jsonify({
        "ok": True,
        "url": f"{agent_registry.browser_reachable_bind_url(agent)}{path}?token={token}",
        "expires_in": 900,
    })


@app.route("/api/llm/download/stream")
def llm_download_stream():
    return proxies.proxy_stream_to_primary("llama", "/llama/download/stream", long_running=True)


@app.route("/api/llm/build/stream-info")
def llm_build_stream_info():
    agent = _request_agent("llama")
    if not agent:
        return jsonify({"ok": False, "error": "no primary llama agent set"}), 503
    refused = agent_registry.plain_http_refusal(agent)
    if refused:
        return jsonify({"ok": False, "error": refused}), 409
    path = "/llama/build/stream"
    # 30-minute TTL because llama.cpp rebuilds can take >10 min on slower hosts.
    token = agent_registry.issue_stream_token(agent["agent_id"], path, ttl=1800)
    return jsonify({
        "ok": True,
        "url": f"{agent_registry.browser_reachable_bind_url(agent)}{path}?token={token}",
        "expires_in": 1800,
    })


@app.route("/api/llm/build", methods=["POST"])
def llm_build():
    body = flask_request.get_json(silent=True) or {}
    return proxies.proxy_to_primary("llama", "POST", "/llama/build", json=body)


@app.route("/api/llm/build/stream")
def llm_build_stream():
    return proxies.proxy_stream_to_primary("llama", "/llama/build/stream", long_running=True)


@app.route("/api/llm/builds")
def llm_builds():
    """Installed llama.cpp builds on the selected llama agent (read-only)."""
    rescan = (flask_request.args.get("rescan") or "").lower() in ("1", "true")
    return proxies.proxy_to_primary("llama", "GET", "/llama/builds", timeout=90,
                                    params={"rescan": "true"} if rescan else {})


@app.route("/api/llm/builds/activate", methods=["POST"])
def llm_builds_activate():
    """Make a listed build the active one on the selected llama agent (admin only)."""
    if auth.effective_role() != "admin":
        return jsonify({"ok": False, "error": "admin role required", "role_denied": True}), 403
    target = _request_agent("llama")
    if target:
        _bench_watcher.quiet_build_change(target["agent_id"])
    return proxies.proxy_to_primary("llama", "POST", "/llama/builds/activate", timeout=420,
                                    json=flask_request.get_json(silent=True) or {})


def _note_tool_start(provider: str, tool: str):
    """proxy_to_primary on_target hook: record the run against the agent the
    proxy actually picked, only when the agent accepted it."""
    def _hook(agent, resp):
        if resp.status_code != 200:
            return
        with best_effort("tool start ok-flag"):
            # A non-JSON body still counts as accepted; only an explicit
            # {"ok": false} means the agent refused the run.
            if (resp.json() or {}).get("ok") is False:
                return
        tool_activity.note_start(agent.get("agent_id") or "", provider, tool)
    return _hook


_tool_queue = None   # tool_queue.Queue, wired after the job service below (#897)


def _tool_start(provider: str, tool: str, path: str, cancel: str, body: dict, timeout: float = 15,
                pre: "str | None" = None):
    """Proxy a Tools start to its host, or queue it as a tool_run job when the host is held (#897)."""
    agent = _request_agent(provider)
    if not agent or _tool_queue is None:
        return proxies.proxy_to_primary(provider, "POST", path, json=body, timeout=timeout,
                                        on_target=_note_tool_start(provider, tool))
    aid = agent.get("agent_id") or ""
    probable = None   # memoised can_wait() so a held-but-unprobeable host isn't probed twice

    def _can_wait() -> bool:
        nonlocal probable
        if probable is None:
            probable = _tool_queue.can_wait(agent, provider)
        return probable

    if _tool_queue.held(aid) and _can_wait():
        return _tool_queue_answer(provider, agent, tool, path, cancel, body, pre=pre)
    resp = proxies.proxy_to_primary(provider, "POST", path, json=body, timeout=timeout, agent_id=aid,
                                    on_target=_note_tool_start(provider, tool))
    if _tool_refused(resp) and _can_wait():
        return _tool_queue_answer(provider, agent, tool, path, cancel, body, pre=pre)
    return resp


def _tool_refused(resp) -> bool:
    """True when a proxied start came back as the agent's busy-lock refusal."""
    r = resp[0] if isinstance(resp, tuple) else resp
    status = resp[1] if isinstance(resp, tuple) else getattr(resp, "status_code", 0)
    if status != 200:
        return False
    refused = False
    with best_effort("tool start refusal"):
        data = r.get_json(silent=True) or {}
        refused = data.get("ok") is False and bool(tool_queue.REFUSAL.search(str(data.get("error") or data.get("detail") or "")))
    return refused


def _tool_queue_answer(provider: str, agent: dict, tool: str, path: str, cancel: str, body: dict,
                       pre: "str | None" = None):
    try:
        info = _tool_queue.submit(provider=provider, agent=agent, tool=tool, path=path, cancel=cancel, body=body,
                                  user=tower.session_user(_flask_session), role=auth.effective_role() or "operator",
                                  pre=pre)
    except tool_queue.QueueFull as e:
        return jsonify({"ok": False, "error": e.message}), 409
    except jobs.JobError as e:
        return jsonify({"ok": False, "error": e.message}), 400
    return jsonify({"ok": True, "queued": True, **info, "agent_id": agent.get("agent_id")}), 202


@app.route("/api/benchmark/run", methods=["POST"])
def benchmark_run():
    """Offline benchmark start: llama-bench on the llama host, vllm bench serve on a vLLM host."""
    provider, perr = _tool_provider()
    if perr:
        return jsonify({"ok": False, "error": perr}), 400
    body = flask_request.get_json(force=True) or {}
    if provider == "vllm":
        return _tool_start("vllm", "benchmark", "/vllm/bench/run", "/vllm/bench/cancel", body)
    if provider != "llama":
        return jsonify({"ok": False, "error": f"provider {provider} has no offline benchmark"}), 400
    return _tool_start("llama", "benchmark", "/llama/bench/run", "/llama/bench/cancel", body,
                       pre="/llama/server/stop")


@app.route("/api/benchmark/stream")
def benchmark_stream():
    provider, perr = _tool_provider()
    if perr:
        return jsonify({"ok": False, "error": perr}), 400
    return proxies.proxy_stream_to_primary(provider, f"/{provider}/bench/stream", long_running=True)


AUTOTUNE_PROVIDERS = ("llama", "lms", "vllm")  # Providers the Tools Autotune module can drive.


def _tool_provider(tool: str = "benchmark") -> "tuple[str, str | None]":
    """(provider, error) for the Benchmark/Autotune tool routes: ?provider=, default llama."""
    provider, err = _bench_provider(flask_request.args.get("provider"))
    if err:
        return "llama", err
    allowed = bench_live.BENCH_PROVIDERS if tool == "benchmark" else AUTOTUNE_PROVIDERS
    if provider not in allowed:
        return provider, f"provider {provider} has no {tool} tools"
    return provider, None


def _bench_provider(value: "str | None") -> "tuple[str | None, str | None]":
    """(provider, error): default llama, must be a registered provider name."""
    provider = (value or "llama").strip()
    if provider not in providers.names():
        return None, f"unknown provider: {provider}"
    return provider, None


def _finite_or_none(value) -> "float | None":
    """Coerce to a finite float, else None (NaN/Inf would break JSON output)."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


_COND_KEYS = ("schema", "captured_start", "captured_end", "hardware", "os", "backend",
              "model", "context", "sampling", "snapshot")
_COND_MAX_BYTES = 6144


def _cond_size(d) -> int:
    return len(json.dumps(d, separators=(",", ":")))


_SECRET_FLAGS = ("--api-key", "--api-key-file", "--hf-token", "-hft", "--ssl-key-file", "--admin-key")
_SECRET_KV_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*(?:token|secret|key|password|passwd)[A-Za-z0-9_]*)=.+$", re.IGNORECASE)
_URL_USERINFO_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]+@")


def _redact_cmd(cmd) -> "str | None":
    """Server command line redacted token by token on whitespace: secret flag values, KEY=VALUE secrets, URL credentials."""
    if not isinstance(cmd, str):
        return None
    out, hide = [], False
    for tok in cmd.split():
        if hide:
            out.append("***")
            hide = False
            continue
        flag, eq, _val = tok.partition("=")
        if tok in _SECRET_FLAGS:
            out.append(tok)
            hide = True
        elif (eq and flag in _SECRET_FLAGS) or _SECRET_KV_RE.match(tok):
            out.append(f"{flag}=***")
        elif any(f in tok for f in _SECRET_FLAGS):
            out.append("***")
            hide = not eq
        else:
            out.append(_URL_USERINFO_RE.sub(r"\1***@", tok))
    return " ".join(out)


def _conditions_clean(raw) -> "dict | None":
    """Keep the known run-conditions keys; trim optional parts to fit _COND_MAX_BYTES."""
    if not isinstance(raw, dict):
        return None
    out = {k: raw[k] for k in _COND_KEYS if k in raw}
    if not out:
        return None
    if isinstance(out.get("backend"), dict) and "server_cmd" in out["backend"]:
        out["backend"] = {**out["backend"], "server_cmd": _redact_cmd(out["backend"].get("server_cmd"))}
    try:
        if _cond_size(out) > _COND_MAX_BYTES:
            out.pop("sampling", None)
        if _cond_size(out) > _COND_MAX_BYTES and isinstance(out.get("snapshot"), dict):
            out["snapshot"] = {k: v for k, v in out["snapshot"].items() if k != "end"}
        if _cond_size(out) > _COND_MAX_BYTES and isinstance(out.get("backend"), dict):
            out["backend"] = {k: v for k, v in out["backend"].items() if k != "server_cmd"}
        return out if _cond_size(out) <= _COND_MAX_BYTES else None
    except (TypeError, ValueError):
        return None


def _extra_json_whitelist(extra) -> "dict | None":
    """Keep only the known energy and run-conditions fields from a client extra_json dict."""
    if not isinstance(extra, dict):
        return None
    src = extra.get("energy_source")
    out = {
        "wh_per_ktok": _finite_or_none(extra.get("wh_per_ktok")),
        "energy_wh": _finite_or_none(extra.get("energy_wh")),
        "energy_source": (str(src)[:32] or None) if src is not None else None,
    }
    cond = _conditions_clean(extra.get("conditions"))
    if cond is not None:
        out["conditions"] = cond
    return out if any(v is not None for v in out.values()) else None


@app.route("/api/benchmark/results", methods=["GET"])
def benchmark_results():
    try:
        provider, perr = _bench_provider(flask_request.args.get("provider"))
        if perr:
            return jsonify({"ok": False, "error": perr}), 400
        agent = _request_agent(provider)
        agent_id = (agent or {}).get("agent_id") or ""
        conn = get_db()
        # The selected agent's rows plus legacy ('') rows; agent-specific wins
        # per model and build (ORDER puts agent rows first, the dedup below keeps them).
        rows = conn.execute(
            "SELECT model_id, avg_gen_tps, avg_ppt_tps, bench_tool, switches, ts, agent_id, avg_pg_tps, extra_json, "
            "build_name FROM model_benchmarks WHERE provider = ? AND (agent_id = ? OR agent_id = '') "
            "ORDER BY (agent_id = '') ASC",
            (provider, agent_id),
        ).fetchall()
        seen = set()
        out = []
        for r in rows:
            if (r[0], r[9]) in seen:
                continue
            seen.add((r[0], r[9]))
            try: switches = json.loads(r[4]) if r[4] else []
            except Exception: switches = []
            try: extra = json.loads(r[8]) if r[8] else None
            except Exception: extra = None
            out.append({
                "model_id":    r[0],
                "avg_gen_tps": _finite_or_none(r[1]),
                "avg_ppt_tps": _finite_or_none(r[2]),
                "avg_pg_tps":  _finite_or_none(r[7]),
                "bench_tool":  r[3],
                "switches":    switches,
                "ts":          r[5],
                "agent_id":    r[6],
                "extra_json":  extra,
                "build_name":  r[9] or "",
            })
        return jsonify({"results": out})
    except Exception as e:
        return _err_json("internal error", 500, exc=e)


@app.route("/api/benchmark/store", methods=["POST"])
def benchmark_store():
    try:
        data = flask_request.get_json(force=True) or {}
        model_id    = (data.get("model_id") or "").strip()
        avg_gen_tps = _finite_or_none(data.get("avg_gen_tps"))
        avg_ppt_tps = _finite_or_none(data.get("avg_ppt_tps"))
        avg_pg_tps  = _finite_or_none(data.get("avg_pg_tps"))
        bench_tool  = data.get("bench_tool") or ""
        switches    = data.get("switches") or []
        build_name  = str(data.get("build_name") or "").strip()[:64]
        if not model_id:
            return jsonify({"ok": False, "error": "model_id required"}), 400
        provider, perr = _bench_provider(data.get("provider"))
        if perr:
            return jsonify({"ok": False, "error": perr}), 400
        # Only llama's extra_json carries our energy fields; other providers
        # (e.g. vllm-bench-serve stats) keep their own shape untouched.
        extra = _extra_json_whitelist(data.get("extra_json")) if provider == "llama" \
            else (data.get("extra_json") if isinstance(data.get("extra_json"), dict) else None)
        agent = _request_agent(provider)
        agent_id = (agent or {}).get("agent_id") or ""
        from datetime import datetime, timezone
        ts = datetime.now(timezone.utc).isoformat()
        conn = get_db()
        conn.execute(
            "INSERT INTO model_benchmarks "
            "(model_id, agent_id, provider, build_name, avg_gen_tps, avg_ppt_tps, avg_pg_tps, bench_tool, switches, ts, extra_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(model_id, agent_id, provider, build_name) DO UPDATE SET "
            "  avg_gen_tps=excluded.avg_gen_tps,"
            "  avg_ppt_tps=excluded.avg_ppt_tps,"
            "  avg_pg_tps=excluded.avg_pg_tps,"
            "  bench_tool=excluded.bench_tool,"
            "  switches=excluded.switches,"
            "  ts=excluded.ts,"
            "  extra_json=excluded.extra_json",
            (model_id, agent_id, provider, build_name, avg_gen_tps, avg_ppt_tps, avg_pg_tps, bench_tool,
             json.dumps(switches), ts,
             json.dumps(extra) if isinstance(extra, dict) else None)
        )
        conn.commit()
        return jsonify({"ok": True})
    except Exception as e:
        return _err_json("internal error", 500, exc=e)


@app.route("/api/benchmark/results/<path:model_id>", methods=["DELETE"])
def benchmark_delete(model_id):
    try:
        provider, perr = _bench_provider(flask_request.args.get("provider"))
        if perr:
            return jsonify({"ok": False, "error": perr}), 400
        agent = _request_agent(provider)
        agent_id = (agent or {}).get("agent_id") or ""
        conn = get_db()
        # Remove what this agent's view shows: its own rows + any legacy ('') rows;
        # ?build= limits it to one build's saved result.
        build = flask_request.args.get("build")
        scope = " AND build_name=?" if build is not None else ""
        conn.execute(
            "DELETE FROM model_benchmarks WHERE model_id=? AND provider=? AND (agent_id=? OR agent_id='')" + scope,
            (model_id, provider, agent_id) + ((build.strip()[:64],) if build is not None else ()),
        )
        conn.commit()
        return jsonify({"ok": True})
    except Exception as e:
        return _err_json("internal error", 500, exc=e)


# --- Cross-tool run ledger (#770) — Tools tab records every completed run ---

_TOOL_RUNS_CAP = 200
_TOOL_RUN_TOOLS = ("benchmark", "autotune", "quality", "tower_eval")


def _tool_run_switches(raw) -> dict:
    """A run's switches as a capped {str: str} map; anything else reads empty."""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        if len(out) >= 48:
            break
        if isinstance(v, (dict, list)) or v is None or not str(k).strip():
            continue
        if isinstance(v, float) and _finite_or_none(v) is None:
            continue
        out[str(k).strip()[:80]] = str(v)[:200]
    return out


@app.route("/api/tools/runs", methods=["POST"])
def tool_runs_record():
    try:
        data = flask_request.get_json(force=True) or {}
        tool = (data.get("tool") or "").strip()
        if tool not in _TOOL_RUN_TOOLS:
            return jsonify({"ok": False, "error": "unknown tool"}), 400
        model_id = (data.get("model_id") or "").strip()
        if not model_id:
            return jsonify({"ok": False, "error": "model_id required"}), 400
        provider, perr = _bench_provider(data.get("provider"))
        if perr:
            return jsonify({"ok": False, "error": perr}), 400
        # Summary keeps only JSON-safe scalars, capped in count and string
        # length; numbers are finite or dropped.
        summary = {}
        for k, v in data.items():
            if k in ("tool", "model_id", "ok", "provider", "run_id", "agent_id", "conditions") \
                    or len(summary) >= 24:
                continue
            if isinstance(v, bool):
                summary[k] = v
            elif isinstance(v, str):
                summary[k] = v[:200]
            elif isinstance(v, (int, float)):
                f = _finite_or_none(v)
                if f is not None:
                    summary[k] = f
        switches = _tool_run_switches(data.get("switches"))
        if switches:
            summary["switches"] = switches
        # Only a machine token may name its own agent; a browser request is
        # always attributed to the agent it routes to.
        caller = agent_registry.agent_by_token(
            (flask_request.headers.get("Authorization") or "")
            .removeprefix("Bearer ").strip())
        agent = caller or _request_agent(provider)
        agent_id = (agent or {}).get("agent_id") or ""
        run_id = (data.get("run_id") or "").strip()[:120] or None
        cond = _conditions_clean(data.get("conditions"))
        cond_json = json.dumps(cond, separators=(",", ":")) if cond is not None else None
        ts = datetime.now(timezone.utc).isoformat()
        conn = get_db()
        # OR IGNORE + the partial unique index collapses the agent's row and
        # every watching dashboard's row for the same run into one.
        build_active = data.get("build_active")
        conn.execute(
            "INSERT OR IGNORE INTO tool_runs "
            "(tool, model_id, agent_id, provider, ok, summary, ts, run_id, conditions, build_active) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (tool, model_id, agent_id, provider,
             1 if data.get("ok", True) else 0, json.dumps(summary), ts, run_id, cond_json,
             int(build_active) if isinstance(build_active, bool) else None))
        if switches and run_id:
            # A collapsed duplicate still backfills switches the first writer lacked.
            conn.execute(
                "UPDATE tool_runs SET summary = json_set(COALESCE(summary, '{}'), '$.switches', json(?)) "
                "WHERE tool = ? AND run_id = ? AND model_id = ? AND json_extract(summary, '$.switches') IS NULL",
                (json.dumps(switches), tool, run_id, model_id))
        if cond_json and run_id:
            conn.execute(
                "UPDATE tool_runs SET conditions = ? "
                "WHERE tool = ? AND run_id = ? AND model_id = ? AND conditions IS NULL",
                (cond_json, tool, run_id, model_id))
        if isinstance(build_active, bool) and run_id:
            conn.execute(
                "UPDATE tool_runs SET build_active = ? "
                "WHERE tool = ? AND run_id = ? AND model_id = ? AND build_active IS NULL",
                (int(build_active), tool, run_id, model_id))
        conn.execute(
            "DELETE FROM tool_runs WHERE tool = ? AND id NOT IN "
            "(SELECT id FROM tool_runs WHERE tool = ? ORDER BY id DESC LIMIT ?)",
            (tool, tool, _TOOL_RUNS_CAP))
        conn.commit()
        return jsonify({"ok": True})
    except Exception as e:
        return _err_json("internal error", 500, exc=e)


def _tool_run_row(r) -> dict:
    try:
        summary = json.loads(r[5]) if r[5] else {}
    except Exception:
        summary = {}
    conditions = None
    if len(r) > 8 and r[8]:
        try:
            conditions = json.loads(r[8])
        except Exception:
            conditions = None
    return {"tool": r[0], "model_id": r[1], "agent_id": r[2],
            "provider": r[3], "ok": bool(r[4]), "summary": summary, "ts": r[6],
            "run_id": r[7] if len(r) > 7 else None, "conditions": conditions}


@app.route("/api/tools/runs", methods=["GET"])
def tool_runs_recent():
    try:
        raw = flask_request.args.get("limit", type=int)
        limit = max(1, min(100, 100 if raw is None else raw))
        where, params = [], []
        for col in ("tool", "model_id", "agent_id"):
            val = flask_request.args.get(col)
            if val:
                where.append(f"{col} = ?")
                params.append(val)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        conn = get_db()
        rows = conn.execute(
            "SELECT tool, model_id, agent_id, provider, ok, summary, ts, run_id, conditions "
            f"FROM tool_runs{clause} ORDER BY id DESC LIMIT ?", (*params, limit)).fetchall()
        out = [_tool_run_row(r) for r in rows]
        totals = {r[0]: r[1] for r in conn.execute(
            "SELECT tool, COUNT(*) FROM tool_runs GROUP BY tool")}
        # Newest row per tool, so tiles survive one tool flooding the page.
        latest = {r[0]: _tool_run_row(r) for r in conn.execute(
            "SELECT tool, model_id, agent_id, provider, ok, summary, ts, run_id, conditions "
            "FROM tool_runs WHERE id IN (SELECT MAX(id) FROM tool_runs GROUP BY tool)")}
        return jsonify({"runs": out, "totals": totals, "latest": latest})
    except Exception as e:
        return _err_json("internal error", 500, exc=e)


@app.route("/api/tools/activity", methods=["GET"])
def tool_activity_get():
    """Which tools are running fleet-wide, so every dashboard shows the same
    run indicators rather than only the browser that started the run."""
    try:
        snap = tool_activity.snapshot()
        snap["queue"] = _tool_queue.snapshot() if _tool_queue is not None else {}
        me = None
        with best_effort("tool activity: session user"):
            me = tower.session_user(_flask_session)
        for rows in snap["queue"].values():
            for row in rows:
                row["mine"] = bool(me) and row.get("user") == me
        return jsonify(snap)
    except Exception as e:
        return _err_json("internal error", 500, exc=e)


@app.route("/api/tools/runs", methods=["DELETE"])
def tool_runs_clear():
    try:
        conn = get_db()
        conn.execute("DELETE FROM tool_runs")
        conn.commit()
        return jsonify({"ok": True})
    except Exception as e:
        return _err_json("internal error", 500, exc=e)


@app.route("/api/benchmark/models", methods=["GET"])
def benchmark_models():
    """Return all configured model IDs from config.ini section names."""
    try:
        cp = _read_ini()
        models = list(cp.sections())
        return jsonify({"models": models})
    except Exception as e:
        return _err_json("internal error", 500, exc=e, models=[])


@app.route("/api/benchmark/perf-mode", methods=["POST"])
def benchmark_perf_mode():
    """Switch host perf mode: performance | powersave | auto (release the hold).
    Targets ?agent= or the default llama agent — never llama pool round-robin."""
    body = flask_request.get_json(force=True) or {}
    aid = flask_request.args.get("agent") or agent_registry.default_agent_id_for("llama")
    if not aid:
        return jsonify({"ok": False,
                        "error": "no llama agent selected and no default llama agent configured"}), 404
    return proxies.proxy_to_primary("llama", "POST", "/llama/bench/perf-mode",
                                    json=body, timeout=35, agent_id=aid)


@app.route("/api/benchmark/cancel", methods=["POST"])
def benchmark_cancel():
    """Terminate the running benchmark subprocess on the picked agent."""
    provider, perr = _tool_provider()
    if perr:
        return jsonify({"ok": False, "error": perr}), 400
    return proxies.proxy_to_primary(provider, "POST", f"/{provider}/bench/cancel", timeout=10)


# --- Auto-tune CTX (iterative -fitt convergence) ---
# Pure proxy to the primary llama agent. The bisection loop and llama-server
# subprocess live on the agent host where the binary and GPU are.

@app.route("/api/llm/autotune/run", methods=["POST"])
def llm_autotune_run():
    body = flask_request.get_json(force=True) or {}
    provider, perr = _tool_provider("autotune")
    if perr:
        return jsonify({"ok": False, "error": perr}), 400
    body.pop("provider", None)
    # The quality guard shares this route; it is a tool of its own to the gate.
    tool = "quality" if (body.get("mode") or "") == "quality" else "autotune"
    return _tool_start(provider, tool, f"/{provider}/autotune/run", f"/{provider}/autotune/cancel", body)


@app.route("/api/llm/autotune/stream")
def llm_autotune_stream():
    provider, perr = _tool_provider("autotune")
    if perr:
        return jsonify({"ok": False, "error": perr}), 400
    return proxies.proxy_stream_to_primary(provider, f"/{provider}/autotune/stream", long_running=True)


@app.route("/api/llm/autotune/stream-info")
def llm_autotune_stream_info():
    """Direct-agent SSE URL for auto-tune progress (matches download/log pattern)."""
    provider, perr = _tool_provider("autotune")
    if perr:
        return jsonify({"ok": False, "error": perr}), 400
    agent = _request_agent(provider)
    if not agent:
        return jsonify({"ok": False, "error": f"no primary {provider} agent set"}), 503
    refused = agent_registry.plain_http_refusal(agent)
    if refused:
        return jsonify({"ok": False, "error": refused}), 409
    path = f"/{provider}/autotune/stream"
    token = agent_registry.issue_stream_token(agent["agent_id"], path, ttl=1800)
    return jsonify({
        "ok": True,
        "url": f"{agent_registry.browser_reachable_bind_url(agent)}{path}?token={token}",
        "expires_in": 1800,
    })


@app.route("/api/llm/autotune/cancel", methods=["POST"])
def llm_autotune_cancel():
    provider, perr = _tool_provider("autotune")
    if perr:
        return jsonify({"ok": False, "error": perr}), 400
    return proxies.proxy_to_primary(provider, "POST", f"/{provider}/autotune/cancel", timeout=10)


@app.route("/api/llm/autotune/preflight")
def llm_autotune_preflight():
    provider, perr = _tool_provider("autotune")
    if perr:
        return jsonify({"ok": False, "error": perr}), 400
    return proxies.proxy_to_primary(provider, "GET", f"/{provider}/autotune/preflight", timeout=20)


@app.route("/api/llm/autotune/status")
def llm_autotune_status():
    """Newest successful tune per (agent, model) with the llama.cpp build it ran on vs the host's current build.
    Scoped to ?agent_id=, else the ?agent= / default host of ?provider= (llama); rows of every host when none resolves."""
    try:
        want_model = (flask_request.args.get("model_id") or "").strip()
        want_agent = (flask_request.args.get("agent_id") or "").strip()
        if not want_agent:
            provider, _perr = _tool_provider("autotune")
            want_agent = str((_request_agent(provider) or {}).get("agent_id") or "")
        # Skips the rows a build run wrote for builds other than the one active then.
        where = "tool = 'autotune' AND ok = 1 AND COALESCE(build_active, 1) = 1"
        params = []
        if want_model:
            where += " AND model_id = ?"
            params.append(want_model)
        if want_agent:
            where += " AND agent_id = ?"
            params.append(want_agent)
        conn = get_db()
        rows = conn.execute(
            "SELECT tool, model_id, agent_id, provider, ok, summary, ts, run_id FROM tool_runs "
            f"WHERE id IN (SELECT MAX(id) FROM tool_runs WHERE {where} GROUP BY agent_id, model_id)", params
        ).fetchall()
        items = []
        builds: dict = {}
        for r in rows:
            row = _tool_run_row(r)
            aid = row["agent_id"]
            if aid not in builds:
                builds[aid] = _llama_build_of(aid)
            tuned, cur = (row["summary"].get("llama_build") or ""), builds[aid]
            stale = (tuned != cur) if (tuned and cur) else None
            # A verify that came back regressed leaves the tune unconfirmed, whatever the build says.
            if row["summary"].get("regressed"):
                stale = True
            items.append({"agent_id": aid, "model_id": row["model_id"], "ts": row["ts"], "ok": row["ok"],
                          "mode": row["summary"].get("mode") or "tune", "llama_build": tuned or None,
                          "current_build": cur or None,
                          "stale": stale, "summary": row["summary"]})
        return jsonify({"ok": True, "items": items})
    except Exception as e:
        return _err_json("internal error", 500, exc=e)


@app.route("/api/llm/cache")
def llm_cache_list():
    """Run hf cache list --format json and return parsed data."""
    return proxies.proxy_to_primary("llama", "GET", "/llama/cache")
@app.route("/api/llm/cache/gguf")
def llm_cache_gguf():
    """List .gguf files in the primary llama agent's HF cache."""
    return proxies.proxy_to_primary("llama", "GET", "/llama/cache/gguf")
@app.route("/api/llm/cache/prune", methods=["POST"])
def llm_cache_prune():
    return proxies.proxy_to_primary("llama", "POST", "/llama/cache/prune")
@app.route("/api/llm/cache/rm", methods=["POST"])
def llm_cache_rm():
    data    = flask_request.get_json(force=True)
    return proxies.proxy_to_primary("llama", "POST", "/llama/cache/rm", json=data)
@app.route("/api/llm/hf-trending")
def llm_hf_trending():
    """Fetch trending HF models; validated limit/size/sort forwarded to the agent."""
    params = {}
    limit = flask_request.args.get("limit", type=int)
    if limit and 1 <= limit <= 50:
        params["limit"] = limit
    for key in ("min_b", "max_b"):
        v = (flask_request.args.get(key) or "").upper()
        if re.fullmatch(r"\d{1,4}B", v):
            params[key] = v
    sort = flask_request.args.get("sort")
    if sort in ("trending", "downloads", "newest"):
        params["sort"] = sort
    return proxies.proxy_to_primary("llama", "GET", "/llama/hf-trending", params=params)


# ---------------------------------------------------------------------------
# Per-agent telemetry helpers — backed by provider_state.STORE.
#
# Storage replaces the prior 11 singleton globals. Default-agent fallback
# preserves byte-for-byte today's single-primary behavior for any caller
# that doesn't pass ?agent= — PR1 keeps the receive_remote_host_metrics
# primary gate so STORE.all_for("llama") still contains at most one
# agent's sample.
# ---------------------------------------------------------------------------

def _primary_llama_agent_id() -> "str | None":
    # default_agent_id_for (default_<p>_id → primary_<p>_id → first approved
    # capable) is the SAME resolver /api/agents/list-by-provider marks as the
    # picker default, so the no-?agent= fallback and the picker default always
    # agree.
    return agent_registry.default_agent_id_for("llama")


def _primary_lms_agent_id() -> "str | None":
    return agent_registry.default_agent_id_for("lms")


def _primary_vllm_agent_id() -> "str | None":
    return agent_registry.default_agent_id_for("vllm")


def _llama_sample_for_request() -> dict:
    """The llama host sample for the ?agent= selection, else the default
    agent. Drives /api/metrics + /api/alert so the Dashboard llama.cpp cards
    follow the picker."""
    aid = _llama_agent_id_for_request()
    if not aid:
        return {}
    w = provider_state.STORE.get("llama", aid)
    return (w or {}).get("sample") or {}


def _llama_agent_id_for_request() -> "str | None":
    return flask_request.args.get("agent") or _primary_llama_agent_id()


def _primary_llama_last_seen() -> float:
    aid = _primary_llama_agent_id()
    if not aid:
        return 0.0
    w = provider_state.STORE.get("llama", aid)
    return float((w or {}).get("last_seen") or 0.0)




def _primary_lms_last_seen() -> float:
    aid = _primary_lms_agent_id()
    if not aid:
        return 0.0
    w = provider_state.STORE.get("lms", aid)
    return float((w or {}).get("last_seen") or 0.0)


def _primary_vllm_last_seen() -> float:
    aid = _primary_vllm_agent_id()
    if not aid:
        return 0.0
    w = provider_state.STORE.get("vllm", aid)
    return float((w or {}).get("last_seen") or 0.0)


def _any_lms_busy() -> bool:
    """True iff at least one LMS agent has a fresh sample (<15s) AND any
    ps entry is non-IDLE. Replaces the old singleton staleness check at
    set_interval that read _lmstudio_last_seen directly."""
    now = time.time()
    for wrapper in provider_state.STORE.all_for("lms").values():
        if (now - (wrapper.get("last_seen") or 0)) > 15:
            continue
        ps = (wrapper.get("sample") or {}).get("ps") or []
        if any(str(p.get("status") or "").upper() not in ("IDLE", "STOPPED", "")
               for p in ps if isinstance(p, dict)):
            return True
    return False


# Process-wide shutdown signal. Long-lived SSE generators check this and
# exit on True so cheroot.stop() doesn't hang waiting on sockets that
# never close on their own (browser EventSources stay connected forever).
_shutting_down: bool = False


def _legacy_residency(llama: dict) -> dict:
    """Project an old agent's binary state onto the residency shape."""
    state = llama.get("state") or "unknown"
    raw = llama.get("model")
    has_model = isinstance(raw, str) and bool(raw) and not raw.endswith(" (unloaded)")
    if state == "awake":
        agg = "active" if has_model else "idle"
    elif state == "sleeping":
        agg = "sleeping"
    else:
        agg = "off"
    return {"aggregate": agg, "models": [], "servers": {"llama": "down" if agg == "off" else "up"},
            "ts": None, "source": "legacy"}


def _as_float(v: "object", default: float = 0.0) -> float:
    """Coerce a wire value to float; default on anything unparseable or non-finite."""
    try:
        f = float(v)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def _build_llama_state_payload(agent_id: "str | None" = None) -> dict:
    """Snapshot the same shape /api/llama-state returns, plus residency + freshness (#966)."""
    if agent_id is None:
        agent_id = _primary_llama_agent_id()
    wrapper = provider_state.STORE.get("llama", agent_id) if agent_id else None
    sample = (wrapper or {}).get("sample") or {}
    llama = sample.get("llama") or {}
    m = providers.llama.clean_display_model(llama.get("model"))
    now = time.time()
    push_age = provider_state.age_of(wrapper, now)
    agent_online = push_age is not None and push_age < 30.0
    fresh_ts = max(float((wrapper or {}).get("last_seen") or 0.0), _as_float(llama.get("pulled_at")))
    stale = fresh_ts == 0 or (now - fresh_ts) > provider_state.STALE_AFTER_S
    res = llama.get("residency") if isinstance(llama.get("residency"), dict) else _legacy_residency(llama)
    return {
        "state": llama.get("state") or "unknown",
        "model": m,
        "port":  provider_state.llama_port_for(agent_id),
        "agent_online": agent_online,
        "agent_age_s": round(push_age, 1) if push_age is not None else None,
        "age_s": round(max(0.0, now - fresh_ts), 1) if fresh_ts else None,
        "stale": stale,
        "aggregate": res.get("aggregate") or "unknown",
        "residency": res,
        "power": llama.get("power") if isinstance(llama.get("power"), dict) else None,
        "pulled": bool(llama.get("pulled_at")),
        "build_method": llama.get("build_method"),
    }


_LLAMA_STATE_FP_KEYS = ("state", "aggregate", "model", "agent_online", "stale", "port", "power")


def _broadcast_llama_state_if_changed(agent_id: "str | None" = None) -> None:
    """Per-(provider, agent_id) fingerprint-debounced SSE fan-out.
    Falls back to the primary llama agent when agent_id is None."""
    if agent_id is None:
        agent_id = _primary_llama_agent_id()
    if not agent_id:
        return
    payload = _build_llama_state_payload(agent_id)
    provider_state.STORE.broadcast_if_changed(
        "llama", agent_id, payload,
        fingerprint_keys=_LLAMA_STATE_FP_KEYS,
    )


def _set_llama_awake_from_sample(sample: dict) -> None:
    """Derive the global llama-awake flag from a residency-aware or legacy sample."""
    llama = (sample or {}).get("llama") or {}
    res = llama.get("residency")
    if isinstance(res, dict) and res.get("aggregate"):
        set_llama_awake(res["aggregate"] in ("active", "loading"))
    elif llama.get("state") in ("awake", "sleeping"):
        set_llama_awake(llama["state"] == "awake")


def _request_json_object() -> "dict | None":
    """Parsed request JSON body when it is a JSON object, else None."""
    try:
        data = flask_request.get_json(force=True)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


# Live-only bucket pushed by agents with no inference provider (#1041); never an inference provider.
SYSTEM_PROVIDER = "system"


def _provider_cap_key(provider: str) -> str:
    spec = providers.get(provider)
    if spec:
        return spec.capability_key
    return "sysperf" if provider == SYSTEM_PROVIDER else provider


def _refuse_unadvertised_provider(agent: dict, provider: str):
    """403 response when the agent doesn't advertise the provider's capability, else None."""
    cap_key = _provider_cap_key(provider)
    caps = agent.get("capabilities")
    if isinstance(caps, dict) and caps.get(cap_key):
        return None
    return jsonify({"ok": False,
                    "error": f"agent does not advertise the {cap_key} capability"}), 403


def _note_build_run(aid: str, sample: dict) -> None:
    """Keeps the build-change re-check quiet while a llama sample flags a multi-build run, and
    asks the agent to switch back a Report Card run no job here runs any more (#1400)."""
    llama = sample.get("llama") if isinstance(sample, dict) else None
    owner = llama.get("build_run") if isinstance(llama, dict) else None
    if not owner:
        return
    with best_effort("build run sample"):
        _bench_watcher.quiet_build_change(aid)
        if owner == "reportcard":
            report_card.maybe_return_build(aid)


@app.route("/api/remote/host-metrics", methods=["POST"])
def receive_remote_host_metrics():
    tok = agent_registry.bearer_from_request()
    agent = agent_registry.agent_by_token(tok or "")
    if not agent:
        return jsonify({"ok": False, "error": "invalid token or not approved"}), 401
    data = _request_json_object()
    if data is None:
        return jsonify({"ok": False, "error": "payload must be a JSON object"}), 400
    refused = _refuse_unadvertised_provider(agent, "llama")
    if refused is not None:
        return refused
    _AGENT_PUSH_RATE.add(1)
    # PR2: every approved llama-capable agent pushes; STORE partitions them.
    aid = agent["agent_id"]
    provider_state.STORE.put("llama", aid, data)
    _note_build_run(aid, data)
    if provider_state.STORE.mark_online("llama", aid):
        log.info(f"llama agent online [agent {aid[:8]}@{agent.get('hostname','?')}]")
    if aid == _primary_llama_agent_id():
        _set_llama_awake_from_sample(data)
    # Broadcast outside the lock — STORE.broadcast_if_changed handles its
    # own locking and drops it before fanning out to queues.
    _broadcast_llama_state_if_changed(aid)
    return jsonify({"ok": True})


@app.route("/api/remote/provider-state", methods=["POST"])
def receive_provider_state():
    """Generic per-provider envelope: {provider, sample}. New agents prefer
    this; old agents keep posting to /api/remote/host-metrics or
    /api/remote/lmstudio (still wired below). Returns 404 for unknown
    providers so an old manager looks indistinguishable to a new agent."""
    tok = agent_registry.bearer_from_request()
    agent = agent_registry.agent_by_token(tok or "")
    if not agent:
        return jsonify({"ok": False, "error": "invalid token or not approved"}), 401
    body = _request_json_object()
    if body is None:
        return jsonify({"ok": False, "error": "payload must be a JSON object"}), 400
    provider = (body.get("provider") or "").strip()
    sample = body.get("sample") or {}
    if not isinstance(sample, dict):
        return jsonify({"ok": False, "error": "sample must be a JSON object"}), 400
    if provider != SYSTEM_PROVIDER and providers.get(provider) is None:
        return jsonify({"ok": False, "error": f"unknown provider: {provider}"}), 404
    refused = _refuse_unadvertised_provider(agent, provider)
    if refused is not None:
        return refused
    _AGENT_PUSH_RATE.add(1)
    aid = agent["agent_id"]
    provider_state.STORE.put(provider, aid, sample)
    if provider == "llama":
        _note_build_run(aid, sample)
    if provider_state.STORE.mark_online(provider, aid):
        log.info(f"{provider} agent online "
                 f"[agent {aid[:8]}@{agent.get('hostname','?')}]")
    if provider == "llama":
        if aid == _primary_llama_agent_id():
            _set_llama_awake_from_sample(sample)
        _broadcast_llama_state_if_changed(aid)
    elif provider == "lms":
        set_lms_active(_any_lms_busy())
    return jsonify({"ok": True})


@app.route("/api/agents/list-by-provider", methods=["GET"])
def agents_list_by_provider():
    """Non-admin-gated picker enumeration. Returns approved agents grouped
    by provider with hostname + is_default + online flag — deliberate
    info-disclosure tradeoff so dashboard viewers can render the picker
    without holding admin CIDR access. See plan §Read endpoint shape."""
    out: dict = {}
    data = agent_registry.load_agents()
    agents_map = data.get("agents") or {}
    now = time.time()
    for prov in providers.names():
        spec = providers.get(prov)
        cap_key = spec.capability_key if spec else prov
        # Same resolver the no-?agent= endpoints use as their fallback, so the
        # picker's default chip == the host every un-parameterized call hits.
        default_id = agent_registry.default_agent_id_for(prov)
        rows = []
        for aid, a in agents_map.items():
            if a.get("status") != "approved":
                continue
            if not (a.get("capabilities") or {}).get(cap_key):
                continue
            wrap = provider_state.STORE.get(prov, aid) or {}
            last_seen = float(wrap.get("last_seen") or 0)
            threshold = spec.online_threshold_s if spec else 30.0
            is_online = (now - last_seen) < threshold if last_seen else False
            rows.append({
                "agent_id": aid,
                "hostname": a.get("hostname"),
                "is_default": aid == default_id,
                "online": is_online,
                "age_s": round(now - last_seen, 1) if last_seen else None,
            })
        out[prov] = rows
    return jsonify(out)


@app.route("/api/agents/hosts", methods=["GET"])
def agents_hosts():
    """Non-admin list of every approved host with its providers and liveness, for any signed-in
    user; includes hosts without an LLM server. Online when any bucket is within its threshold."""
    agents_map = agent_registry.load_agents().get("agents") or {}
    names = providers.names()
    specs = {p: providers.get(p) for p in names}
    now = time.time()
    rows = []
    for aid, a in agents_map.items():
        if a.get("status") != "approved":
            continue
        caps = a.get("capabilities") or {}
        prov_list = [p for p in names
                     if specs[p] and caps.get(specs[p].capability_key)]
        if not prov_list and not caps.get("sysperf"):
            continue
        newest = 0.0
        online = False
        for bucket in [*names, SYSTEM_PROVIDER]:
            wrap = provider_state.STORE.get(bucket, aid) or {}
            seen = float(wrap.get("last_seen") or 0)
            if not seen:
                continue
            newest = max(newest, seen)
            spec = specs.get(bucket)
            threshold = spec.online_threshold_s if spec else 30.0
            if (now - seen) < threshold:
                online = True
        rows.append({
            "agent_id": aid,
            "hostname": a.get("hostname"),
            "providers": prov_list,
            "online": online,
            "age_s": round(now - newest, 1) if newest else None,
        })
    rows.sort(key=lambda r: (r["hostname"] is None, (r["hostname"] or "").lower()))
    return jsonify({"hosts": rows})


@app.route("/api/agents/<agent_id>/system", methods=["GET"])
def agents_system_sample(agent_id):
    """Non-admin live system sample of one approved host, for any signed-in user."""
    a = (agent_registry.load_agents().get("agents") or {}).get(agent_id)
    if not a or a.get("status") != "approved":
        return jsonify({"ok": False, "error": "unknown host"}), 404
    now = time.time()
    newest, online, sample, sample_seen = 0.0, False, {}, 0.0
    for bucket in [SYSTEM_PROVIDER, *providers.names()]:
        wrap = provider_state.STORE.get(bucket, agent_id) or {}
        seen = float(wrap.get("last_seen") or 0)
        if not seen:
            continue
        newest = max(newest, seen)
        spec = providers.get(bucket) if bucket != SYSTEM_PROVIDER else None
        if (now - seen) < (spec.online_threshold_s if spec else 30.0):
            online = True
        got = _system_sample_of(bucket, wrap.get("sample"))
        if got and seen > sample_seen:
            sample, sample_seen = got, seen
    return jsonify({
        "agent_id": agent_id,
        "hostname": a.get("hostname"),
        "online": online,
        "age_s": round(now - newest, 1) if newest else None,
        "sample": sample,
    })


def _system_sample_of(bucket, sample):
    """The system sample a bucket carries: system and llama samples as they are, the system block of lms/vllm."""
    if not isinstance(sample, dict) or not sample:
        return {}
    if bucket in (SYSTEM_PROVIDER, "llama"):
        return sample
    block = sample.get("system")
    if not isinstance(block, dict) or not block:
        return {}
    out = dict(block)
    if sample.get("mac_power") and "mac_power" not in out:
        out["mac_power"] = sample["mac_power"]
    if sample.get("ts") is not None and "ts" not in out:
        out["ts"] = sample["ts"]
    return out


@app.route("/api/agents/metrics", methods=["GET"])
def agents_metrics():
    """Returns every agent's most-recent sample for one provider.
    Requires ?provider=<name>. Admin-gated since it exposes raw telemetry."""
    deny = _require_admin()
    if deny is not None:
        return deny
    provider = (flask_request.args.get("provider") or "").strip()
    if provider not in providers.names():
        return jsonify({"ok": False, "error": f"unknown provider: {provider}"}), 400
    now = time.time()
    spec = providers.get(provider)
    threshold = spec.online_threshold_s if spec else 30.0
    cap_key = spec.capability_key if spec else provider
    samples = provider_state.STORE.all_for(provider)
    # Enumerate every approved+capable agent so a newly-approved agent that
    # hasn't pushed yet still appears (with an empty sample) — mirrors
    # /api/agents/list-by-provider so the admin tab cross-references cleanly.
    agents_map = (agent_registry.load_agents().get("agents") or {})
    rows: list = []
    for aid, a in agents_map.items():
        if a.get("status") != "approved":
            continue
        if not (a.get("capabilities") or {}).get(cap_key):
            continue
        wrap = samples.get(aid) or {}
        last_seen = float(wrap.get("last_seen") or 0)
        rows.append({
            "agent_id": aid,
            "sample": wrap.get("sample") or {},
            "last_seen_epoch": last_seen,
            "age_s": round(now - last_seen, 1) if last_seen else None,
            "online": (now - last_seen) < threshold if last_seen else False,
        })
    return jsonify({"ok": True, "provider": provider, "agents": rows})


@app.route("/api/fleet/<provider>/aggregate", methods=["GET"])
def fleet_aggregate(provider: str):
    """Server-computed fleet rollup for one provider. Delegates to the
    provider's ProviderSpec.aggregator; returns 404 for unknown providers
    or providers without an aggregator wired."""
    spec = providers.get(provider)
    if spec is None:
        return jsonify({"ok": False, "error": f"unknown provider: {provider}"}), 404
    if spec.aggregator is None:
        return jsonify({"ok": False, "error": f"provider {provider} has no aggregator"}), 404
    try:
        rollup = spec.aggregator(provider_state.STORE.all_for(provider))
    except Exception as e:
        log.exception("fleet aggregate %s failed: %s", provider, e)
        return jsonify({"ok": False, "error": "aggregator raised"}), 500
    tp = rollup.get("throughput") if isinstance(rollup, dict) else None
    if isinstance(tp, dict):
        win = _rate_window_for(provider, _provider_hosts(provider))
        if win:
            tp["window"] = win
    return jsonify(rollup)


def _llama_state_sse(initial_frame, q, *, max_lifetime_s, keepalive_s=5.0,
                     is_shutting_down=lambda: False, on_finish=None):
    """Keepalive SSE generator: yield initial_frame, forward queue msgs, idle
    keepalives, and RETURN after max_lifetime_s; on_finish runs in finally."""
    deadline = time.monotonic() + max_lifetime_s
    try:
        yield initial_frame
        while not is_shutting_down() and time.monotonic() < deadline:
            try:
                msg = q.get(timeout=keepalive_s)
            except _queue.Empty:
                yield ': keepalive\n\n'
                continue
            if msg is None:  # shutdown sentinel
                break
            yield msg
    except GeneratorExit:
        pass
    finally:
        if on_finish is not None:
            on_finish()


@app.route("/api/llama-state/stream-info")
def stream_llama_state_info():
    """Session-gated handoff: mint an HMAC token + return the daemon SSE URL,
    or {enabled:false} when the daemon is off/down, the page is HTTPS (the
    plain-http daemon would be mixed-content), or no agent resolves — in which
    cases the browser uses the Cheroot /api/llama-state/stream path (#110)."""
    from urllib.parse import quote
    port = int(getattr(settings.manager, "stream_proxy_port", 5445) or 0)
    asked = flask_request.args.get("agent")
    aid = asked if asked and agent_registry.resolve_agent_by_id(asked) else _primary_llama_agent_id()
    if port <= 0 or not sse_daemon.is_running() or flask_request.is_secure or not aid:
        return jsonify({"enabled": False})
    ttl = int(getattr(settings.manager.security, "stream_token_ttl_s", 300) or 300)
    token = agent_registry.issue_handoff_token(aid, sse_daemon.PATH, ttl)
    open_connections.note_owner(token, auth.sign_in(), ttl)
    host = _request_host_no_port() or "127.0.0.1"
    url = f"http://{host}:{port}{sse_daemon.PATH}?agent={quote(aid)}&token={token}"
    return jsonify({"enabled": True, "url": url})


@app.route("/api/llama-state/stream")
def stream_llama_state():
    """SSE endpoint for llama state changes. Sends the current snapshot on
    connect, then one event per (state | model | agent_online) change,
    plus a keepalive every 25s so reverse proxies don't time the
    connection out. Optional ?agent= picks a specific agent's stream."""
    from flask import stream_with_context
    import queue as _queue

    aid = flask_request.args.get("agent") or _primary_llama_agent_id()

    # No resolvable agent — emit the initial 'unknown' snapshot and close.
    # The browser EventSource will auto-retry (~3s) and re-resolve the
    # primary on each reconnect, matching pre-PR1 "global subscribers"
    # liveness without leaking an unregistered queue.
    if not aid:
        initial = _build_llama_state_payload(aid)
        def generate_oneshot():
            yield f"data: {json.dumps(initial)}\n\n"
        return app.response_class(
            stream_with_context(generate_oneshot()),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # This stream is always-on per foreground tab and pins a worker for its
    # whole life. Over the stream cap, emit a one-shot snapshot and close so
    # the pill still shows current state (EventSource reconnects); no slot held.
    if not stream_pool.POOL.try_acquire():
        initial = _build_llama_state_payload(aid)
        def generate_capped():
            yield f"data: {json.dumps(initial)}\n\n"
        return app.response_class(
            stream_with_context(generate_capped()),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # Subscribe before snapshotting so no update lands in the gap between
    # reading the initial state and registering the queue.
    q: _queue.Queue = _queue.Queue(maxsize=32)
    provider_state.STORE.subscribe("llama", aid, q)
    try:
        initial = _build_llama_state_payload(aid)
        lifetime = float(getattr(settings.manager, "stream_max_lifetime_s", 120.0) or 120.0)
        resp = app.response_class(
            stream_with_context(_llama_state_sse(
                f"data: {json.dumps(initial)}\n\n", q,
                max_lifetime_s=lifetime,
                is_shutting_down=lambda: _shutting_down,
                on_finish=lambda: provider_state.STORE.unsubscribe("llama", aid, q),
            )),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    except Exception:
        # Give back the subscribe + pool slot so a build/construction error
        # doesn't leak either one.
        provider_state.STORE.unsubscribe("llama", aid, q)
        stream_pool.POOL.release()
        raise
    resp.call_on_close(stream_pool.POOL.release)
    return resp


@app.route("/api/remote/host-metrics/last", methods=["GET"])
def receive_remote_host_metrics_last():
    """Admin-gated peek at the most recent host-metrics push. Used by the
    smoke test + operators verifying the agent payload shape. Optional
    ?agent=<id> targets a specific agent; default = primary llama."""
    deny = _require_admin()
    if deny is not None:
        return deny
    aid = flask_request.args.get("agent") or _primary_llama_agent_id()
    wrap = provider_state.STORE.get("llama", aid) if aid else None
    m = (wrap or {}).get("sample") or {}
    seen = float((wrap or {}).get("last_seen") or 0.0)
    return jsonify({
        "ok": True,
        "metric": m,
        "last_seen_epoch": seen,
        "age_seconds": max(0.0, time.time() - seen) if seen else None,
        "agent_id": aid,
    })


@app.route("/api/remote/lmstudio", methods=["POST"])
def receive_lmstudio_metrics():
    """LMS agents POST LM Studio state here every 5 seconds."""
    tok = agent_registry.bearer_from_request()
    agent = agent_registry.agent_by_token(tok or "")
    if not agent:
        return jsonify({"ok": False, "error": "invalid token or not approved"}), 401
    data = _request_json_object()
    if data is None:
        return jsonify({"ok": False, "error": "payload must be a JSON object"}), 400
    refused = _refuse_unadvertised_provider(agent, "lms")
    if refused is not None:
        return refused
    _AGENT_PUSH_RATE.add(1)
    try:
        aid = agent["agent_id"]
        provider_state.STORE.put("lms", aid, data)
        # Per-agent online latch — log only on the False→True edge.
        if provider_state.STORE.mark_online("lms", aid):
            hw = (data.get("hardware") or {})
            log.info(f"LMS agent online — {hw.get('name','LM Studio host')} "
                     f"({hw.get('cpu','unknown CPU')}, {hw.get('ram','?')}) "
                     f"[agent {aid[:8]}@{agent.get('hostname','?')}]")
        # Drive the dynamic polling interval — fleet-aware: any LMS agent busy.
        set_lms_active(_any_lms_busy())
        return jsonify({"ok": True})
    except Exception as e:
        return _err_json("invalid request", 400, exc=e)


def _provider_metrics_payload(provider: str) -> dict:
    """Latest sample for the default (or ?agent=) agent of a provider,
    with agent_online/agent_age_s derived from the spec threshold."""
    aid = (flask_request.args.get("agent")
           or agent_registry.default_agent_id_for(provider))
    wrap = provider_state.STORE.get(provider, aid) if aid else None
    data = dict((wrap or {}).get("sample") or {})
    last_seen = float((wrap or {}).get("last_seen") or 0.0)
    age = time.time() - last_seen if last_seen else float("inf")
    spec = providers.get(provider)
    online = age < (spec.online_threshold_s if spec else 15.0)
    # Per-agent offline latch — log only on the True→False edge.
    if aid and not online and provider_state.STORE.mark_offline(provider, aid):
        label = spec.label if spec else provider
        log.warning(f"{label} agent offline — last seen {age:.0f}s ago "
                    f"[agent {aid[:8]}]")
    data["agent_online"] = online
    data["agent_age_s"]  = round(age, 1) if last_seen else None
    data["agent_id"]     = aid
    if _metrics_light():
        return data
    win = _rate_window_for(provider, [_agent_hostname(aid)]) if aid else None
    if win:
        data["throughput_window"] = win
    return data


def _metrics_light() -> bool:
    """?light=1: the header-pill poll wants the sample only, no rate window."""
    return (flask_request.args.get("light") or "") in ("1", "true")


@app.route("/api/lmstudio/metrics")
def get_lmstudio_metrics():
    """Latest LM Studio metrics for the primary (or ?agent=) LMS agent,
    plus gateway_tokens — the gateway's cumulative token counters for it."""
    data = _provider_metrics_payload("lms")
    aid = data.get("agent_id")
    if aid and not _metrics_light():
        data["gateway_tokens"] = (gateway_usage.counters().get(aid)
                                  or {"gen": 0, "prompt": 0})
        data["gateway_rates"] = gateway_usage.last_rates(aid)
        # LM Studio publishes no request/queue telemetry, so gateway-proxied
        # requests are the only in-flight signal that exists for it.
        data["gateway_inflight"] = gateway_usage.inflight(aid)
    return jsonify(data)


def _lms_agent_hosts() -> dict:
    """{agent_id: hostname} for approved LMS-capable agents (#502)."""
    try:
        agents = (agent_registry.load_agents() or {}).get("agents") or {}
        return {aid: a.get("hostname")
                for aid, a in agents.items()
                if a.get("status") == "approved" and a.get("hostname")
                and (a.get("capabilities") or {}).get("lms")}
    except Exception:
        return {}


# Latch so a failing push warns once, not once per 15s interval.
_gw_push_state = {"failed": False}


def _ae_metrics_batch(points: list, state: dict, label: str) -> None:
    """POST a metric batch to the alarm engine with the ingest token; logs each failure/recovery once."""
    if not _alarm_engine_url or not points:
        return
    # AE ingest routes accept only the ingest token — the session-level
    # bearer is the management token, which they reject with 401.
    headers = {}
    ingest_tok = (settings.alarm_engine.ingest_token or "").strip()
    if ingest_tok and ingest_tok != "REPLACE_ME":
        headers["Authorization"] = f"Bearer {ingest_tok}"
    r = _ae_session.post(
        f"{_alarm_engine_url.rstrip('/')}/api/alarm/metrics/batch",
        json={"metrics": points}, headers=headers, timeout=5,
    )
    if not r.ok and not state["failed"]:
        state["failed"] = True
        log.warning(f"{label} push failed: HTTP {r.status_code} — "
                    f"{label} metrics will be missing from the alarm engine")
    elif r.ok and state["failed"]:
        state["failed"] = False
        log.info(f"{label} push recovered")


def _push_gateway_usage_metrics(points: list) -> None:
    """POST a gateway-usage metric batch to the alarm engine (#502)."""
    _ae_metrics_batch(points, _gw_push_state, "gateway usage")


_bench_push_state = {"failed": False}


def _push_bench_metrics(points: list) -> None:
    """POST a benchmark-baseline metric batch to the alarm engine (#882)."""
    _ae_metrics_batch(points, _bench_push_state, "benchmark baseline")


def _ae_ingest_post(payload: dict):
    """POST one pre-formed alert to the alarm engine's generic ingest route; the response, or None."""
    if not _alarm_engine_url:
        return None
    headers = {}
    ingest_tok = (settings.alarm_engine.ingest_token or "").strip()
    if ingest_tok and ingest_tok != "REPLACE_ME":
        headers["Authorization"] = f"Bearer {ingest_tok}"
    try:
        r = _ae_session.post(f"{_alarm_engine_url.rstrip('/')}/api/alarm/ingest", json=payload, headers=headers, timeout=5)
    except requests.RequestException as e:
        log.warning(f"alarm ingest failed: {e}")
        return None
    if not r.ok:
        log.warning(f"alarm ingest failed: HTTP {r.status_code}")
    return r


def _ae_ingest_alert(payload: dict) -> bool:
    """True when the alert reached the alarm engine."""
    r = _ae_ingest_post(payload)
    return bool(r is not None and r.ok)


def _ae_ingest_alert_id(payload: dict) -> "str | None":
    """The alert id the ingest route created; None when the post failed or the alert was de-duplicated."""
    r = _ae_ingest_post(payload)
    if r is None or not r.ok:
        return None
    try:
        body = r.json()
    except ValueError:
        return None
    ids = (body or {}).get("alert_ids") if isinstance(body, dict) else None
    return (ids or [None])[0]


def _ae_alert_close(alert_id: str) -> bool:
    """Close one alert on the alarm engine; HTTP 200 and 409 both count as closed. Never raises."""
    if not _alarm_engine_url or not alert_id:
        return False
    try:
        r = _ae_session.post(f"{_alarm_engine_url.rstrip('/')}/api/alarm/alerts/"
                             f"{urllib.parse.quote(str(alert_id), safe='')}/close", timeout=5)
    except requests.RequestException as e:
        log.warning(f"alarm close failed: {e}")
        return False
    return r.status_code in (200, 409)


@app.route("/api/lmstudio/models")
def lmstudio_models():
    """Proxy /v1/models from LM Studio Mac."""
    return proxies.proxy_to_primary("lms", "GET", "/lms/models")


@app.route("/api/lmstudio/server/status")
def lmstudio_server_status():
    return proxies.proxy_to_primary("lms", "GET", "/lms/server/status")
@app.route("/api/lmstudio/server/start", methods=["POST"])
def lmstudio_server_start():
    return proxies.proxy_to_primary("lms", "POST", "/lms/server/start")
@app.route("/api/lmstudio/server/stop", methods=["POST"])
def lmstudio_server_stop():
    return proxies.proxy_to_primary("lms", "POST", "/lms/server/stop")
@app.route("/api/lmstudio/server/restart", methods=["POST"])
def lmstudio_server_restart():
    return proxies.proxy_to_primary("lms", "POST", "/lms/server/restart", timeout=60)
@app.route("/api/lmstudio/settings/save", methods=["POST"])
def lmstudio_settings_save():
    if auth.effective_role() != "admin":
        return jsonify({"ok": False, "error": "admin role required", "role_denied": True}), 403
    return proxies.proxy_to_primary("lms", "POST", "/lms/settings/save", json={})
@app.route("/api/lmstudio/server/log")
def lmstudio_server_log():
    """Return recent LM Studio server log lines from the primary LMS agent."""
    return proxies.proxy_to_primary("lms", "GET", "/lms/server/log")
@app.route("/api/lmstudio/load", methods=["POST"])
def lmstudio_load():
    data     = flask_request.get_json(force=True) or {}
    # model_id lets lms_model_pins steer the target agent (llama parity).
    forecast_wiring.count("model_loads")
    model_id = data.get("model")
    agent_id = _lms_agent_for(model_id)
    saved = lms_load_prefs.STORE.get(agent_id, model_id) if model_id else None
    if saved:
        # Saved load preferences fill in every key the caller left unset.
        data = dict(saved.get("config") or {}, **data)
    return proxies.proxy_to_primary("lms", "POST", "/lms/load", json=data, timeout=200, model_id=model_id,
                                    agent_id=agent_id or None)


# LM Studio model keys carry an @quant suffix (qwen3.5-9b@q6_k).
_LMS_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@/:\-]{0,199}$")


def _lms_agent_for(model_id: "str | None") -> str:
    """The LM Studio agent a model call resolves to: the picker, else the pin, else an approved agent
    that serves or lists the model, else the primary (#1118)."""
    aid = flask_request.args.get("agent")
    if aid:
        return str(aid)
    pinned = agent_registry.pinned_agent("lms", model_id) if model_id else None
    if pinned:
        return str(pinned.get("agent_id") or "")
    if model_id:
        agents = agent_registry.load_agents().get("agents") or {}
        for ids in (gateway._serving_agent_ids("lms", model_id), gateway._catalog_agent_ids("lms", model_id)):
            live = [a for a in sorted(ids) if (agents.get(a) or {}).get("status") == "approved"]
            if live:
                return live[0]
    return str(agent_registry.default_agent_id_for("lms") or "")


@app.route("/api/lmstudio/load-prefs", methods=["GET"])
def lmstudio_load_prefs_get():
    """Saved load preferences (tuned load options) for one model on the picked LM Studio agent, or every model."""
    model_id = (flask_request.args.get("model") or "").strip()
    agent_id = _lms_agent_for(model_id or None)
    if model_id:
        return jsonify({"ok": True, "agent_id": agent_id, "model": model_id,
                        "prefs": lms_load_prefs.STORE.get(agent_id, model_id)})
    return jsonify({"ok": True, "agent_id": agent_id, "models": lms_load_prefs.STORE.list_agent(agent_id)})


@app.route("/api/lmstudio/load-prefs", methods=["PUT"])
def lmstudio_load_prefs_put():
    body = flask_request.get_json(force=True) or {}
    model_id = str(body.get("model") or "").strip()
    if not model_id or not _LMS_MODEL_ID_RE.match(model_id):
        return jsonify({"ok": False, "error": "model required"}), 400
    cfg = body.get("config")
    if not isinstance(cfg, dict) or not cfg:
        return jsonify({"ok": False, "error": "config object required"}), 400
    clean, err = lms_load_prefs.clean_config(cfg)
    if err:
        return jsonify({"ok": False, "error": err}), 400
    agent_id = _lms_agent_for(model_id)
    if not agent_id:
        return jsonify({"ok": False, "error": "no LM Studio agent"}), 503
    rec = lms_load_prefs.STORE.put(agent_id, model_id, clean, note=str(body.get("note") or "")[:120])
    return jsonify({"ok": True, "agent_id": agent_id, "model": model_id, "prefs": rec})


@app.route("/api/lmstudio/load-prefs", methods=["DELETE"])
def lmstudio_load_prefs_delete():
    model_id = (flask_request.args.get("model") or "").strip()
    if not model_id:
        return jsonify({"ok": False, "error": "model required"}), 400
    agent_id = _lms_agent_for(model_id)
    return jsonify({"ok": True, "deleted": lms_load_prefs.STORE.delete(agent_id, model_id)})
def _valid_model_id(s) -> bool:
    return isinstance(s, str) and bool(_MODEL_ID_RE.match(s))

# HuggingFace repo IDs are "owner/repo-name" — owner and repo are alphanumeric + ._-
# This rejects strings starting with '-' that argparse would interpret as flags.
_HF_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,95}/[A-Za-z0-9][A-Za-z0-9._\-]{0,95}$")

def _valid_hf_repo(s) -> bool:
    return isinstance(s, str) and bool(_HF_REPO_RE.match(s))


@app.route("/api/lmstudio/unload", methods=["POST"])
def lmstudio_unload():
    data     = flask_request.get_json(force=True)
    forecast_wiring.count("model_unloads")
    model_id = (data or {}).get("model")
    return proxies.proxy_to_primary("lms", "POST", "/lms/unload", json=data, timeout=120,
                                    model_id=model_id, agent_id=_lms_agent_for(model_id) or None)


@app.route("/api/lmstudio/download", methods=["POST"])
def lmstudio_download():
    """Trigger an LM Studio model download via the primary LMS agent.
    Body: {"model": "<repo/name>"}. The agent forwards to its local LMS API."""
    data    = flask_request.get_json(force=True) or {}
    return proxies.proxy_to_primary("lms", "POST", "/lms/download", json=data, timeout=60)


@app.route("/api/vllm/metrics")
def get_vllm_metrics():
    """Return the latest vLLM sample for the default (or ?agent=) vLLM agent."""
    return jsonify(_provider_metrics_payload("vllm"))


@app.route("/api/vllm/models")
def vllm_models():
    return proxies.proxy_to_primary("vllm", "GET", "/vllm/models")
@app.route("/api/vllm/server/status")
def vllm_server_status():
    return proxies.proxy_to_primary("vllm", "GET", "/vllm/server/status")
@app.route("/api/vllm/server/start", methods=["POST"])
def vllm_server_start():
    return proxies.proxy_to_primary("vllm", "POST", "/vllm/server/start", timeout=autopilot.VLLM_CONTROL_TIMEOUT_S)
@app.route("/api/vllm/server/stop", methods=["POST"])
def vllm_server_stop():
    return proxies.proxy_to_primary("vllm", "POST", "/vllm/server/stop", timeout=autopilot.VLLM_CONTROL_TIMEOUT_S)
@app.route("/api/vllm/server/restart", methods=["POST"])
def vllm_server_restart():
    return proxies.proxy_to_primary("vllm", "POST", "/vllm/server/restart", timeout=autopilot.VLLM_CONTROL_TIMEOUT_S)
@app.route("/api/vllm/server/log")
def vllm_server_log():
    """Recent vLLM journal lines from the target vLLM agent."""
    return proxies.proxy_to_primary("vllm", "GET", "/vllm/log/tail")
@app.route("/api/vllm/log/stream")
def vllm_log_stream():
    return proxies.proxy_stream_to_primary("vllm", "/vllm/log/stream", read_timeout=30)
@app.route("/api/vllm/server/svcconfig", methods=["GET", "POST"])
def vllm_svcconfig():
    if flask_request.method == "POST":
        if auth.effective_role() != "admin":
            return jsonify({"ok": False, "error": "admin role required", "role_denied": True}), 403
        return proxies.proxy_to_primary("vllm", "POST", "/vllm/server/svcconfig",
                                        json=flask_request.get_json(), timeout=autopilot.VLLM_CONTROL_TIMEOUT_S)
    return proxies.proxy_to_primary("vllm", "GET", "/vllm/server/svcconfig")
@app.route("/api/vllm/settings/save", methods=["POST"])
def vllm_settings_save():
    if auth.effective_role() != "admin":
        return jsonify({"ok": False, "error": "admin role required", "role_denied": True}), 403
    return proxies.proxy_to_primary("vllm", "POST", "/vllm/settings/save", json={})
@app.route("/api/vllm/lora/load", methods=["POST"])
def vllm_lora_load():
    return proxies.proxy_to_primary("vllm", "POST", "/vllm/lora/load",
                                    json=flask_request.get_json(force=True), timeout=90)
@app.route("/api/vllm/lora/unload", methods=["POST"])
def vllm_lora_unload():
    return proxies.proxy_to_primary("vllm", "POST", "/vllm/lora/unload",
                                    json=flask_request.get_json(force=True), timeout=90)


# --- vLLM benchmark (vllm bench serve) — pure proxy, subprocess lives on the agent ---

@app.route("/api/vllm/bench/run", methods=["POST"])
def vllm_bench_run():
    body = flask_request.get_json(force=True) or {}
    return _tool_start("vllm", "benchmark", "/vllm/bench/run", "/vllm/bench/cancel", body)


@app.route("/api/vllm/bench/stream")
def vllm_bench_stream():
    return proxies.proxy_stream_to_primary("vllm", "/vllm/bench/stream", long_running=True)


@app.route("/api/vllm/bench/cancel", methods=["POST"])
def vllm_bench_cancel():
    return proxies.proxy_to_primary("vllm", "POST", "/vllm/bench/cancel", timeout=10)


LAYOUT_FILE = DATA_DIR / "layout.json"
# Per-user layout documents; the shared LAYOUT_FILE serves bypass sessions
# and seeds a user's first sign-in.
LAYOUTS_DIR = DATA_DIR / "layouts"
_LAYOUT_USER_RE = re.compile(rf"^{manager_users.USERNAME_PATTERN}$")


def _layout_user() -> "str | None":
    """Username owning the request's layout; None for bypass / anonymous requests."""
    if _flask_session.get("auth_ok") is not True:
        return None
    u = (_flask_session.get("user") or "").strip()
    return u if _LAYOUT_USER_RE.match(u) else None


def _layout_path(user: "str | None") -> Path:
    return (LAYOUTS_DIR / f"{user}.json") if user else LAYOUT_FILE


def load_layout(user: "str | None" = None) -> dict:
    p = _layout_path(user)
    if user and not p.is_file():
        p = LAYOUT_FILE
    try:
        return json.loads(p.read_text())
    except Exception:
        return {}

_LAYOUT_MAX_BYTES = 262_144


def save_layout(data: dict, user: "str | None" = None):
    """Persist the dashboard layout; rejects non-object or oversized payloads."""
    if not isinstance(data, dict):
        raise ValueError("layout must be a JSON object")
    encoded = json.dumps(data)
    if len(encoded) > _LAYOUT_MAX_BYTES:
        raise ValueError(f"layout exceeds {_LAYOUT_MAX_BYTES} bytes")
    p = _layout_path(user)
    p.parent.mkdir(parents=True, exist_ok=True)
    write_durable(p, encoded)


def delete_user_layout(username: str) -> None:
    """Remove a deleted user's layout document, if any."""
    u = (username or "").strip()
    if not _LAYOUT_USER_RE.match(u):
        return
    try:
        (LAYOUTS_DIR / f"{u}.json").unlink(missing_ok=True)
    except OSError as e:
        log.warning("could not remove layout for %s: %s", u, e)

# Theme names retired from the frontend map forward on read.
_LEGACY_THEMES = {"classic": "dark"}

@app.route("/api/layout", methods=["GET"])
def get_layout():
    data = load_layout(_layout_user())
    if isinstance(data, dict) and data.get("theme") in _LEGACY_THEMES:
        data["theme"] = _LEGACY_THEMES[data["theme"]]
    return jsonify(data)

@app.route("/api/layout", methods=["POST"])
def set_layout():
    try:
        data = flask_request.get_json(force=True)
        save_layout(data, _layout_user())
        return jsonify({"ok": True})
    except Exception as e:
        return _err_json("invalid request", 400, exc=e)


# ── Model aliases ───────────────────────────────────────────────────────────
# Maps llama.cpp model IDs → operator-friendly display names. UI-only —
# llama-server never sees them, so they live on the manager (not in
# config.ini, where the `alias` key collides with --alias and changes the
# OpenAI-compat model name reported by /v1/models).
ALIASES_FILE = DATA_DIR / "model_aliases.json"
# Re-entrant: held across a whole load-edit-save.
_aliases_lock = threading.RLock()


def load_aliases() -> dict:
    try:
        with _aliases_lock:
            return read_object(ALIASES_FILE, log)
    except OSError as e:
        log.warning("%s unreadable: %s", ALIASES_FILE.name, e)
        return {}


def save_aliases(data: dict) -> None:
    with _aliases_lock:
        keep_damaged(ALIASES_FILE, log)
        write_durable(ALIASES_FILE, json.dumps(data, indent=2))


@app.route("/api/llm/aliases", methods=["GET"])
def llm_aliases_get():
    return jsonify(load_aliases())


_ALIAS_FORBIDDEN_RE = re.compile(r"[\x00-\x1f\x7f<>]")
_MODEL_ID_RE        = re.compile(r"[^A-Za-z0-9._@/:-]")


def _sanitize_alias(s: str) -> str:
    return _ALIAS_FORBIDDEN_RE.sub("", str(s or "")).strip()[:80]


def _sanitize_model_id(s: str) -> str:
    return _MODEL_ID_RE.sub("", str(s or "").strip())[:200]


@app.route("/api/llm/aliases", methods=["POST"])
def llm_aliases_set():
    body = flask_request.get_json(force=True) or {}
    model_id = _sanitize_model_id(body.get("model_id") or "")
    alias    = _sanitize_alias(body.get("alias") or "")
    new_id   = _sanitize_model_id(body.get("new_model_id") or "")
    if not model_id:
        return jsonify({"ok": False, "error": "model_id required"}), 400
    with _aliases_lock:
        data = load_aliases()
        # Rename path: move alias from model_id → new_model_id, then drop old key.
        if new_id and new_id != model_id:
            prev = data.pop(model_id, None)
            if alias:
                data[new_id] = alias
            elif prev:
                data[new_id] = prev
        elif alias:
            data[model_id] = alias
        else:
            data.pop(model_id, None)
        save_aliases(data)
    return jsonify({"ok": True, "aliases": data})


@app.route("/api/llm/aliases/<path:model_id>", methods=["DELETE"])
def llm_aliases_delete(model_id: str):
    with _aliases_lock:
        data = load_aliases()
        data.pop(model_id, None)
        save_aliases(data)
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Agent registry — most of this surface (load/save, by_token/bearer, the
# /api/agents/* routes, heartbeat ack assembly, TLS bundle issuance, primary-
# agent resolution, the round-robin pool, the liveness watcher) lives in the
# dedicated `agent_registry` module. It's wired up further down via
# agent_registry.set_deps(...) + agent_registry.register_routes(app), once
# all the dep callables (manager_secret, request_host_no_port, etc.) are
# defined. What stays here: the admin-CIDR allowlist + the small
# `_require_admin` gate, both consumed by agent_registry routes via set_deps.
# ---------------------------------------------------------------------------
_AGENT_ADMIN_ALLOW = (
    [s.strip() for s in os.environ["AGENT_ADMIN_ALLOW"].split(",") if s.strip()]
    if os.environ.get("AGENT_ADMIN_ALLOW")
    else list(settings.manager.security.admin_cidrs)
)


def _admin_ip_allowed(remote_addr: str) -> bool:
    import ipaddress
    try:
        ip = ipaddress.ip_address(remote_addr)
    except ValueError:
        return False
    # A dual-stack listener (or upstream) can present a v4 client as an
    # IPv4-mapped IPv6 address (::ffff:192.168.1.5), which would NOT match a
    # plain-v4 CIDR like 192.168.1.0/24. Normalize it back to the v4 form so
    # trusted_cidr works regardless of how the socket surfaced the peer.
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    for entry in _AGENT_ADMIN_ALLOW:
        try:
            if "/" in entry:
                if ip in ipaddress.ip_network(entry, strict=False):
                    return True
            else:
                if ip == ipaddress.ip_address(entry):
                    return True
        except ValueError:
            continue
    return False


def _require_admin():
    if not _admin_ip_allowed(flask_request.remote_addr or ""):
        log.warning("admin route rejected for %s", flask_request.remote_addr)
        return jsonify({"ok": False, "error": "admin gate: IP not allowed"}), 403
    # Fail closed: resolve the role authoritatively (gate value, else session/
    # bypass); a roleless agent/anon context on an admin IP is denied, not admitted.
    if auth.effective_role() != "admin":
        log.warning("admin route role-denied for %s", flask_request.remote_addr)
        return jsonify({"ok": False, "error": "admin role required", "role_denied": True}), 403
    g.admin_required = True
    return None


def _err_json(message, status, *, exc=None, detail=None, **extra):
    """Generic error response that never leaks exception/traceback text to the
    client; logs the detail (request path + exception/detail) server-side."""
    if exc is not None:
        log.warning("%s [%s]: %s: %s", flask_request.path, message,
                    type(exc).__name__, exc)
    elif detail is not None:
        log.warning("%s [%s]: %s", flask_request.path, message, detail)
    else:
        log.warning("%s: %s", flask_request.path, message)
    return jsonify({"ok": False, "error": message, **extra}), status


import agent_registry  # type: ignore[import-not-found]  # sibling module; script dir is on sys.path


# ---------------------------------------------------------------------------
# Admin action audit log (#217, #794): after_request hook over the routes below;
# rows carry event, auth kind and a detail JSON; purged by age, row cap as backstop.
# ---------------------------------------------------------------------------

_AUDIT_MAX_ROWS = 100000
_AUDIT_PRUNE_EVERY = 200
_AUDIT_PURGE_INTERVAL_S = 86400
_AUDIT_DETAIL_MAX = 2048

# Runtime copy of [manager.audit]; refreshed by _audit_reload_config() (hot).
_AUDIT_CFG: dict = {"retention_days": 60, "page_size": 25, "save_automated": False,
                    "automated_actors": [], "disabled": set()}
_AUDIT_PURGE_STATE: dict = {"ts": None, "removed": 0}

# Event catalog (Admin → Audit Log → settings). Keys land in disabled_events.
AUDIT_EVENT_GROUPS: list[dict] = [
    {"key": "agent", "title": "Agents", "events": [
        {"key": "agent.lifecycle", "label": "Approve / disable / delete", "default_on": True},
        {"key": "agent.control", "label": "Restart / self-update / redeploy / hold", "default_on": True},
        {"key": "agent.config", "label": "Config file edits", "default_on": True},
        {"key": "agent.roles", "label": "Primary / pool / host role", "default_on": True},
        {"key": "agent.collection", "label": "Pause / resume collection", "default_on": True},
        {"key": "agent.tls", "label": "Push CA · cert bundle", "default_on": True}]},
    {"key": "user", "title": "Users & access", "events": [
        {"key": "user.manage", "label": "Create / modify / delete / unlock", "default_on": True},
        {"key": "auth.mode", "label": "Login mode change", "default_on": True},
        {"key": "account.password", "label": "Own password change", "default_on": True},
        {"key": "auth.login", "label": "Login success / failure", "default_on": True},
        {"key": "auth.logout", "label": "Logout", "default_on": False}]},
    {"key": "config", "title": "Configuration", "events": [
        {"key": "config.settings", "label": "Manager settings", "default_on": True},
        {"key": "config.server", "label": "Server config · poll interval", "default_on": True},
        {"key": "config.pins", "label": "Model pins", "default_on": True},
        {"key": "backup", "label": "Backup export / import", "default_on": True},
        {"key": "config.layout", "label": "Dashboard layout", "default_on": False},
        {"key": "admin.other", "label": "Other admin actions", "default_on": True, "hidden": True}]},
    {"key": "model", "title": "Models & routing", "events": [
        {"key": "llama.model", "label": "llama load / unload", "default_on": True},
        {"key": "lms.model", "label": "LM Studio load / unload", "default_on": True},
        {"key": "vllm.server", "label": "vLLM start / stop / LoRA", "default_on": True},
        {"key": "llama.server", "label": "llama server stop / start / wake", "default_on": True},
        {"key": "model.config", "label": "Model config · profiles · aliases", "default_on": True},
        {"key": "model.downloads", "label": "Downloads · cache prune", "default_on": False}]},
    {"key": "service", "title": "Services", "events": [
        {"key": "service.restart", "label": "Service restart", "default_on": True},
        {"key": "alarm.actions", "label": "Alarm acknowledge · rules", "default_on": True},
        {"key": "security.flood", "label": "Request floods · refused requests without a login", "default_on": True}]},
    {"key": "auto", "title": "Autopilot", "events": [
        {"key": "autopilot.toggle", "label": "Enable / disable", "default_on": True},
        {"key": "autopilot.proposal", "label": "Proposal apply / dismiss", "default_on": True},
        {"key": "autopilot.executor", "label": "Executor actions (load, wake…)", "default_on": True}]},
    {"key": "tool", "title": "Tools & terminal", "events": [
        {"key": "terminal.open", "label": "Terminal session opened", "default_on": True},
        {"key": "reportcard", "label": "Report card run / delete", "default_on": True},
        {"key": "tools.run", "label": "Benchmark / autotune run", "default_on": False}]},
    {"key": "tower", "title": "Tower", "events": [
        {"key": "tower.config", "label": "Model pin / thread delete", "default_on": True},
        {"key": "tower.action", "label": "Action approved / denied / playbook applied", "default_on": True},
        {"key": "tower.violation", "label": "Rule-bypass attempt", "default_on": True}]},
    {"key": "forecast", "title": "Forecast", "events": [
        {"key": "forecast.run", "label": "Forecast run", "default_on": True},
        {"key": "forecast.dismiss", "label": "Forecast finding dismissed", "default_on": True}]},
    {"key": "jobs", "title": "Jobs", "events": [
        {"key": "jobs", "label": "Job submitted / cancelled / failed", "default_on": True}]},
]
_AUDIT_EVENT_GROUP = {ev["key"]: g["key"] for g in AUDIT_EVENT_GROUPS for ev in g["events"]}

# Plain-English label per action (templated actions resolve by prefix).
_AUDIT_LABELS: dict[str, str] = {
    "agent.approve": "Approved an agent", "agent.disable": "Disabled an agent",
    "agent.delete": "Deleted an agent", "agent.restart": "Restarted an agent",
    "agent.self-update": "Pushed the agent update", "agent.update-all": "Started Update all agents",
    "agent.config-file": "Edited an agent config file",
    "agent.gpu-device": "Changed which GPU an agent monitors",
    "agent.role-primary": "Changed the primary provider host",
    "agent.host-role": "Changed the manager host role",
    "agent.global-config": "Changed agent auth settings", "agent.push-ca": "Pushed the CA bundle to agents",
    "agent.collection": "Paused or resumed collection",
    "agent.hold": "Put a host on hold", "agent.hold-clear": "Took a host off hold",
    "agent.enrollment-secret": "Changed the agent enrollment secret",
    "security.flood": "Request flood on the open routes",
    "security.refused": "Refused requests without a login",
    "llama.mode-switch": "Switched llama-server to multi-model mode",
    "llama.settings-save": "Saved the detected llama-server settings",
    "lms.settings-save": "Saved the detected LM Studio settings",
    "service.restart": "Restarted a service", "auth.mode-change": "Changed the login mode",
    "auth.login": "Signed in", "auth.logout": "Signed out",
    "account.password": "Changed own password",
    "user.create": "Created a dashboard user", "user.modify": "Changed a user account",
    "user.delete": "Deleted a user", "user.unlock": "Unlocked a user",
    "backup.export": "Exported an encrypted archive", "backup.import-apply": "Imported an archive",
    "backup.run": "Ran a backup now", "backup.download": "Downloaded a retained archive",
    "config.gateway": "Turned the inference gateway on/off",
    "config.telemetry": "Changed report settings",
    "config.telemetry-send": "Sent a diagnostic report now",
    "config.settings": "Saved manager settings", "config.svcconfig": "Changed the llama-server config", "llama.build-switch": "Switched the active llama.cpp build",
    "config.interval": "Changed the poll interval", "config.layout": "Saved the dashboard layout",
    "llama.load": "Loaded a llama.cpp model", "llama.unload": "Unloaded a llama.cpp model",
    "lms.load": "Loaded an LM Studio model", "lms.unload": "Unloaded an LM Studio model",
    "lms.download": "Started an LM Studio download",
    "llama.server.stop": "Stopped the llama server", "llama.server.start": "Started the llama server",
    "llama.server.restart": "Restarted the llama server", "llama.server.wake": "Woke the llama server",
    "vllm.server.start": "Started the vLLM server", "vllm.server.stop": "Stopped the vLLM server",
    "vllm.server.restart": "Restarted the vLLM server", "vllm.svcconfig": "Changed the vLLM server config",
    "vllm.settings-save": "Saved the detected vLLM settings",
    "vllm.lora.load": "Loaded a vLLM LoRA adapter", "vllm.lora.unload": "Unloaded a vLLM LoRA adapter",
    "model.config.save": "Saved a model config", "model.config.delete": "Removed a model config",
    "model.profile.save": "Saved a model profile", "model.profile.activate": "Activated a model profile",
    "model.profile.rename": "Renamed a model profile", "model.profile.delete": "Deleted a model profile",
    "model.alias.save": "Saved a model alias", "model.alias.delete": "Deleted a model alias",
    "model.stores.clean": "Removed leftover model profiles / names",
    "model.download": "Started a model download", "model.download-cancel": "Cancelled a download",
    "model.build": "Started a llama.cpp build", "model.cache-prune": "Pruned the model cache",
    "model.cache-rm": "Removed a cached model",
    "tools.autotune": "Started an autotune run", "tools.vllm-bench": "Started a vLLM benchmark",
    "lms.load-prefs.save": "Saved LM Studio load preferences", "lms.load-prefs.delete": "Removed LM Studio load preferences",
    "autotune.batch": "Started an overnight autotune batch",
    "autotune.batch-cancel": "Cancelled an overnight autotune batch",
    "autopilot.toggle": "Turned autopilot on or off",
    "autopilot.proposal-apply": "Applied an autopilot proposal",
    "autopilot.proposal-dismiss": "Dismissed an autopilot proposal",
    "autopilot:load": "Autopilot loaded a model", "autopilot:unload": "Autopilot unloaded a model",
    "autopilot:wake": "Autopilot woke a host", "autopilot:sleep": "Autopilot put a host to sleep",
    "autopilot:scale_up": "Autopilot added a replica", "autopilot:scale_down": "Autopilot removed a replica",
    "autopilot:download": "Autopilot started a download",
    "terminal.open": "Opened a terminal session",
    "reportcard.run": "Started a report card run", "reportcard.delete-model": "Deleted report card results",
    "reportcard.cancel": "Cancelled a report card run", "reportcard.clear-history": "Cleared report card history",
    "reportcard.attach-live": "Attached a live benchmark run to a report card",
    "benchmark.recheck": "Re-checked a pinned benchmark baseline",
    "alarm.close": "Closed an alert", "alarm.ignore": "Ignored an alert", "alarm.ack": "Acknowledged an alert",
    "alarm.acknowledge": "Acknowledged an alert", "alarm.close-all": "Closed all alerts",
    "alarm.ignore-all": "Ignored all alerts", "alarm.bulk": "Bulk alert action",
    "alarm.delete": "Deleted an alert", "alarm.rule": "Changed an alarm rule",
    "tower.model": "Pinned the Tower model", "tower.check": "Ran the Tower model check",
    "tower.thread.delete": "Deleted a Tower thread",
    "tower.thread.rename": "Renamed a Tower thread",
    "tower.action.approve": "Approved a Tower action", "tower.action.deny": "Denied a Tower action",
    "tower.action.answer": "Answered a Tower question",
    "tower.timer.schedule": "Scheduled a Tower timer", "tower.timer.cancel": "Cancelled a Tower timer",
    "tower.timer.complete": "Tower timer reported", "tower.timer.failed": "Tower timer failed",
    "tower.playbook.apply": "Applied a Tower playbook", "tower.playbook.auto": "Tower applied a safe playbook",
    "tower.violation": "Tower rule-bypass attempt",
    "forecast.run": "Forecast run", "forecast.dismiss": "Dismissed a forecast finding",
    "jobs.submit": "Submitted a job", "jobs.cancel": "Cancelled a job", "jobs.failed": "A job failed",
    "jobs.ack": "Acknowledged a failed job",
}

# (method-or-None, path regex, action, event). Groups: t = target, v = verb
# substituted into the action template.
_AUDIT_ROUTES: list[tuple] = [
    ("POST",   re.compile(r"^/api/agents/(?P<t>[^/]+)/approve$"),      "agent.approve",      "agent.lifecycle"),
    ("POST",   re.compile(r"^/api/agents/(?P<t>[^/]+)/disable$"),      "agent.disable",      "agent.lifecycle"),
    ("DELETE", re.compile(r"^/api/agents/(?P<t>[^/]+)$"),              "agent.delete",       "agent.lifecycle"),
    ("POST",   re.compile(r"^/api/agents/(?P<t>[^/]+)/role-primary$"), "agent.role-primary", "agent.roles"),
    ("POST",   re.compile(r"^/api/agents/(?P<t>[^/]+)/host-role$"),    "agent.host-role",    "agent.roles"),
    ("POST",   re.compile(r"^/api/agents/global$"),                    "agent.global-config", "agent.roles"),
    ("POST",   re.compile(r"^/api/agents/enrollment-secret$"),         "agent.enrollment-secret", "agent.lifecycle"),
    ("POST",   re.compile(r"^/api/agents/(?P<t>[^/]+)/restart$"),      "agent.restart",      "agent.control"),
    ("POST",   re.compile(r"^/api/agents/(?P<t>[^/]+)/self-update$"),  "agent.self-update",  "agent.control"),
    ("POST",   re.compile(r"^/api/agents/update-all$"),                "agent.update-all",   "agent.control"),
    ("PUT",    re.compile(r"^/api/agents/(?P<t>[^/]+)/config-file$"),  "agent.config-file",  "agent.config"),
    ("POST",   re.compile(r"^/api/agents/(?P<t>[^/]+)/gpu-device$"),   "agent.gpu-device",   "agent.config"),
    ("POST",   re.compile(r"^/api/agents/(?P<t>[^/]+)/collection$"),   "agent.collection",   "agent.collection"),
    ("POST",   re.compile(r"^/api/agents/(?P<t>[^/]+)/hold$"),         "agent.hold",         "agent.control"),
    ("DELETE", re.compile(r"^/api/agents/(?P<t>[^/]+)/hold$"),         "agent.hold-clear",   "agent.control"),
    ("POST",   re.compile(r"^/api/admin/push-ca-to-agents$"),          "agent.push-ca",      "agent.tls"),
    ("POST",   re.compile(r"^/api/admin/service/(?P<t>[^/]+)/restart$"), "service.restart",  "service.restart"),
    ("POST",   re.compile(r"^/api/admin/auth$"),                       "auth.mode-change",   "auth.mode"),
    ("POST",   re.compile(r"^/login$"),                                "auth.login",         "auth.login"),
    (None,     re.compile(r"^/logout$"),                               "auth.logout",        "auth.logout"),
    ("POST",   re.compile(r"^/api/account/password$"),                 "account.password",   "account.password"),
    ("POST",   re.compile(r"^/api/admin/users$"),                      "user.create",        "user.manage"),
    ("PATCH",  re.compile(r"^/api/admin/users/(?P<t>[^/]+)$"),         "user.modify",        "user.manage"),
    ("DELETE", re.compile(r"^/api/admin/users/(?P<t>[^/]+)$"),         "user.delete",        "user.manage"),
    ("POST",   re.compile(r"^/api/admin/users/(?P<t>[^/]+)/unlock$"),  "user.unlock",        "user.manage"),
    ("POST",   re.compile(r"^/api/admin/export/manager$"),             "backup.export",      "backup"),
    ("POST",   re.compile(r"^/api/admin/import/manager/apply$"),       "backup.import-apply", "backup"),
    ("PUT",    re.compile(r"^/api/admin/settings$"),                   "config.settings",    "config.settings"),
    ("PUT",    re.compile(r"^/api/admin/gateway$"),                    "config.gateway",     "config.settings"),
    ("PUT",    re.compile(r"^/api/admin/telemetry$"),                  "config.telemetry",   "config.settings"),
    ("POST",   re.compile(r"^/api/admin/telemetry/send$"),             "config.telemetry-send", "config.settings"),
    ("POST",   re.compile(r"^/api/admin/backup-now$"),                 "backup.run",         "backup"),
    ("GET",    re.compile(r"^/api/admin/backup-archive/(?P<t>.+)$"),   "backup.download",    "backup"),
    ("POST",   re.compile(r"^/api/llm/server/svcconfig$"),             "config.svcconfig",   "config.server"),
    ("POST",   re.compile(r"^/api/llm/builds/activate$"),             "llama.build-switch", "config.server"),
    ("POST",   re.compile(r"^/api/config/interval$"),                  "config.interval",    "config.server"),
    ("POST",   re.compile(r"^/api/layout$"),                           "config.layout",      "config.layout"),
    ("POST",   re.compile(r"^/api/llm/mode$"),                         "llama.mode-switch",  "config.server"),
    ("POST",   re.compile(r"^/api/llm/settings/save$"),                "llama.settings-save", "config.server"),
    ("POST",   re.compile(r"^/api/lmstudio/settings/save$"),           "lms.settings-save",  "config.server"),
    ("POST",   re.compile(r"^/api/llm/load$"),                         "llama.load",         "llama.model"),
    ("POST",   re.compile(r"^/api/llm/unload$"),                       "llama.unload",       "llama.model"),
    ("POST",   re.compile(r"^/api/lmstudio/load$"),                    "lms.load",           "lms.model"),
    ("PUT",    re.compile(r"^/api/lmstudio/load-prefs$"),              "lms.load-prefs.save", "lms.model"),
    ("DELETE", re.compile(r"^/api/lmstudio/load-prefs$"),              "lms.load-prefs.delete", "lms.model"),
    ("POST",   re.compile(r"^/api/lmstudio/unload$"),                  "lms.unload",         "lms.model"),
    ("POST",   re.compile(r"^/api/lmstudio/download$"),                "lms.download",       "model.downloads"),
    ("POST",   re.compile(r"^/api/llm/server/(?P<v>stop|start|restart|wake)$"), "llama.server.{v}", "llama.server"),
    ("POST",   re.compile(r"^/api/llm/config$"),                       "model.config.save",  "model.config"),
    ("DELETE", re.compile(r"^/api/llm/config/(?P<t>.+)$"),             "model.config.delete", "model.config"),
    ("POST",   re.compile(r"^/api/llm/profiles/(?P<t>.+)/(?P<v>save|activate|rename|delete)$"), "model.profile.{v}", "model.config"),
    ("POST",   re.compile(r"^/api/llm/aliases$"),                      "model.alias.save",   "model.config"),
    ("POST",   re.compile(r"^/api/admin/stores/clean$"),               "model.stores.clean", "model.config"),
    ("DELETE", re.compile(r"^/api/llm/aliases/(?P<t>.+)$"),            "model.alias.delete", "model.config"),
    ("POST",   re.compile(r"^/api/llm/download/cancel$"),              "model.download-cancel", "model.downloads"),
    ("POST",   re.compile(r"^/api/llm/(?P<v>download|build)$"),        "model.{v}",          "model.downloads"),
    ("POST",   re.compile(r"^/api/llm/cache/(?P<v>prune|rm)$"),        "model.cache-{v}",    "model.downloads"),
    ("POST",   re.compile(r"^/api/llm/autotune/run$"),                 "tools.autotune",     "tools.run"),
    ("POST",   re.compile(r"^/api/llm/autotune/batch$"),               "autotune.batch",     "tools.run"),
    ("POST",   re.compile(r"^/api/llm/autotune/batch/[^/]+/cancel$"),  "autotune.batch-cancel", "tools.run"),
    ("POST",   re.compile(r"^/api/vllm/bench/run$"),                   "tools.vllm-bench",   "tools.run"),
    ("POST",   re.compile(r"^/api/benchmark/live/baselines/recheck$"), "benchmark.recheck",  "tools.run"),
    ("POST",   re.compile(r"^/api/vllm/server/(?P<v>start|stop|restart)$"), "vllm.server.{v}", "vllm.server"),
    ("POST",   re.compile(r"^/api/vllm/server/svcconfig$"),            "vllm.svcconfig",     "vllm.server"),
    ("POST",   re.compile(r"^/api/vllm/settings/save$"),               "vllm.settings-save", "config.server"),
    ("POST",   re.compile(r"^/api/vllm/lora/(?P<v>load|unload)$"),     "vllm.lora.{v}",      "vllm.server"),
    ("PUT",    re.compile(r"^/api/autopilot$"),                        "autopilot.toggle",   "autopilot.toggle"),
    ("POST",   re.compile(r"^/api/autopilot/proposals/(?P<t>[^/]+)/(?P<v>apply|dismiss)$"), "autopilot.proposal-{v}", "autopilot.proposal"),
    ("POST",   re.compile(r"^/api/(?:lms/|vllm/)?terminal/create$"),   "terminal.open",      "terminal.open"),
    ("POST",   re.compile(r"^/api/reportcard/(?P<v>run|delete-model|attach-live)$"), "reportcard.{v}",   "reportcard"),
    ("POST",   re.compile(r"^/api/reportcard/cancel/(?P<t>[^/]+)$"),   "reportcard.cancel",  "reportcard"),
    ("DELETE", re.compile(r"^/api/reportcard/history$"),               "reportcard.clear-history", "reportcard"),
    ("POST",   re.compile(r"^/api/alarm/alerts/(?P<t>[^/]+)/(?P<v>close|ignore|ack|acknowledge)$"), "alarm.{v}", "alarm.actions"),
    ("POST",   re.compile(r"^/api/alarm/alerts/(?P<v>close-all|ignore-all|bulk)$"), "alarm.{v}", "alarm.actions"),
    ("DELETE", re.compile(r"^/api/alarm/alerts/(?P<t>[^/]+)$"),        "alarm.delete",       "alarm.actions"),
    (None,     re.compile(r"^/api/alarm/(?:admin/)?rules(?:/(?P<t>[^/]+))?$"), "alarm.rule",  "alarm.actions"),
    ("PUT",    re.compile(r"^/api/tower/model$"),                      "tower.model",        "tower.config"),
    ("POST",   re.compile(r"^/api/tower/check$"),                      "tower.check",        "tower.config"),
    ("DELETE", re.compile(r"^/api/tower/threads/(?P<t>[^/]+)$"),       "tower.thread.delete", "tower.config"),
    ("PATCH",  re.compile(r"^/api/tower/threads/(?P<t>[^/]+)$"),       "tower.thread.rename", "tower.config"),
    ("POST",   re.compile(r"^/api/tower/actions/(?P<t>[^/]+)/(?P<d>approve|deny|answer)$"), "tower.action.{d}", "tower.action"),
    ("POST",   re.compile(r"^/api/tower/insights/(?P<t>[^/]+)/apply$"), "tower.playbook.apply", "tower.action"),
    ("POST",   re.compile(r"^/api/tower/timers/(?P<t>[^/]+)/cancel$"), "tower.timer.cancel", "tower.action"),
    ("POST",   re.compile(r"^/api/jobs$"),                              "jobs.submit",        "jobs"),
    ("POST",   re.compile(r"^/api/jobs/(?P<t>[^/]+)/cancel$"),          "jobs.cancel",        "jobs"),
    ("POST",   re.compile(r"^/api/jobs/(?P<t>[^/]+)/ack$"),             "jobs.ack",           "jobs"),
]

# Actions whose target is the model id in the JSON body, not in the path.
_AUDIT_BODY_TARGET_ACTIONS = {"llama.load", "llama.unload", "lms.load", "lms.unload",
                              "lms.download", "model.download", "vllm.lora.load",
                              "vllm.lora.unload", "model.config.save", "model.alias.save",
                              "user.create"}

# Per-provider pool/pins audit entries (llama labels unchanged).
_AUDIT_ROUTES += [
    ("POST", re.compile(rf"^/api/agents/(?P<t>[^/]+)/{re.escape(_p)}-pool$"),
     f"agent.{_p}-pool", "agent.roles")
    for _p in providers.pool_provider_names()
]
_AUDIT_ROUTES += [
    ("POST", re.compile(rf"^/api/admin/{re.escape(_p)}-pins$"), f"config.{_p}-pins", "config.pins")
    for _p in providers.names()
    if getattr(providers.get(_p), "pin_dict_key", None)
]

# Extra GET paths that get an audit row; /logout is special-cased separately
# in _audit_after_request.
_AUDIT_GET_PATHS = ("/api/admin/backup-archive/",)

_AUDIT_PATH_PREFIXES = ("/api/admin/", "/api/agents/", "/api/llm/", "/api/lmstudio/",
                        "/api/config/", "/api/vllm/", "/api/autopilot", "/api/terminal/",
                        "/api/lms/terminal/", "/api/reportcard/", "/api/alarm/",
                        "/api/account/", "/api/layout", "/login", "/logout",
                        "/api/benchmark/live/baselines", "/api/tower/", "/api/jobs")

_AUDIT_DETAIL_BODY_KEYS = ("model", "model_id", "agent", "agent_id", "kind", "set", "enabled",
                           "context_length", "n_gpu_layers", "role", "mode", "provider",
                           "action", "entry", "name", "profile", "alias", "unit", "minutes", "reason")


_AUDIT_DEFAULT_OFF = {ev["key"] for g in AUDIT_EVENT_GROUPS for ev in g["events"] if not ev["default_on"]}


def _audit_reload_config() -> None:
    """Refresh _AUDIT_CFG from the on-disk config (hot; no restart)."""
    try:
        a = settings_catalog._snapshot().manager.audit
        raw = (settings_catalog.file_catalog_values() or {}).get(
            "manager.audit.disabled_events", settings_catalog._MISSING)
        disabled = set(_AUDIT_DEFAULT_OFF) if raw is settings_catalog._MISSING \
            else set(getattr(a, "disabled_events", []) or [])
        actors = (n for x in (getattr(a, "automated_actors", None) or [])
                  for n in re.split(r"[\s,;]+", str(x)))
        _AUDIT_CFG.update({
            "retention_days": max(0, int(a.retention_days)),
            "page_size": max(10, int(a.page_size)),
            "save_automated": bool(a.save_automated),
            "automated_actors": [x for x in actors if x],
            "disabled": disabled,
        })
    except Exception as e:
        log.warning("audit config reload failed (runtime keeps previous values): %s", e)


_AUDIT_EVENT_BY_ACTION: dict[str, str] = {"tower.violation": "tower.violation", "tower.playbook.auto": "tower.action",
                                          "jobs.failed": "jobs", "forecast.run": "forecast.run",
                                          "forecast.dismiss": "forecast.dismiss",
                                          "security.flood": "security.flood",
                                          "security.refused": "security.flood"}


def _audit_event_for(action: str) -> str:
    if action.startswith("autopilot:"):
        return "autopilot.executor"
    hit = _AUDIT_EVENT_BY_ACTION.get(action)
    if hit:
        return hit
    for entry in _AUDIT_ROUTES:
        tmpl = entry[2]
        pat = re.escape(tmpl).replace(r"\{v\}", "[^.]+").replace(r"\{t\}", ".+")
        if tmpl == action or ("{" in tmpl and re.fullmatch(pat, action)):
            _AUDIT_EVENT_BY_ACTION[action] = entry[3]
            return entry[3]
    _AUDIT_EVENT_BY_ACTION[action] = "admin.other"
    return "admin.other"


def _audit_group_for(action: str) -> str:
    return _AUDIT_EVENT_GROUP.get(_audit_event_for(action), "config")


def _audit_label(action: str) -> str:
    return _AUDIT_LABELS.get(action) or action.replace(":", " ").replace(".", " ").replace("-", " ")


def _audit_body_target() -> "str | None":
    """model_id/model from the request JSON body, truncated; None when absent."""
    data = flask_request.get_json(silent=True)
    if not isinstance(data, dict):
        return None
    val = (data.get("model_id") or data.get("model") or data.get("alias")
           or data.get("name") or data.get("username"))
    return str(val)[:200] if isinstance(val, str) and val else None


def _audit_match(method: str, path: str) -> "tuple[str, str | None, str] | None":
    """Return (action, target, event) when the request is auditable, else None."""
    # Fast-path exit so high-frequency telemetry POSTs skip the regex table.
    if not path.startswith(_AUDIT_PATH_PREFIXES):
        return None
    for m, rx, action, event in _AUDIT_ROUTES:
        if m is not None and m != method:
            continue
        match = rx.match(path)
        if match:
            gd = {k: (v or "") for k, v in match.groupdict().items()}
            if "{" in action:
                action = action.format(**gd)
            return action, (gd.get("t") or None), event
    # Generic fallback: any other mutating /api/admin/* call.
    if path.startswith("/api/admin/"):
        parts = path.split("/")
        return "admin." + (parts[3] if len(parts) > 3 else "?"), None, "admin.other"
    return None


def _audit_auth_kind() -> str:
    """How the caller was admitted: session | token | bypass | test (direct local callers only)."""
    src = (flask_request.headers.get("X-LLMSys-Source") or "").lower()
    if src.startswith(("test", "smoke")) and agent_registry.direct_local_caller(
            flask_request.remote_addr or "", flask_request.headers):
        return "test"
    if (flask_request.headers.get("Authorization") or "").lower().startswith("bearer "):
        return "token"
    if _flask_session.get("auth_ok") is True:
        return "session"
    return "bypass"


def _audit_agent_name(aid) -> str:
    """hostname for an agent id when known, else the id."""
    try:
        return _agent_hostname(str(aid)) or str(aid)
    except Exception:
        return str(aid)


def _audit_mask(path: str, value):
    e = settings_catalog.entry_for(path)
    if e and e.get("secret"):
        return "•••"
    return None if value is settings_catalog._MISSING else value


@app.before_request
def _audit_before_request():
    """Stash the signing-out user before /logout clears the session."""
    if (flask_request.path or "") == "/logout":
        _flask_g._audit_actor = _flask_session.get("user")


def _audit_stash_settings_before(changes: dict) -> None:
    """Snapshot on-disk values for the keys a settings save is about to change."""
    if "config.settings" in _AUDIT_CFG["disabled"] or not isinstance(changes, dict):
        return
    vals = settings_catalog.file_catalog_values() or {}
    _flask_g._audit_before = {k: vals.get(k, settings_catalog._MISSING) for k in changes}


def _audit_json_safe(v):
    """Copy of v with NaN/±Infinity replaced by None so the stored detail stays strict JSON."""
    if isinstance(v, float) and not math.isfinite(v):
        return None
    if isinstance(v, dict):
        return {k: _audit_json_safe(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_audit_json_safe(x) for x in v]
    return v


def _audit_detail(action: str, target, resp) -> "dict | None":
    d: dict = {}
    body = flask_request.get_json(silent=True)
    if isinstance(body, dict):
        if action == "config.settings":
            before = getattr(_flask_g, "_audit_before", None) or {}
            ch = body.get("changes") if isinstance(body.get("changes"), dict) else {}
            d["changes"] = {k: [_audit_mask(k, before.get(k, settings_catalog._MISSING)),
                                _audit_mask(k, v)] for k, v in ch.items()}
        elif action.startswith("user."):
            d.update({k: ("reset" if k == "password" else body[k])
                      for k in ("role", "enabled", "password") if k in body})
        elif action in ("account.password", "auth.login"):
            pass
        else:
            d.update({k: body[k] for k in _AUDIT_DETAIL_BODY_KEYS if k in body})
            aid = d.pop("agent_id", None) or d.pop("agent", None)
            if aid is not None:
                d["agent"] = _audit_agent_name(aid) if isinstance(aid, str) else aid
    if target and action.startswith("agent.") and "agent" not in d:
        d["agent"] = _audit_agent_name(target)
    if (getattr(resp, "is_json", False) and not getattr(resp, "is_streamed", False)
            and not getattr(resp, "direct_passthrough", False)):
        j = resp.get_json(silent=True)
        if isinstance(j, dict):
            if j.get("error"):
                d["error"] = str(j["error"])[:300]
            for k in ("restart_required", "applied", "version"):
                if k in j:
                    d[k] = j[k]
    extra = getattr(_flask_g, "_audit_extra", None)
    if isinstance(extra, dict):
        d.update(extra)
    if not d:
        return None
    if len(json.dumps(d, default=str)) > _AUDIT_DETAIL_MAX:
        d = _audit_detail_shrink(d)
    return d


def _audit_detail_shrink(d: dict) -> dict:
    """Bound a detail dict: clip strings, keep the first 20 changes."""
    def clip(v):
        return v if isinstance(v, (int, float, bool)) or v is None else str(v)[:80]
    out = {k: clip(v) for k, v in d.items() if k != "changes"}
    ch = d.get("changes")
    if isinstance(ch, dict):
        items = list(ch.items())
        out["changes"] = {k: [clip(x) for x in v] if isinstance(v, list) else clip(v) for k, v in items[:20]}
        if len(items) > 20:
            out["changes_truncated"] = len(items) - 20
    return out


def _audit_record(entry: tuple) -> None:
    """entry = (ts, actor, role, ip, auth, method, path, action, target, status, outcome, detail_json[, event])."""
    if len(entry) == 12:
        entry = entry + (_audit_event_for(entry[7]),)
    conn = get_audit_db()
    with manager_db.audit_write(), conn:
        cur = conn.execute(
            "INSERT INTO audit_log (ts, actor, role, ip, auth, method, path, action, target, status, outcome, detail, event)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", entry)
        if cur.lastrowid and cur.lastrowid % _AUDIT_PRUNE_EVERY == 0:
            conn.execute(
                "DELETE FROM audit_log WHERE id <= (SELECT MAX(id) FROM audit_log) - ?",
                (_AUDIT_MAX_ROWS,))


def _audit_flood(requests: int, refused: int, limit: int) -> None:
    """One security.flood row per refused open-route window (#1273)."""
    if "security.flood" in _AUDIT_CFG["disabled"]:
        return
    try:
        _audit_record((
            datetime.now(timezone.utc).isoformat(timespec="seconds"), "", "", "-", "internal", "", "",
            "security.flood", None, 429, "denied",
            json.dumps({"requests": int(requests), "refused": int(refused), "budget": int(limit)}),
            "security.flood"))
    except Exception:
        log.warning("audit row dropped for security.flood", exc_info=True)


_AUDIT_REFUSED_WINDOW_S = 60
_AUDIT_REFUSED_SHOWN = 5
_AUDIT_REFUSED_MAX_KEYS = 1000


class _AuditRefused:
    """Counts refused anonymous writes; flush() writes one summary row per window."""

    def __init__(self, now=time.monotonic) -> None:
        self._now = now
        self._lock = threading.Lock()
        self._reset()

    def _reset(self) -> None:
        self._since = 0.0
        self._count = 0
        self._with_token = 0
        self._ips: dict = {}
        self._actions: dict = {}

    def note(self, ip: str, action: str, with_token: bool = False) -> None:
        """Counts one refusal by address and by action."""
        self.flush()
        with self._lock:
            if not self._count:
                self._since = self._now()
            self._count += 1
            self._with_token += bool(with_token)
            for seen, value in ((self._ips, ip), (self._actions, action[:80])):
                if value and (value in seen or len(seen) < _AUDIT_REFUSED_MAX_KEYS):
                    seen[value] = seen.get(value, 0) + 1

    def flush(self, force: bool = False) -> None:
        """Writes the summary row once the window is over; force skips the wait."""
        def top(seen):
            busiest = sorted(seen.items(), key=lambda kv: -kv[1])[:_AUDIT_REFUSED_SHOWN]
            return ", ".join(f"{k} ×{n}" for k, n in busiest)
        with self._lock:
            if not self._count or not (force or self._now() - self._since >= _AUDIT_REFUSED_WINDOW_S):
                return
            detail = {"refused": self._count, "with_token": self._with_token, "address_count": len(self._ips),
                      "addresses": top(self._ips), "actions": top(self._actions)}
            self._reset()
        if "security.flood" in _AUDIT_CFG["disabled"]:
            return
        try:
            _audit_record((
                datetime.now(timezone.utc).isoformat(timespec="seconds"), "", "", "-", "internal", "", "",
                "security.refused", None, 401, "denied", json.dumps(detail, ensure_ascii=False), "security.flood"))
        except Exception:
            log.warning("audit row dropped for security.refused", exc_info=True)


_AUDIT_REFUSED = _AuditRefused()


def _audit_purge(now=None) -> int:
    """Delete rows older than retention_days; returns the count removed."""
    days = int(_AUDIT_CFG.get("retention_days") or 0)
    if days <= 0:
        return 0
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).isoformat(timespec="seconds")
    conn = get_audit_db()
    with manager_db.audit_write(), conn:
        cur = conn.execute("DELETE FROM audit_log WHERE ts < ?", (cutoff,))
    removed = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
    _AUDIT_PURGE_STATE.update({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                               "removed": removed})
    return removed


def _audit_purge_loop() -> None:
    while not _shutting_down:
        try:
            n = _audit_purge()
            if n:
                log.info("audit log: purged %d entries older than %d days", n, _AUDIT_CFG["retention_days"])
        except Exception:
            log.warning("audit purge failed", exc_info=True)
        slept = 0.0
        while slept < _AUDIT_PURGE_INTERVAL_S and not _shutting_down:
            time.sleep(0.5)
            slept += 0.5
            _AUDIT_REFUSED.flush()


def _start_audit_purge_thread() -> None:
    threading.Thread(target=_audit_purge_loop, daemon=True, name="audit-purge").start()


@app.after_request
def _audit_after_request(resp):
    action = None
    try:
        method = flask_request.method
        path = flask_request.path or ""
        if method not in ("POST", "PUT", "PATCH", "DELETE") and not (
                method == "GET" and (path == "/logout" or path.startswith(_AUDIT_GET_PATHS))):
            return resp
        matched = _audit_match(method, path)
        if matched is None:
            return resp
        action, target, event = matched
        auth_kind = _audit_auth_kind()
        if auth_kind == "test" and not _AUDIT_CFG["save_automated"]:
            return resp
        if getattr(_flask_g, "auth_refused", False):
            _AUDIT_REFUSED.note(flask_request.remote_addr or "", action, auth_kind == "token")
            return resp
        if event in _AUDIT_CFG["disabled"]:
            return resp
        if target is None and action in _AUDIT_BODY_TARGET_ACTIONS:
            target = _audit_body_target()
        status = resp.status_code
        outcome = "ok" if status < 400 else ("denied" if status in (401, 403, 429) else "error")
        actor = getattr(_flask_g, "auth_user", None) or ""
        role = getattr(_flask_g, "auth_role", None) or ""
        if action == "auth.login":
            actor = (_flask_session.get("user") if status < 400
                     else (flask_request.form.get("username") or "")[:64]) or ""
            target = target or actor or None
            role = _flask_session.get("role") or "" if status < 400 else ""
        if action != "auth.login":
            actor = getattr(_flask_g, "_audit_actor", None) or actor
        # Authenticated automated users (smoke test etc.) follow the "Unit tests" gate; failed logins stay.
        if (auth_kind in ("session", "token") and actor in _AUDIT_CFG["automated_actors"]
                and not _AUDIT_CFG["save_automated"]):
            return resp
        detail = _audit_detail(action, target, resp)
        if action == "auth.login" and status == 429:
            budget = getattr(_flask_g, "anon_budget_refused", False)
            detail = {**(detail or {}), "reason": "budget" if budget else "locked"}
        _audit_record((
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            actor, role, flask_request.remote_addr or "", auth_kind,
            method, path, action, target, status, outcome,
            json.dumps(_audit_json_safe(detail), default=str) if detail else None, event,
        ))
    except Exception:
        # Never let auditing break a response; the dropped row is logged at WARNING (#853).
        log.warning("audit row dropped for %s", action, exc_info=True)
    return resp


# Action prefixes per group; mirrors the event catalog's grouping.
_AUDIT_GROUP_PREFIXES = {
    "agent": ("agent.",), "user": ("user.", "auth.", "account."),
    "config": ("config.", "backup.", "admin."), "model": ("llama.", "lms.", "vllm.", "model."),
    "service": ("service.", "alarm.", "security."), "auto": ("autopilot",),
    "tool": ("terminal.", "reportcard.", "tools."), "tower": ("tower.",),
}
def _csv_safe(v):
    """Neutralise spreadsheet formula triggers in a CSV cell."""
    if v is None:
        return ""
    s_ = str(v)
    return "'" + s_ if s_[:1] in ("=", "+", "-", "@", "\t", "\r") else s_


_AUDIT_SORT_COLS = {"ts": "ts", "actor": "actor", "action": "action", "target": "target",
                    "ip": "ip", "outcome": "outcome", "id": "id"}
_AUDIT_CSV_MAX = 10000


def _sql_in(items) -> str:
    """Placeholder list for `IN (...)`; an empty list yields a never-matching ''."""
    return ",".join("?" * len(items)) or "''"


def _audit_query_parts(args) -> "tuple[str, list]":
    """WHERE clause + params for the audit-log list/CSV endpoints."""
    where: list[str] = []
    params: list = []
    q = (args.get("q") or "").strip()
    if q:
        like = f"%{q}%"
        where.append("(actor LIKE ? OR action LIKE ? OR target LIKE ? OR ip LIKE ? OR path LIKE ? OR detail LIKE ?)")
        params += [like] * 6
    group = (args.get("group") or "").strip()
    if group:
        events = [k for k, g in _AUDIT_EVENT_GROUP.items() if g == group]
        prefixes = _AUDIT_GROUP_PREFIXES.get(group) or ("\x00",)
        where.append("((event IN (%s)) OR (event IS NULL AND (%s)))" % (
            _sql_in(events), " OR ".join("action LIKE ?" for _ in prefixes)))
        params += events + [p + "%" for p in prefixes]
    actor = (args.get("actor") or "").strip()
    if actor == "system":
        where.append("(COALESCE(actor,'')='' AND (auth='internal' OR ip IN ('-','')))")
    elif actor == "local":
        where.append("(COALESCE(actor,'')='' AND COALESCE(auth,'') IN ('bypass','') AND ip NOT IN ('-',''))")
    elif actor == "test":
        where.append("auth='test'")
    elif actor:
        where.append("actor=?")
        params.append(actor)
    outcome = (args.get("outcome") or "").strip()
    if outcome:
        where.append("outcome=?")
        params.append(outcome)
    try:
        hours = float(args.get("since_hours") or 0)
    except (TypeError, ValueError):
        hours = 0
    if hours > 0:
        where.append("ts >= ?")
        params.append((datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds"))
    # Automated = tagged test traffic, the configured automated users (unless one is
    # the explicit actor filter), plus untagged/bypass loopback rows with no actor.
    if str(args.get("hide_automated") or "") in ("1", "true", "yes"):
        clause = ("COALESCE(auth,'')='test' OR (ip IN ('127.0.0.1','::1','::ffff:127.0.0.1')"
                  " AND (COALESCE(auth,'')='' OR (auth='bypass' AND COALESCE(actor,'')='')))")
        auto = [x for x in (_AUDIT_CFG.get("automated_actors") or []) if x != actor]
        if auto:
            clause += " OR actor IN (%s)" % _sql_in(auto)
            params.extend(auto)
        where.append(f"NOT ({clause})")
    sql = (" WHERE " + " AND ".join(where)) if where else ""
    return sql, params


def _audit_order(args) -> str:
    col = _AUDIT_SORT_COLS.get((args.get("sort") or "id").strip(), "id")
    direction = "ASC" if (args.get("dir") or "desc").lower() == "asc" else "DESC"
    return f" ORDER BY {col} {direction}, id {direction}"


def _audit_row_out(r) -> dict:
    d = dict(r)
    try:
        # parse_constant: NaN/Infinity in old rows become null instead of invalid JSON output.
        d["detail"] = json.loads(d["detail"], parse_constant=lambda _: None) if d.get("detail") else None
    except (TypeError, ValueError):
        d["detail"] = None
    d["event"] = d.get("event") or _audit_event_for(d.get("action") or "")
    d["group"] = _AUDIT_EVENT_GROUP.get(d["event"], "config")
    d["label"] = _audit_label(d.get("action") or "")
    return d


@app.route("/api/admin/audit-log")
def admin_audit_log():
    deny = _require_admin()
    if deny is not None:
        return deny
    args = flask_request.args
    try:
        limit = min(500, max(1, int(args.get("limit", _AUDIT_CFG["page_size"]))))
    except (ValueError, TypeError):
        limit = int(_AUDIT_CFG["page_size"])
    try:
        offset = max(0, int(args.get("offset", 0)))
    except (ValueError, TypeError):
        offset = 0
    where, params = _audit_query_parts(args)
    conn = get_audit_db()
    total = conn.execute("SELECT COUNT(*) FROM audit_log" + where, params).fetchone()[0]
    rows = conn.execute(
        "SELECT id, ts, actor, role, ip, auth, method, path, action, target, status, outcome, detail, event"
        " FROM audit_log" + where + _audit_order(args) + " LIMIT ? OFFSET ?",
        params + [limit, offset]).fetchall()
    return jsonify({"ok": True, "total": total, "page_size": _AUDIT_CFG["page_size"],
                    "entries": [_audit_row_out(r) for r in rows]})


@app.route("/api/admin/audit-log.csv")
def admin_audit_log_csv():
    deny = _require_admin()
    if deny is not None:
        return deny
    import csv
    import io
    where, params = _audit_query_parts(flask_request.args)
    rows = get_audit_db().execute(
        "SELECT ts, actor, role, ip, auth, action, target, status, outcome, detail FROM audit_log"
        + where + _audit_order(flask_request.args) + " LIMIT ?", params + [_AUDIT_CSV_MAX]).fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["ts", "actor", "role", "ip", "auth", "action", "target", "status", "outcome", "detail"])
    for r in rows:
        w.writerow([_csv_safe(r[k]) for k in ("ts", "actor", "role", "ip", "auth", "action", "target",
                                             "status", "outcome", "detail")])
    resp = Response(buf.getvalue(), mimetype="text/csv")
    resp.headers["Content-Disposition"] = "attachment; filename=audit-log.csv"
    return resp


@app.route("/api/admin/audit-log/stats")
def admin_audit_log_stats():
    deny = _require_admin()
    if deny is not None:
        return deny
    conn = get_audit_db()
    total = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
    oldest = conn.execute("SELECT MIN(ts) FROM audit_log").fetchone()[0]
    actors = [r[0] for r in conn.execute(
        "SELECT DISTINCT actor FROM audit_log WHERE COALESCE(actor,'')<>'' ORDER BY actor").fetchall()]
    return jsonify({"ok": True, "total": total, "oldest": oldest, "actors": actors,
                    "purge": dict(_AUDIT_PURGE_STATE),
                    "retention_days": _AUDIT_CFG["retention_days"],
                    "page_size": _AUDIT_CFG["page_size"]})


@app.route("/api/admin/audit-log/events")
def admin_audit_log_events():
    deny = _require_admin()
    if deny is not None:
        return deny
    disabled = _AUDIT_CFG["disabled"]
    groups = [{"key": g["key"], "title": g["title"],
               "events": [{**ev, "enabled": ev["key"] not in disabled} for ev in g["events"]]}
              for g in AUDIT_EVENT_GROUPS]
    return jsonify({"ok": True, "groups": groups,
                    "config": {"retention_days": _AUDIT_CFG["retention_days"],
                               "page_size": _AUDIT_CFG["page_size"],
                               "save_automated": _AUDIT_CFG["save_automated"],
                               "automated_actors": list(_AUDIT_CFG["automated_actors"])}})


_audit_reload_config()


# ---------------------------------------------------------------------------
# Dashboard authentication lives in the dedicated `auth` module. It exports
# scrypt_hash / scrypt_verify and the auth_* / write_toml_auth_mode helpers,
# and is wired into `app` via `auth.register_auth(app, ctx, ...)` further
# down — paired with the agent_registry wiring so both modules consume the
# same Context populated once all the shared dep callables are defined.
# ---------------------------------------------------------------------------


# Brand accent palettes — single source of truth for the login page and the
# dashboard logo. Selected by [manager.branding].palette; default indigo.
# Keys: accent (app-name accent + button + focus), btn_text (button label on
# the accent), glow ("r,g,b" for the focus ring / logo shadow), grad_top
# (page backdrop top tint), and the five logo colors.
_BRAND_PALETTES = {
    "teal":   {"accent": "#2f9e90", "btn_text": "#04140f", "glow": "47,158,144",
               "grad_top": "#10302b", "core": "#2f9e90", "mid": "#2a7d73",
               "stroke": "#1f5b54", "chip1": "#06140f", "chip2": "#0a1f1b"},
    "indigo": {"accent": "#5b7cfa", "btn_text": "#060a1a", "glow": "91,124,250",
               "grad_top": "#1a2040", "core": "#5b7cfa", "mid": "#4257b0",
               "stroke": "#2f3d80", "chip1": "#0a0e1f", "chip2": "#0e1430"},
    "forest": {"accent": "#5f9e74", "btn_text": "#04140a", "glow": "95,158,116",
               "grad_top": "#15321a", "core": "#5f9e74", "mid": "#4a7d5c",
               "stroke": "#365a42", "chip1": "#08140c", "chip2": "#0e220e"},
    "steel":  {"accent": "#4a90c2", "btn_text": "#04121c", "glow": "74,144,194",
               "grad_top": "#143040", "core": "#4a90c2", "mid": "#3a7095",
               "stroke": "#2a536e", "chip1": "#06121c", "chip2": "#0a1f2e"},
}
_DEFAULT_BRAND = "indigo"


def _brand_palette() -> dict:
    name = (settings.manager.branding.palette or _DEFAULT_BRAND).strip().lower()
    return _BRAND_PALETTES.get(name, _BRAND_PALETTES[_DEFAULT_BRAND])


def _brand_logo_svg(p: dict, size: int = 66) -> str:
    """The concentric-ring "Context" logo recolored to palette `p`. Mirrors
    the dashboard header logo so the two stay visually identical."""
    return f"""<svg width="{size}" height="{size}" viewBox="0 0 32 32" fill="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
  <g fill="none" stroke-linecap="round">
    <circle cx="16" cy="16" r="11.5" stroke="{p['stroke']}" stroke-width="1.4" opacity="0.55" stroke-dasharray="42 30" transform="rotate(20 16 16)"/>
    <circle cx="16" cy="16" r="8.5" stroke="{p['mid']}" stroke-width="1.5" opacity="0.8" stroke-dasharray="34 19" transform="rotate(-60 16 16)"/>
    <circle cx="16" cy="16" r="5.5" stroke="{p['core']}" stroke-width="1.6" stroke-dasharray="24 11" transform="rotate(140 16 16)"/>
  </g>
  <circle cx="27.5" cy="16" r="1.4" fill="{p['core']}"/>
  <circle cx="16" cy="16" r="2.4" fill="{p['core']}"/>
</svg>"""


def _brand_css_vars(p: dict) -> str:
    """`:root` custom properties consumed by the dashboard logo (injected into
    index.html by the `/` route) so it matches the login palette."""
    return (f":root{{--brand-accent:{p['accent']};--brand-core:{p['core']};"
            f"--brand-mid:{p['mid']};--brand-stroke:{p['stroke']};"
            f"--brand-chip1:{p['chip1']};--brand-chip2:{p['chip2']};}}")


import auth  # type: ignore[import-not-found]  # sibling module; script dir is on sys.path
auth.on_window_refused = _audit_flood
# auth.register_auth(app, ctx, ...) is called further down — alongside
# agent_registry.set_deps + register_routes — so both modules share the
# same Context built once after every dep callable (manager_secret,
# pki_ensure_ca, ...) is defined. Auth's @before_request
# gate is happy to register late; it only fires once Flask serves a
# request, which doesn't happen until app.run() at the bottom of the file.




# ── Admin endpoints (IP-gated) ──

_LATEST_AGENT_VERSION_CACHE: dict[str, Any] = {"v": None, "mtime": 0.0}

def _latest_agent_version() -> "str | None":
    """Parse VERSION = "..." out of the manager's local copy of
    agent/llm-systems-agent.py. Cached by mtime so we re-read only
    when the source actually changes (e.g. after `git pull`)."""
    import pathlib
    p = pathlib.Path(__file__).resolve().parents[2] / "agent" / "llm-systems-agent.py"
    try:
        mt = p.stat().st_mtime
    except OSError:
        return _LATEST_AGENT_VERSION_CACHE["v"]
    if mt == _LATEST_AGENT_VERSION_CACHE["mtime"]:
        return _LATEST_AGENT_VERSION_CACHE["v"]
    try:
        with open(p, "r") as f:
            for raw in f:
                m = re.match(r'^VERSION\s*=\s*["\'](.+?)["\']', raw)
                if m:
                    _LATEST_AGENT_VERSION_CACHE["v"] = m.group(1)
                    _LATEST_AGENT_VERSION_CACHE["mtime"] = mt
                    return m.group(1)
    except OSError:
        pass
    return _LATEST_AGENT_VERSION_CACHE["v"]


# Systemd units the admin tab is allowed to restart, mapped from the short
# service key the frontend sends. Both run on the manager host (the AE only
# when co-located — gated on install_topology()["ae_local_unit"]).
_RESTARTABLE_UNITS = {
    "manager": "llm-systems-manager.service",
    "alarm_engine": "llm-systems-alarm-engine.service",
}


def _sudo_allows(unit_cmd: list) -> "tuple[bool, str]":
    """Pre-flight: does the sudoers policy permit `unit_cmd` for this user with
    no password? `sudo -n -l <cmd>` checks the policy WITHOUT executing — exit 0
    = allowed. Lets the self-restart path report a missing/denied grant instead
    of claiming success the operator can't see fail. Returns (allowed, reason)."""
    try:
        p = subprocess.run(["sudo", "-n", "-l"] + unit_cmd, capture_output=True, text=True, timeout=10)
        if p.returncode == 0:
            return True, ""
        return False, ("not permitted by sudoers — run install-manager.sh to install "
                       "the restart grant (/etc/sudoers.d/llm-systems-manager)")
    except Exception as e:
        log.warning("sudo pre-flight failed: %s: %s", type(e).__name__, e)
        return False, "sudo pre-flight failed"


def _schedule_process_exit(delay: float = 1.0, code: int = 0) -> None:
    """Spawn a daemon that exits this process with `code` after `delay`s (the
    HTTP response flushes first); the supervisor respawns it. Split out so
    tests can stub it (no real os._exit)."""
    def _exit():
        time.sleep(delay)
        os._exit(code)
    threading.Thread(target=_exit, daemon=True).start()


def _restart_service_containerized(svc: str, exit_code: int = 0):
    """Restart without systemctl (container or brew keg). Manager: exit this
    process — the runtime/brew-services unit respawns it. Alarm engine: ask it
    to restart itself over its management API (_ae_session carries the bearer).
    exit_code=1 for brew — its units are Restart=on-failure."""
    if svc == "manager":
        _schedule_process_exit(code=exit_code)
        logging.warning("manager self-restart (process exit) requested via admin tab")
        return jsonify({"ok": True, "restarting": True,
                        "note": "manager restarting — the dashboard will be briefly unavailable"})
    base = (_alarm_engine_url or "").rstrip("/")
    if not base:
        return jsonify({"ok": False, "error": "alarm engine URL not configured"}), 500
    try:
        r = _ae_session.post(base + "/api/alarm/admin/self-restart", timeout=10)
        if r.ok:
            logging.warning("alarm engine restart (container) requested via admin tab")
            return jsonify({"ok": True, "restarting": True})
        err = (r.text or "").strip()[:300] or f"alarm engine returned HTTP {r.status_code}"
        return jsonify({"ok": False, "error": err}), 502
    except Exception as e:
        logging.exception("alarm engine container restart failed")
        return _err_json("alarm engine restart failed", 502, exc=e)


@app.route("/api/admin/service/<svc>/restart", methods=["POST"])
def admin_service_restart(svc: str):
    """Restart the manager or alarm-engine from the admin tab; flushes queued AE edits first."""
    deny = _require_admin()
    if deny is not None:
        return deny
    queued: list = []
    if svc == "alarm_engine" and _settings_ae_pending_paths():
        _flush_ae_pending()
        queued = _settings_ae_pending_paths()
    resp = _admin_service_restart_impl(svc)
    if not queued:
        return resp
    # Still-queued edits land after this restart, so it stays pending.
    body, status = (resp[0], resp[1]) if isinstance(resp, tuple) else (resp, resp.status_code)
    if not (200 <= int(status) < 300):
        return resp
    _SETTINGS_RESTART_PENDING.add("alarm_engine")
    data = body.get_json(silent=True) or {}
    data["ae_sync_pending"] = queued
    data["note"] = (f"{len(queued)} settings edit(s) are still queued for the alarm engine; "
                    "another restart is needed once it acknowledges them")
    return jsonify(data), status


def _admin_service_restart_impl(svc: str):
    """On bare metal uses the sudoers NOPASSWD systemctl grant
    from install-manager.sh; containers and brew kegs restart via process-exit
    + the alarm engine's self-restart API (no usable systemctl there)."""
    unit = _RESTARTABLE_UNITS.get(svc)
    if not unit:
        return jsonify({"ok": False, "error": f"unknown service '{svc}'"}), 400
    if _CONTAINERIZED:
        return _settings_pending_after(svc, _restart_service_containerized(svc))
    if _BREW_KEG:
        # Brew-services units are Restart=on-failure — exit non-zero so the
        # supervisor respawns; the AE restarts itself via its management API.
        return _settings_pending_after(svc, _restart_service_containerized(svc, exit_code=1))
    topo = install_topology()
    # No local AE unit: a remote AE (non-loopback URL) self-restarts over its
    # management API; a unit-less local AE has no supervisor, so refuse.
    if svc == "alarm_engine" and not topo["ae_local_unit"]:
        if not topo["ae_local_url"]:
            return _settings_pending_after(svc, _restart_service_containerized(svc))
        return jsonify({"ok": False,
                        "error": "no local alarm-engine unit — restart it manually"}), 400
    # Absolute path so the invocation matches the sudoers grant exactly — sudo
    # matches the resolved binary path, and the agent uses /usr/bin/systemctl too.
    unit_cmd = ["/usr/bin/systemctl", "--no-block", "restart", unit]
    sysctl = ["sudo", "-n"] + unit_cmd
    if svc == "manager":
        # Self-restart kills this process, so the real return code is never
        # observable. Pre-flight the sudoers grant so we don't report a success
        # the operator can't see fail (missing fragment / denial).
        ok, why = _sudo_allows(unit_cmd)
        if not ok:
            return jsonify({"ok": False, "error": why}), 500
        # Flush the 200 first, then ask systemd to restart us. --no-block hands
        # the job to PID 1 so it completes even though this process is killed;
        # start_new_session detaches the systemctl client.
        def _delayed_self_restart():
            time.sleep(1.0)
            try:
                subprocess.Popen(sysctl, start_new_session=True)
            except Exception:
                logging.exception("manager self-restart spawn failed")
        threading.Thread(target=_delayed_self_restart, daemon=True).start()
        logging.warning("manager self-restart requested via admin tab")
        _SETTINGS_RESTART_PENDING.discard(svc)
        return jsonify({"ok": True, "restarting": True,
                        "note": "manager restarting — the dashboard will be briefly unavailable"})
    try:
        p = subprocess.run(sysctl, capture_output=True, text=True, timeout=15)
        if p.returncode == 0:
            logging.warning("alarm engine restart requested via admin tab")
            _SETTINGS_RESTART_PENDING.discard(svc)
            return jsonify({"ok": True, "restarting": True})
        err = (p.stderr or p.stdout or "").strip()[:300] or f"systemctl exited {p.returncode}"
        return jsonify({"ok": False, "error": err}), 500
    except Exception as e:
        logging.exception("alarm engine restart failed")
        return _err_json("alarm engine restart failed", 500, exc=e)


# ---------------------------------------------------------------------------
# Admin → Settings tab (#606): catalog-driven TOML read/write.
# ---------------------------------------------------------------------------

# Services with saved-but-unapplied settings; cleared on a successful restart request.
_SETTINGS_RESTART_PENDING: set = set()
# AE-bound settings edits the alarm engine has not acked yet (#667).
_SETTINGS_AE_PENDING: dict = {"sets": {}, "dels": []}
_SETTINGS_AE_PENDING_LOCK = threading.Lock()
_SETTINGS_AE_PENDING_FILE = DATA_DIR / "settings_ae_pending.json"
_SETTINGS_AE_RETRY_INTERVAL_S = 30.0


def _save_ae_pending_locked() -> None:
    """Persist the queue (0600) so a manager restart doesn't drop unacked edits."""
    try:
        if not _SETTINGS_AE_PENDING["sets"] and not _SETTINGS_AE_PENDING["dels"]:
            _SETTINGS_AE_PENDING_FILE.unlink(missing_ok=True)
            return
        write_durable(_SETTINGS_AE_PENDING_FILE, json.dumps(_SETTINGS_AE_PENDING))
    except Exception as e:
        log.warning("settings: could not persist the AE pending queue: %s", e)


def _load_ae_pending() -> None:
    """Restore a persisted queue at startup (no-op when the file is absent)."""
    try:
        data = json.loads(_SETTINGS_AE_PENDING_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    except Exception as e:
        log.warning("settings: ignoring unreadable AE pending queue: %s", e)
        return
    _queue_ae_pending(dict(data.get("sets") or {}), list(data.get("dels") or []))


def _queue_ae_pending(sets: dict, dels: "list | None") -> None:
    """Merge AE-bound edits into the pending queue; a newer edit wins, a set beats a removal."""
    with _SETTINGS_AE_PENDING_LOCK:
        for k in dels or []:
            _SETTINGS_AE_PENDING["sets"].pop(k, None)
            if k not in _SETTINGS_AE_PENDING["dels"]:
                _SETTINGS_AE_PENDING["dels"].append(k)
        for k, v in (sets or {}).items():
            _SETTINGS_AE_PENDING["sets"][k] = v
            if k in _SETTINGS_AE_PENDING["dels"]:
                _SETTINGS_AE_PENDING["dels"].remove(k)
        _save_ae_pending_locked()


def _settings_ae_pending_paths() -> list:
    with _SETTINGS_AE_PENDING_LOCK:
        return sorted(set(_SETTINGS_AE_PENDING["sets"]) | set(_SETTINGS_AE_PENDING["dels"]))


def _clear_ae_pending_all() -> None:
    with _SETTINGS_AE_PENDING_LOCK:
        _SETTINGS_AE_PENDING["sets"].clear()
        _SETTINGS_AE_PENDING["dels"].clear()
        _save_ae_pending_locked()


def _flush_ae_pending(quiet: bool = False) -> "str | None":
    """Forward the queued edits; on ack drop exactly what was sent (later edits stay queued)."""
    with _SETTINGS_AE_PENDING_LOCK:
        sets = dict(_SETTINGS_AE_PENDING["sets"])
        dels = list(_SETTINGS_AE_PENDING["dels"])
    if not sets and not dels:
        return None
    err = _forward_settings_to_ae(sets, dels, quiet=quiet)
    if err and not isinstance(err, _AeRejected):
        return err
    acked_sets, acked_dels, rejected = dict(sets), list(dels), []
    if err and len(sets) + len(dels) > 1:
        # Isolate the bad key(s): resend one at a time, keep the transient failures queued.
        acked_sets, acked_dels = {}, []
        for k, v in sets.items():
            e1 = _forward_settings_to_ae({k: v}, [], quiet=True)
            if e1 is None:
                acked_sets[k] = v
            elif isinstance(e1, _AeRejected):
                rejected.append(k)
        for k in dels:
            e1 = _forward_settings_to_ae({}, [k], quiet=True)
            if e1 is None:
                acked_dels.append(k)
            elif isinstance(e1, _AeRejected):
                rejected.append(k)
    elif err:
        rejected = sorted(set(sets) | set(dels))
    if rejected:
        log.warning("settings: alarm engine rejected queued edit(s) (%s); dropped %s", err, rejected)
    with _SETTINGS_AE_PENDING_LOCK:
        for k, v in acked_sets.items():
            if _SETTINGS_AE_PENDING["sets"].get(k, object()) == v:
                _SETTINGS_AE_PENDING["sets"].pop(k, None)
        for k in acked_dels:
            if k in _SETTINGS_AE_PENDING["dels"]:
                _SETTINGS_AE_PENDING["dels"].remove(k)
        for k in rejected:
            _SETTINGS_AE_PENDING["sets"].pop(k, None)
            if k in _SETTINGS_AE_PENDING["dels"]:
                _SETTINGS_AE_PENDING["dels"].remove(k)
        _save_ae_pending_locked()
    if acked_sets or acked_dels:
        _SETTINGS_RESTART_PENDING.add("alarm_engine")
        log.info("settings: forwarded %d queued edit(s) to the alarm engine",
                 len(acked_sets) + len(acked_dels))
    return err


def _settings_ae_retry_loop() -> None:
    """Retry queued AE-bound settings edits until the alarm engine acks them; warns every 10 min while stuck."""
    last_warn = 0.0
    while not _shutting_down:
        try:
            queued = _settings_ae_pending_paths()
            err = _flush_ae_pending(quiet=True) if queued else None
            if err and time.time() - last_warn >= 600:
                log.warning("settings: %d edit(s) still queued for the alarm engine — %s",
                            len(queued), err)
                last_warn = time.time()
        except Exception as e:
            log.warning("settings AE retry iteration failed: %s", e)
        slept = 0.0
        while slept < _SETTINGS_AE_RETRY_INTERVAL_S and not _shutting_down:
            time.sleep(0.5)
            slept += 0.5


def _settings_restart_pending(file_vals: "dict | None",
                              ae_pending: "bool | None") -> list:
    """Services needing a restart: manager from file drift vs boot; AE from its
    own report (latest known), else local drift + the in-memory flag."""
    derived = settings_catalog.pending_restart_services(file_vals)
    pending = {"manager"} & derived
    if ae_pending is None:
        ae_pending = _ae_health_state.get("restart_pending")
    if ae_pending is True:
        pending.add("alarm_engine")
    elif ae_pending is None and (
            "alarm_engine" in derived
            or "alarm_engine" in _SETTINGS_RESTART_PENDING):
        pending.add("alarm_engine")
    return sorted(pending)


def _settings_pending_after(svc: str, resp):
    """Clears the pending-restart flag only when the restart response is 2xx."""
    status = resp[1] if isinstance(resp, tuple) else getattr(resp, "status_code", 200)
    if 200 <= int(status) < 300:
        _SETTINGS_RESTART_PENDING.discard(svc)
        if svc == "alarm_engine":
            _ae_health_state["restart_pending"] = False
    return resp


@app.route("/api/admin/settings", methods=["GET"])
def admin_settings_get():
    deny = _require_admin()
    if deny is not None:
        return deny
    payload = settings_catalog.describe()
    topo = install_topology()
    ae_flat, ae_pending, ae_secrets, ae_reason = _fetch_ae_settings_state()
    ae_reachable = not topo["split"]
    if topo["split"]:
        ae_reachable = ae_flat is not None
        _log_ae_config_failure(ae_reason if not ae_reachable else None)
        # AE-owned values come from the AE itself; unreachable → unknown, not
        # this host's local copy.
        for e in settings_catalog.CATALOG:
            if e["service"] != "alarm_engine":
                continue
            p = e["path"]
            if ae_flat is not None and p in ae_flat:
                if e["secret"] or p in (ae_secrets or {}):
                    payload["values"].pop(p, None)
                    payload["secrets"][p] = settings_catalog.secret_status(ae_flat[p])
                else:
                    payload["values"][p] = ae_flat[p]
            elif ae_flat is None:
                payload["values"].pop(p, None)
                payload["secrets"].pop(p, None)
    file_vals = settings_catalog.file_catalog_values()
    if topo["split"] and ae_flat is not None:
        payload["drift"] = _settings_drift(ae_flat, file_vals, ae_secrets)
    payload["ok"] = True
    payload["topology"] = {"split": topo["split"], "ae_config_reachable": ae_reachable}
    if topo["split"] and not ae_reachable and ae_reason:
        payload["topology"]["ae_config_error"] = ae_reason
    payload["restart_pending"] = _settings_restart_pending(file_vals, ae_pending)
    # Only paths of a service that still needs the restart.
    pending_svcs = set(payload["restart_pending"])
    payload["restart_pending_paths"] = [
        p for p in settings_catalog.pending_restart_paths(file_vals)
        if settings_catalog.services_for([p]) & pending_svcs]
    payload["ae_sync_pending"] = _settings_ae_pending_paths()
    payload["ae_sync_retry_s"] = _SETTINGS_AE_RETRY_INTERVAL_S
    return jsonify(payload)


_AE_SECRET_MASK = "********"


def _ae_secret_digest(value) -> str:
    """HMAC-SHA256 keyed by the AE bearer; matches the AE's config digests."""
    canon = value if isinstance(value, str) else json.dumps(
        value, sort_keys=True, separators=(",", ":"))
    return hmac.new(_AE_BEARER.encode(), canon.encode(), "sha256").hexdigest()


def _ae_secret_matches(local, info: dict) -> bool:
    """True when a local secret equals the AE's masked copy (status + digest)."""
    local_set = settings_catalog.secret_status(local) == "set"
    if local_set != (info.get("status") == "set"):
        return False
    return (not local_set) or hmac.compare_digest(
        _ae_secret_digest(local).encode(), str(info.get("digest") or "").encode())


def _settings_drift(ae_flat: dict, file_vals: "dict | None",
                    ae_secrets: "dict | None" = None) -> dict:
    """{path: {local, ae}} for both-owned settings whose two copies differ.
    Secrets report set/unset chips, never values."""
    if file_vals is None:
        return {}  # local file unreadable: no basis for a comparison
    local_vals = file_vals
    out: dict = {}
    for e in settings_catalog.CATALOG:
        if e["service"] != "both":
            continue
        p = e["path"]
        local = local_vals.get(p)
        if local is settings_catalog._MISSING:
            local = None
        ae = ae_flat.get(p)
        info = (ae_secrets or {}).get(p) if e["secret"] else None
        if info is None and e["secret"] and ae == _AE_SECRET_MASK:
            info = {"status": "set", "digest": _ae_secret_digest(local)}
        if info is not None:
            if not _ae_secret_matches(local, info):
                out[p] = {"secret": True,
                          "local": settings_catalog.secret_status(local),
                          "ae": "set" if info.get("status") == "set" else "unset"}
            continue
        if local == ae:
            continue
        if e["secret"]:
            out[p] = {"secret": True,
                      "local": settings_catalog.secret_status(local),
                      "ae": settings_catalog.secret_status(ae)}
        else:
            out[p] = {"local": local, "ae": ae}
    return out


# Hot settings (catalog hot=True): prefix → runtime reloader run after a save.
def _apply_debug_loggers() -> None:
    """Sets the tower and gateway loggers to DEBUG while their debug flags are on.
    Off = the manager's own level but never below INFO, so a global DEBUG leaks no trace."""
    off = max(logging.getLogger("llm-systems-manager").getEffectiveLevel(), logging.INFO)
    for name, on in (("llm-systems-manager.tower", bool(getattr(getattr(settings.manager, "tower", None), "debug", False))),
                     ("llm-systems-manager.gateway", bool(getattr(getattr(settings.manager, "gateway", None), "debug", False)))):
        logging.getLogger(name).setLevel(logging.DEBUG if on else off)


def _gateway_reload_config() -> None:
    """Re-apply [manager.gateway].enabled + debug onto the live settings (hot)."""
    try:
        gw = settings_catalog._snapshot().manager.gateway
        live = getattr(settings.manager, "gateway", None)
        if live is not None:
            live.enabled = bool(gw.enabled)
            live.debug = bool(getattr(gw, "debug", False))
    except Exception as e:
        log.warning("gateway config reload failed (runtime keeps previous value): %s", e)
    _apply_debug_loggers()


# Sections whose live values re-read the file after a save (backup registers below).
_HOT_RELOADERS = {"manager.audit.": _audit_reload_config,
                  "manager.gateway.": _gateway_reload_config,
                  "manager.telemetry.": telemetry.reload}

# Path-specific checks a save must pass beyond the catalog's type coercion.
_SETTINGS_VALIDATORS: dict = {}


_SETTINGS_VALIDATORS["manager.companion.push_hosts"] = companion.push_hosts_error


def _settings_extra_errors(clean: dict) -> dict:
    """{path: message} from _SETTINGS_VALIDATORS for the non-null values in clean."""
    errors = {}
    for path, value in clean.items():
        check = _SETTINGS_VALIDATORS.get(path)
        if check is None or value is None:
            continue
        msg = check(value)
        if msg:
            errors[path] = msg
    return errors


_THREAD_PAIR = ("manager.http_threads", "manager.stream_reserve_threads")


def _settings_thread_pair_errors(clean: dict) -> dict:
    """{path: message} when the saved live-update threads would not stay below the worker threads."""
    workers_p, reserve_p = _THREAD_PAIR
    if workers_p not in clean and reserve_p not in clean:
        return {}
    snap = settings_catalog._snapshot().manager

    def _effective(path: str, attr: str) -> int:
        default = int(type(settings.manager).model_fields[attr].default)
        if path in clean:
            return default if clean[path] is None else int(clean[path])
        return int(getattr(snap, attr, default) or default)

    workers = _effective(workers_p, "http_threads")
    reserve = _effective(reserve_p, "stream_reserve_threads")
    if reserve < workers:
        return {}
    msg = (f"Live-update threads ({reserve}) must be below Worker threads ({workers}), "
           "or the live-update pool is left with a single slot")
    return {p: msg for p in _THREAD_PAIR if p in clean}


@app.route("/api/admin/settings", methods=["PUT"])
def admin_settings_put():
    deny = _require_admin()
    if deny is not None:
        return deny
    body = flask_request.get_json(silent=True) or {}
    changes = body.get("changes") or {}
    if not isinstance(changes, dict):
        return jsonify({"ok": False, "error": "changes must be an object"}), 400
    _audit_stash_settings_before(changes)
    resync = body.get("resync_ae") or []
    if not isinstance(resync, list):
        return jsonify({"ok": False, "error": "resync_ae must be a list"}), 400
    clean, errors = settings_catalog.validate_and_coerce(changes)
    for p in resync:
        e = settings_catalog.entry_for(str(p))
        if e is None or e["service"] != "both":
            errors[str(p)] = "not a shared setting"
    if not errors:
        errors = _settings_extra_errors(clean)
    if not errors:
        errors = _settings_thread_pair_errors(clean)
    if errors:
        return jsonify({"ok": False, "errors": errors}), 400
    if not clean and not resync:
        return jsonify({"ok": True, "applied": [], "restart_required": [],
                        "restart_paths": [], "errors": {}})
    local, remote = _partition_settings_changes(clean)
    # None = remove the key so the model default / inherit applies again.
    local_sets = {k: v for k, v in local.items() if v is not None}
    local_dels = [k for k, v in local.items() if v is None]
    try:
        if local_sets or local_dels:
            settings_toml_io.apply_patches(local_sets, removals=local_dels)
    except settings_toml_io.SettingsValidationError as e:
        return jsonify({"ok": False, "errors": e.errors}), 400
    except settings_toml_io.SettingsIOError as e:
        return _err_json("config file unreadable", 500, exc=e)
    for prefix, reload in _HOT_RELOADERS.items():
        if any(k.startswith(prefix) for k in local):
            reload()
    resync_sets, resync_dels = _settings_resync_values(resync)
    if resync_sets is None:
        return jsonify({"ok": False, "error": "local config file unreadable"}), 500
    remote_sets = {**resync_sets, **{k: v for k, v in remote.items() if v is not None}}
    remote_dels = resync_dels + [k for k, v in remote.items() if v is None]
    _queue_ae_pending(remote_sets, remote_dels)
    # Only an AE-bound edit pays the forward here; the retry loop owns the rest.
    ae_failed = _flush_ae_pending() if (remote_sets or remote_dels) else None
    # A failed AE forward means AE-only paths were not applied anywhere.
    applied = sorted(clean) if not ae_failed else sorted(local)
    result = {"ok": True, "applied": applied, "errors": {}}
    if ae_failed:
        result["ae_sync_failed"] = ae_failed
        result["ae_sync_pending"] = _settings_ae_pending_paths()
    elif resync:
        result["resynced"] = sorted(str(p) for p in resync)
    restart_paths = {p for p in applied if settings_catalog.entry_for(p)
                     and not settings_catalog.is_hot(p)}
    restart = settings_catalog.services_for(applied)
    if resync and not ae_failed:
        restart_paths |= {str(p) for p in resync if not settings_catalog.is_hot(str(p))}
        restart.add("alarm_engine")
    # Manager pending is derived from file drift; only the AE fallback flag
    # lives in memory.
    _SETTINGS_RESTART_PENDING.update(restart & {"alarm_engine"})
    result["restart_required"] = sorted(restart)
    result["restart_paths"] = sorted(restart_paths)
    return jsonify(result)


def _settings_resync_values(paths) -> "tuple[dict | None, list]":
    """(sets, removals) mirroring the local file for both-owned paths queued
    for an AE re-sync; a locally-unset key becomes a removal on the AE.
    (None, []) when the local file can't be read."""
    if not paths:
        return {}, []
    local_vals = settings_catalog.file_catalog_values()
    if local_vals is None:
        return None, []
    sets: dict = {}
    dels: list = []
    for p in paths:
        v = local_vals.get(str(p), settings_catalog._MISSING)
        if v is settings_catalog._MISSING:
            dels.append(str(p))
        else:
            sets[str(p)] = v
    return sets, dels


def _partition_settings_changes(clean: dict) -> tuple[dict, dict]:
    """Co-located: one shared file. Split: AE-owned paths forward to the AE's
    config API; `both` sections are written to both files."""
    topo = install_topology()
    if not topo["split"]:
        return clean, {}
    local, remote = {}, {}
    for path, value in clean.items():
        svc = settings_catalog.entry_for(path)["service"]
        if svc in ("manager", "both"):
            local[path] = value
        if svc in ("alarm_engine", "both"):
            remote[path] = value
    return local, remote


class _AeRejected(str):
    """Forward error the alarm engine answered with an HTTP rejection (won't fix itself)."""


def _forward_settings_to_ae(remote: dict, removals: "list | None" = None,
                            quiet: bool = False):
    """Returns an error string on failure (_AeRejected for an HTTP rejection), None on success/no-op."""
    if not remote and not removals:
        return None
    base = (_alarm_engine_url or "").rstrip("/")
    if not base:
        return "alarm engine URL not configured"
    try:
        r = _ae_session.put(base + "/api/alarm/admin/config",
                            json={"changes": remote,
                                  "removals": removals or []}, timeout=(3, 10))
        if r.ok:
            return None
        return _AeRejected(f"alarm engine rejected the update (HTTP {r.status_code})")
    except Exception as e:
        if quiet:
            log.debug("settings AE forward retry failed: %s", e)
        else:
            logging.exception("settings AE forward failed")
        return "alarm engine unreachable — queued; retrying in the background"


def _ae_config_failure(status: "int | None", detail: str,
                       route: str = "/api/alarm/admin/config") -> dict:
    """Reason + operator remedy for a failed AE management-API call, keyed by status.
    Every field is API-safe: nothing here derives from an exception object."""
    if status in (401, 403):
        kind = "unauthorized"
        remedy = (f"{route} accepts only [alarm_engine].management_token "
                  "— the ingest token is not a fallback there. Set the same "
                  "non-empty management_token in both hosts' config.toml, then "
                  "restart both services.")
    elif status == 404:
        kind = "unsupported"
        remedy = f"Upgrade the alarm-engine host to a build that serves {route}."
    elif status is not None:
        kind = "http"
        remedy = ("The alarm engine answered but the request failed — check "
                  "its log on that host.")
    else:
        kind = "unreachable"
        remedy = ("Check [manager].alarm_engine_url, TLS settings, the network "
                  "path, and that the alarm-engine service is running on that "
                  "host.")
    return {"kind": kind, "status": status, "detail": detail, "remedy": remedy}


def _ae_exc_phrase(e: BaseException) -> str:
    """Fixed phrase per transport failure class, so no exception-derived text
    reaches the API response."""
    rex = requests.exceptions
    if isinstance(e, rex.SSLError):
        return "TLS handshake failed"
    if isinstance(e, (rex.ConnectTimeout, rex.ReadTimeout, rex.Timeout)):
        return "the request timed out"
    if isinstance(e, (rex.MissingSchema, rex.InvalidURL)):
        return "the configured URL is not valid"
    if isinstance(e, rex.ConnectionError):
        return "the connection was refused or the host is unreachable"
    if isinstance(e, ValueError):
        return "the reply was not valid JSON"
    if isinstance(e, OSError):
        return "the connection failed"
    return "the request failed"


_AE_CONFIG_ERR_STATE: dict = {"kind": None, "ts": 0.0}
_AE_CONFIG_ERR_LOCK = threading.Lock()


def _log_ae_config_failure(reason: "dict | None") -> None:
    """Warns on the first failure and on a change of kind (60s floor when
    flapping); else every 10 min. Recovery logs once at INFO."""
    with _AE_CONFIG_ERR_LOCK:
        st = _AE_CONFIG_ERR_STATE
        if reason is None:
            if st["kind"] is not None:
                log.info("settings: alarm engine config API reachable again")
                st.update(kind=None, ts=0.0)
            return
        now = time.time()
        changed = reason["kind"] != st["kind"]
        if (changed and now - st["ts"] >= 60) or now - st["ts"] >= 600:
            log.warning("settings: alarm engine config API unavailable (%s) — %s",
                        reason["detail"], reason["remedy"])
            st.update(kind=reason["kind"], ts=now)


def _fetch_ae_settings_state() -> "tuple[dict | None, bool | None, dict | None, dict | None]":
    """(flat {dotted.path: value}, restart_pending, secrets {path: {status, digest}},
    reason) from the AE's config API; values are None and reason is set when the
    call fails."""
    base = (_alarm_engine_url or "").rstrip("/")
    if not base:
        return None, None, None, _ae_config_failure(
            None, "no alarm engine URL configured")
    r = None
    try:
        r = _ae_session.get(base + "/api/alarm/admin/config", timeout=(1, 3))
        if not r.ok:
            detail = f"HTTP {r.status_code} from {base}/api/alarm/admin/config"
            return None, None, None, _ae_config_failure(r.status_code, detail)
        data = r.json() or {}
        sections = data.get("sections") or {}
        secrets = data.get("secrets")
        if not isinstance(secrets, dict):
            secrets = None
    except Exception as e:
        # The reason carries a fixed phrase; the exception itself only ever
        # reaches the debug log, never the response. A bound response keeps
        # its real status so a 2xx-with-bad-body isn't called "unreachable".
        log.debug("settings: alarm engine config API call failed", exc_info=True)
        return None, None, None, _ae_config_failure(
            getattr(r, "status_code", None) if r is not None else None,
            f"{_ae_exc_phrase(e)} — {base}/api/alarm/admin/config")
    flat: dict = {}

    def _walk(node, prefix):
        for k, v in node.items():
            if isinstance(v, dict):
                _walk(v, f"{prefix}{k}.")
            else:
                flat[f"{prefix}{k}"] = v
    _walk(sections, "")
    pending = data.get("restart_pending")
    if pending is not None:
        _ae_health_state["restart_pending"] = bool(pending)
    return flat, (bool(pending) if pending is not None else None), secrets, None


_SELF_PROC = None


def _self_process_stats() -> dict:
    """{cpu_pct, rss_mb, ram_pct} for the manager process via psutil."""
    global _SELF_PROC
    import psutil
    if _SELF_PROC is None:
        _SELF_PROC = psutil.Process()
        _SELF_PROC.cpu_percent(None)
    rss = _SELF_PROC.memory_info().rss
    total = psutil.virtual_memory().total or 0
    return {"cpu_pct": round(_SELF_PROC.cpu_percent(None) / (psutil.cpu_count() or 1), 1), "rss_mb": round(rss / 1048576.0, 1),
            "ram_pct": round(rss / total * 100.0, 1) if total else None}


# Primes the CPU baseline so the first health poll reads a real value.
try:
    _self_process_stats()
except Exception:  # noqa: BLE001
    pass


def _host_ram_total_mb() -> "float | None":
    try:
        import psutil
        return round(psutil.virtual_memory().total / 1048576.0, 1)
    except Exception:  # noqa: BLE001
        return None


def _manager_hostname() -> str:
    """The registered host agent's hostname, else this machine's."""
    hid = agent_registry.designated_host_agent_id()
    a = agent_registry.resolve_agent_by_id(hid) if hid else None
    return str((a or {}).get("hostname") or _HOSTNAME)


def _manager_connections() -> dict:
    """Browser / agent connection + Cheroot worker counts for the flow card."""
    snap = stream_health.snapshot() or {}
    return {
        "browsers": snap.get("browser_connections") or 0,
        "agents": snap.get("agent_connections") or 0,
        "worker_threads": snap.get("worker_threads") or 0,
        "worker_threads_busy": snap.get("worker_threads_busy") or 0,
    }


# Audit actions the System Health Recent column shows (#1273): action → (title, kind).
_RECENT_ACTIONS: dict[str, tuple] = {
    "service.restart": ("{svc} restarted", "ok"),
    "agent.self-update": ("Agent updated", "ok"),
    "agent.restart": ("Agent restarted", "ok"),
    "agent.approve": ("Agent approved", "ok"),
    "agent.disable": ("Agent disabled", "ok"),
    "agent.delete": ("Agent removed", "ok"),
    "agent.push-ca": ("CA bundle pushed to agents", "ok"),
    "agent.enrollment-secret": ("Enrollment secret changed", "ok"),
    "backup.run": ("Backup ran", "ok"),
    "backup.export": ("Backup exported", "ok"),
    "backup.import-apply": ("Backup imported", "ok"),
    "jobs.failed": ("Job failed", "warn"),
    "jobs.cancel": ("Job cancelled", "ok"),
    "forecast.run": ("Forecast run", "ok"),
    "security.flood": ("Request flood on the open routes", "warn"),
}
_RECENT_PLURAL = {"Agent updated": "{n} agents updated", "Agent restarted": "{n} agents restarted",
                  "Agent approved": "{n} agents approved", "Agent removed": "{n} agents removed",
                  "Job failed": "{n} jobs failed", "Job cancelled": "{n} jobs cancelled",
                  "Backup ran": "{n} backups ran", "Backup exported": "{n} backups exported",
                  "Forecast run": "{n} forecast runs", "Manager restarted": "Manager restarted {n} times",
                  "Alarm Engine restarted": "Alarm Engine restarted {n} times"}
_RECENT_SVC = {"manager": "Manager", "alarm_engine": "Alarm Engine"}
_RECENT_WINDOW_S = 86400
_RECENT_GROUP_S = 600
_RECENT_MAX = 6
_RECENT_CACHE: dict = {"at": 0.0, "rows": []}


def _recent_agent_name(detail: dict, target) -> str:
    name = str(detail.get("agent") or target or "")
    if len(name) == 36 and name.count("-") == 4:
        a = agent_registry.resolve_agent_by_id(name)
        return str((a or {}).get("hostname") or name[:8])
    return name


def _recent_row(r) -> "dict | None":
    action = r["action"] or ""
    spec = _RECENT_ACTIONS.get(action)
    if not spec:
        return None
    title, k = spec
    # Refused anonymous attempts are not operations; skip them.
    if (r["outcome"] or "ok") == "denied" and not (r["actor"] or "") and action != "security.flood":
        return None
    if (r["actor"] or "") in _AUDIT_CFG["automated_actors"]:
        return None
    try:
        detail = json.loads(r["detail"]) if r["detail"] else {}
    except (TypeError, ValueError):
        detail = {}
    if not isinstance(detail, dict):
        detail = {}
    text = ""
    if action == "service.restart":
        title = title.format(svc=_RECENT_SVC.get(str(r["target"] or ""), "Service"))
    elif action.startswith("agent.") and action not in ("agent.push-ca", "agent.enrollment-secret"):
        text = _recent_agent_name(detail, r["target"])
    elif action in ("jobs.failed", "jobs.cancel"):
        text = str(detail.get("label") or r["target"] or "")
        if action == "jobs.failed" and detail.get("message"):
            text = f"{text} — {detail['message']}" if text else str(detail["message"])
    elif action == "security.flood":
        text = f"{int(detail.get('requests') or 0)}/min, {int(detail.get('refused') or 0)} refused"
    if (r["outcome"] or "ok") in ("denied", "error") and action not in ("jobs.failed", "security.flood"):
        title, k = title + " failed", "warn"
    return {"ts": r["ts"], "k": k, "title": title, "detail": text, "actor": str(r["actor"] or ""),
            "_action": action}


def _recent_group(rows: list) -> list:
    """Consecutive same-action rows within 10 min collapse into one row with a count."""
    out: list = []
    for row in rows:
        last = out[-1] if out else None
        if (last and last["_action"] == row["_action"] and last["_base"] == row["title"]
                and last["_t"] - _ts_epoch(row["ts"]) <= _RECENT_GROUP_S):
            last["_n"] += 1
            last["title"] = _RECENT_PLURAL.get(last["_base"], "{n} × " + last["_base"]).format(n=last["_n"])
            last["detail"] = ""
            continue
        out.append({**row, "_base": row["title"], "_n": 1, "_t": _ts_epoch(row["ts"])})
    return [{k: v for k, v in r.items() if not k.startswith("_")} for r in out[:_RECENT_MAX]]


def _ts_epoch(ts: str) -> float:
    try:
        return datetime.fromisoformat(ts).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _recent_events(now: "float | None" = None) -> list:
    """Up to six operations events from the last 24 h, newest first; cached 5 s."""
    now = time.time() if now is None else now
    if now - _RECENT_CACHE["at"] < 5.0:
        return list(_RECENT_CACHE["rows"])
    try:
        since = datetime.fromtimestamp(now - _RECENT_WINDOW_S, tz=timezone.utc).isoformat(timespec="seconds")
        rows = get_audit_db().execute(
            "SELECT ts, actor, auth, action, target, outcome, detail FROM audit_log"
            " WHERE ts >= ? AND action IN (%s) AND COALESCE(auth,'') <> 'test'"
            " ORDER BY ts DESC, id DESC LIMIT 60" % _sql_in(list(_RECENT_ACTIONS)),
            [since] + list(_RECENT_ACTIONS)).fetchall()
        parsed = [p for p in (_recent_row(r) for r in rows) if p]
        out = _recent_group(parsed)
    except Exception as e:  # noqa: BLE001 — health never fails because the audit DB is unreadable
        log.debug("recent events unavailable: %s", type(e).__name__)
        out = []
    _RECENT_CACHE.update(at=now, rows=out)
    return list(out)


def _agent_update_state(agents: list) -> dict:
    """{latest, outdated, hostnames} for approved agents behind the manager's
    bundled agent version."""
    latest = _latest_agent_version()
    hostnames = []
    for a in agents:
        if a.get("status") != "approved":
            continue
        if agent_registry.agent_update_available(a.get("version"), latest):
            hostnames.append(a.get("hostname") or (a.get("id") or ""))
    return {"latest": latest, "outdated": len(hostnames),
            "hostnames": hostnames}


_OTLP_GRACE_S = 900
_OTLP_STALE_S = 1800
_OTLP_ERROR_WINDOW_S = 900


def _otlp_advisories(otlp: dict | None, ae_uptime_s: float | None,
                     has_openclaw: bool) -> list[str]:
    """Info-level System Health notes for an OTLP exporter that is silent, stale or erroring."""
    if not otlp or not has_openclaw:
        return []
    batches = sum(int(otlp.get(k) or 0) for k in ("metric_batches", "trace_batches", "log_batches"))
    batch_age = otlp.get("last_batch_age_s")
    error_age = otlp.get("last_error_age_s")
    out: list[str] = []
    if batches == 0:
        if isinstance(ae_uptime_s, (int, float)) and ae_uptime_s >= _OTLP_GRACE_S:
            out.append(f"OpenClaw is set up but the alarm engine has received no OTLP data in "
                       f"{ae_uptime_s / 60:.0f} min — check the exporter's endpoint and "
                       "that it trusts the engine's TLS certificate")
    elif isinstance(batch_age, (int, float)) and batch_age >= _OTLP_STALE_S:
        out.append(f"No OTLP data has reached the alarm engine for {batch_age / 60:.0f} min "
                   "— the OpenClaw exporter may have stopped sending")
    if isinstance(error_age, (int, float)) and error_age < _OTLP_ERROR_WINDOW_S:
        errs = int(otlp.get("parse_errors") or 0) + int(otlp.get("write_errors") or 0)
        out.append(f"The alarm engine rejected OTLP data in the last {_OTLP_ERROR_WINDOW_S // 60} min "
                   f"({errs} error{'' if errs == 1 else 's'} since it started) — see the alarm engine log")
    return out


@app.route("/api/admin/system-health", methods=["GET"])
def admin_system_health():
    """One-shot health snapshot for the admin tab's System Health card.
    Aggregates service reachability + data-flow freshness + flag state
    so the operator gets a single panel that surfaces choke points."""
    deny = _require_admin()
    if deny is not None:
        return deny

    now = time.time()
    topo = install_topology()
    health: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "manager": {
            "ok": True,
            "version": __version__,
            "uptime_s": round(now - _manager_startup_ts, 1),
            # SSE stream pool: active/limit + peak high-water + refusals since
            # boot. peak==limit or refusals>0 means streams hit the cap and got
            # 503'd (the browser "Stream error"), even after it self-heals.
            "streams": stream_pool.POOL.stats(),
            "connections": _manager_connections(),
            "push_subscriptions": companion.subscription_count(),
            "ws_relay": _ws_relay_state["status"],
            "process": None,
            "hostname": _manager_hostname(),
            "ram_total_mb": _host_ram_total_mb(),
        },
        "services": [],
        "agents": [],
        "data_flow": {},
        "warnings": [],
        # Whether the AE runs on this host (unit file or brew keg) — gates the
        # AE restart button in the admin tab.
        "ae_local": topo["ae_local_unit"],
        # Containerized control plane: the AE restart button is enabled too (the
        # manager restarts the sibling AE container via its self-restart API).
        "containerized": _CONTAINERIZED,
        # The AE restart button is always offered (#764); split installs go
        # through the AE's own self-restart API instead of systemctl.
        "ae_restart": {
            "available": True,
            "via": "systemctl" if topo["ae_local_unit"] else "self-restart",
        },
    }
    try:
        health["manager"]["process"] = _self_process_stats()
    except Exception as e:  # noqa: BLE001
        log.debug("manager process stats unavailable: %s", type(e).__name__)

    # ── Alarm engine reachability (cheap GET) ──
    # Anti-flap: track consecutive failures. A single slow /health response
    # under load (InfluxDB query spike) shouldn't flip the dashboard to DOWN
    # if the next poll succeeds. Only emit the "unreachable" warning after
    # two consecutive failures — covers transient slowness without hiding a
    # real outage for long (next 20s frontend poll catches it).
    ae_url = _alarm_engine_url or ""
    ae_flow: dict = {"ae_ingest_points_per_s": None, "influx_writes_per_s": None}
    ae_otlp: dict | None = None
    ae_uptime_s: float | None = None
    if ae_url:
        try:
            t0 = time.perf_counter()
            r = _ae_session.get(ae_url.rstrip("/") + "/health", timeout=5)
            dur = (time.perf_counter() - t0) * 1000
            ae_ok = r.ok
            try:
                info = r.json() if r.ok else {}
            except Exception:
                info = {}
            _ae_health_state["consecutive_failures"] = 0
            # "degraded" = engine up, InfluxDB not connected (#1233); still a live engine.
            _ae_state = info.get("status") if isinstance(info, dict) else None
            ae_up = ae_ok and _ae_state in ("ok", "degraded")
            if ae_up:
                _ae_health_state["last_ok_at"] = datetime.now(timezone.utc).isoformat()
                if isinstance(info.get("restart_pending"), bool):
                    _ae_health_state["restart_pending"] = info["restart_pending"]
            # AE TLS state surfaces in the admin tab. components.tls is set by
            # the AE launcher: enabled=true + active=true → serving HTTPS;
            # enabled=true + active=false → cert missing (error in payload).
            _comps = (info.get("components") or {}) if isinstance(info, dict) else {}
            _tls_info = _comps.get("tls")
            # Auth posture (#828): what the AE enforces, whether the bearer this
            # process actually sends was accepted, and whether one is sent at all.
            _auth_status = info.get("auth") if isinstance(info, dict) else None
            _auth_raw = _comps.get("auth") if isinstance(_comps.get("auth"), dict) else None
            _auth_detail = _auth_raw or {}
            _bearer_sent = bool(_ae_session.headers.get("Authorization"))
            health["services"].append({
                "name": "alarm_engine",
                "ok": ae_up,
                "state": _ae_state,
                "url": ae_url,
                "latency_ms": round(dur, 1),
                "status_code": r.status_code,
                "tls": _tls_info,
                "tls_role_checked": _ae_role_locked(),
                "version": info.get("version") if isinstance(info, dict) else None,
                "uptime_s": info.get("uptime_s") if isinstance(info, dict) else None,
                # Passed through from the AE /health payload.
                "rule_eval_ms": _comps.get("rule_eval_last_cycle_ms"),
                "ingest_points_per_s": info.get("ingest_points_per_s"),
                "active_alerts": info.get("active_alerts"),
                "otlp": _comps.get("otlp") if isinstance(_comps.get("otlp"), dict) else None,
                "process": _comps.get("process") if isinstance(_comps.get("process"), dict) else None,
                "auth": _auth_status,
                "auth_detail": _auth_raw,
                "bearer_configured": _bearer_sent,
                "last_ok_at": _ae_health_state["last_ok_at"],
                "consecutive_failures": _ae_health_state["consecutive_failures"],
            })
            _remedy = "(Admin → Settings → Alarm engine)"
            if _auth_status == "open" and _auth_detail.get("open_on_network", True):
                health["warnings"].append(
                    "alarm engine auth open: no management_token or ingest_token on the engine — "
                    "set the same [alarm_engine].management_token on both hosts " + _remedy)
            elif _auth_status == "enforced" and not _bearer_sent:
                _key = ("ingest_token" if _auth_detail.get("management") == "ingest_token"
                        else "management_token")
                health["warnings"].append(
                    f"alarm engine auth: the manager sends no token — set [alarm_engine].{_key} "
                    "to the engine's value and restart the manager " + _remedy)
            elif _auth_status == "enforced" and _auth_detail.get("bearer_ok") is False:
                health["warnings"].append(
                    "alarm engine auth: the engine rejects the manager's token — the two hosts' "
                    "[alarm_engine].management_token values differ; set the same value on both "
                    "and restart the manager " + _remedy)
            if ae_ok and isinstance(_comps.get("otlp"), dict):
                ae_otlp = _comps["otlp"]
                ae_uptime_s = info.get("uptime_s")
            ae_flow.update({
                "ae_ingest_points_per_s": info.get("ingest_points_per_s"),
                "influx_writes_per_s": info.get("influx_writes_per_s"),
            })
            # Surface tls_enabled-but-missing-cert as a top-level warning so the
            # admin tab can flag it prominently (matches the user spec: "error
            # ... also displayed in the admin tab").
            if isinstance(_tls_info, dict) and _tls_info.get("enabled") and not _tls_info.get("active"):
                err = _tls_info.get("error") or "alarm engine TLS enabled but inactive"
                health["warnings"].append(f"alarm engine TLS: {err}")
            # Influx state piggybacks on the alarm engine /health payload —
            # components.influxdb is "connected" when reachable.
            comps = _comps
            influx_ok = comps.get("influxdb") == "connected"
            health["services"].append({
                "name": "influxdb",
                "ok": influx_ok,
                "via": "alarm_engine",
                "state": comps.get("influxdb", "unknown"),
                "version": comps.get("influxdb_version"),
                "ping_ms": comps.get("influxdb_ping_ms"),
                "writes_per_s": info.get("influx_writes_per_s"),
            })
            if not ae_ok:
                health["warnings"].append(f"alarm engine returned HTTP {r.status_code}")
            elif _ae_state == "degraded":
                health["warnings"].append(
                    f"InfluxDB {comps.get('influxdb', 'not connected')} — metric history is not being stored")
        except Exception as e:
            _ae_health_state["consecutive_failures"] += 1
            sustained = _ae_health_state["consecutive_failures"] >= 2
            log.warning("system-health: alarm engine probe failed: %s: %s", type(e).__name__, e)
            health["services"].append({
                "name": "alarm_engine",
                "ok": not sustained,
                "url": ae_url,
                "error": type(e).__name__ if sustained else "slow probe (transient)",
                "last_ok_at": _ae_health_state["last_ok_at"],
                "consecutive_failures": _ae_health_state["consecutive_failures"],
            })
            health["services"].append({
                "name": "influxdb",
                "ok": not sustained,
                "via": "alarm_engine (unreachable)" if sustained else "alarm_engine (slow)",
            })
            if sustained:
                health["warnings"].append(f"alarm engine unreachable: {type(e).__name__}")
    else:
        health["services"].append({"name": "alarm_engine", "ok": False, "error": "ALARM_ENGINE_URL not configured",
                                    "last_ok_at": _ae_health_state["last_ok_at"],
                                    "consecutive_failures": _ae_health_state["consecutive_failures"]})
        health["warnings"].append("ALARM_ENGINE_URL not configured")

    # ── Agent fleet ──
    data = agent_registry.load_agents()
    primary_llama_id = (data.get("global") or {}).get("primary_llama_id")
    primary_lms_id   = (data.get("global") or {}).get("primary_lms_id")
    # Whether the registry contains AT LEAST ONE approved agent advertising
    # each capability. Used below to suppress 'no push yet' warnings on a
    # fresh install — until an agent of that type is approved, the absence
    # of metrics is expected, not an alert condition.
    _approved_caps = [
        (a.get("capabilities") or {})
        for a in (data.get("agents") or {}).values()
        if a.get("status") == "approved"
    ]
    has_llama_agent = any(c.get("llama") for c in _approved_caps)
    has_lms_agent   = any(c.get("lms")   for c in _approved_caps)
    has_vllm_agent  = any(c.get("vllm")  for c in _approved_caps)
    has_openclaw = any(c.get("openclaw") for c in _approved_caps)
    for aid, agent in data.get("agents", {}).items():
        liveness = agent_registry.agent_liveness(agent)
        last_hb = agent.get("last_heartbeat")
        age = None
        if last_hb:
            try:
                age = (datetime.now(timezone.utc) - datetime.fromisoformat(last_hb)).total_seconds()
            except Exception:
                age = None
        bind = agent.get("bind_url") or ""
        cert_issued = agent.get("last_cert_issued_at")
        if bind.startswith("https://"):
            tls_state = "tls"
        elif cert_issued:
            tls_state = "pending"
        else:
            tls_state = "http"
        # Bidirectional TLS state for the admin tab indicator. Manager→agent is
        # https whenever bind_url is https (and the agent is serving TLS);
        # agent→manager is whatever the agent reported on its last heartbeat
        # (control_channel_tls). "both" = ↔ in the UI, "in" = manager→agent only,
        # "out" = agent→manager only (rare), "none" = plain HTTP both ways.
        mgr_to_agent_tls = bind.startswith("https://")
        agent_to_mgr_tls = bool((agent.get("last_heartbeat_data") or {}).get("control_channel_tls"))
        if mgr_to_agent_tls and agent_to_mgr_tls:
            tls_direction = "both"
        elif mgr_to_agent_tls:
            tls_direction = "in"
        elif agent_to_mgr_tls:
            tls_direction = "out"
        else:
            tls_direction = "none"
        health["agents"].append({
            "id": aid[:8],
            "hostname": agent.get("hostname"),
            "version":  agent.get("version"),
            "role":     agent.get("role"),
            "status":   agent.get("status"),
            "liveness": liveness,
            "last_heartbeat_age_s": round(age, 1) if age is not None else None,
            "is_primary_llama": aid == primary_llama_id,
            "is_primary_lms":   aid == primary_lms_id,
            "tls": tls_state,
            "tls_direction": tls_direction,
            "control_channel_tls": agent_to_mgr_tls,
            "cert_issued_at": cert_issued,
            "tls_role_checked": bool(agent.get("tls_role_checked_at")),
            "bind_url": bind or None,
        })

    health["warnings"].extend(agent_registry.role_warnings(list(data.get("agents", {}).values())))

    # ── Data flow ──
    host_last_seen = _primary_llama_last_seen()
    host_age = round(now - host_last_seen, 1) if host_last_seen else None
    host_agent_id = _primary_llama_agent_id()

    lms_last_seen = _primary_lms_last_seen()
    lms_age = round(now - lms_last_seen, 1) if lms_last_seen else None

    vllm_last_seen = _primary_vllm_last_seen()
    vllm_age = round(now - vllm_last_seen, 1) if vllm_last_seen else None

    primary_llama_push_ok = bool(host_age is not None and host_age < 60)
    primary_lms_push_ok = bool(lms_age is not None and lms_age < 30)
    primary_vllm_push_ok = bool(vllm_age is not None and vllm_age < 30)

    health["data_flow"] = {
        "primary_llama_push": {
            "ok": primary_llama_push_ok,
            "agent_id": (host_agent_id or "")[:8] if host_agent_id else None,
            "age_s": host_age,
            "has_agent": has_llama_agent,
        },
        "primary_lms_push": {
            "ok": primary_lms_push_ok,
            "age_s": lms_age,
            "has_agent": has_lms_agent,
        },
        "primary_vllm_push": {
            "ok": primary_vllm_push_ok,
            "age_s": vllm_age,
            "has_agent": has_vllm_agent,
        },
        "manager_to_alarm_forwarding": {
            "active": False,
            "reason": "agent forwards directly to alarm engine",
        },
    }

    # ── Derive warnings ──
    if has_llama_agent and not primary_llama_id:
        health["warnings"].append("no default llama agent set — the dashboard has no default host to show (pushes are still stored per-agent)")
    if has_llama_agent and host_age is None:
        health["warnings"].append("no host-metrics push received yet (primary llama agent may not be running)")
    if host_age is not None and host_age > 60:
        health["warnings"].append(f"primary llama host-metrics push is stale ({host_age:.0f}s old)")
    if has_lms_agent and lms_age is not None and lms_age > 30:
        health["warnings"].append(f"LMS push is stale ({lms_age:.0f}s old)")
    if has_vllm_agent and vllm_age is not None and vllm_age > 30:
        health["warnings"].append(f"vLLM push is stale ({vllm_age:.0f}s old)")
    down_agents = [a for a in health["agents"] if a["status"] == "approved" and a["liveness"] == "down"]
    if down_agents:
        health["warnings"].append(f"{len(down_agents)} approved agent(s) down: " + ", ".join(a["hostname"] or a["id"] for a in down_agents))

    if ae_otlp is not None and not has_openclaw:
        with best_effort("system health: openclaw proxy lookup"):
            has_openclaw = proxies.resolve_proxy_target("openclaw") is not None
    health["advisories"] = []
    with best_effort("system health: OTLP advisories"):
        health["advisories"] = _otlp_advisories(ae_otlp, ae_uptime_s, has_openclaw)

    _cert_warn_within_days = 14
    _now = datetime.now(timezone.utc)
    for aid, reg in (data.get("agents") or {}).items():
        if reg.get("status") != "approved":
            continue
        hb_data = reg.get("last_heartbeat_data") or {}
        exp_iso = hb_data.get("tls_expires_at")
        if not exp_iso:
            continue
        with best_effort("system health: agent TLS cert expiry check"):
            exp = datetime.fromisoformat(str(exp_iso).replace("Z", "+00:00"))
            remaining_days = (exp - _now).total_seconds() / 86400.0
            host = reg.get("hostname") or aid[:8]
            if remaining_days < 0:
                health["warnings"].append(
                    f"agent {host} TLS cert EXPIRED ({-remaining_days:.0f}d ago)"
                )
            elif remaining_days < _cert_warn_within_days:
                health["warnings"].append(
                    f"agent {host} TLS cert expires in {remaining_days:.0f}d (auto-rotation may be stuck)"
                )

    # Also surveil the manager's own TLS server cert when MANAGER_TLS_PORT is on.
    _custom_pair = _custom_manager_tls_files(quiet=True)
    _tls_checks = [("manager TLS cert", DATA_DIR / "manager-tls.crt",
                    "restart manager to reissue", "will auto-reissue on next restart")]
    if _custom_pair:
        _tls_checks.append(("operator TLS cert", _custom_pair[0],
                            "replace the configured cert/key files",
                            "renew and replace the configured cert/key files"))
    for _label, _crt_path, _expired_fix, _soon_fix in _tls_checks:
        if not _crt_path.is_file():
            continue
        with best_effort(f"system health: {_label} expiry check"):
            from cryptography import x509 as _x509_warn
            cur = _x509_warn.load_pem_x509_certificate(_crt_path.read_bytes())
            remaining_days = (cur.not_valid_after_utc - _now).total_seconds() / 86400.0
            if remaining_days < 0:
                health["warnings"].append(
                    f"{_label} EXPIRED ({-remaining_days:.0f}d ago) — {_expired_fix}"
                )
            elif remaining_days < _cert_warn_within_days:
                health["warnings"].append(
                    f"{_label} expires in {remaining_days:.0f}d — {_soon_fix}"
                )

    _sp = stream_pool.POOL.stats()
    _sp_fix = ("close unused dashboards, or raise manager.http_threads / lower "
               "manager.stream_reserve_threads for more slots")
    if _sp["active"] >= _sp["limit"]:
        health["warnings"].append(
            f"SSE stream pool full: active={_sp['active']}/{_sp['limit']} — new streams "
            f"get 503 ('Stream error') until a stream closes; {_sp_fix}")
    elif _sp["refusals_recent"] > 0:
        _n = _sp["refusals_recent"]
        health["warnings"].append(
            f"SSE stream pool refused {_n} stream{'s' if _n != 1 else ''} in the last "
            f"{int(stream_pool.REFUSAL_WINDOW_S // 60)} min (active={_sp['active']}/{_sp['limit']}, "
            f"peak={_sp['peak']}, refusals since start={_sp['refusals']}) — {_sp_fix}")

    try:
        summ = _jobs_service.summary()
        rows = [_jobs_service.view(r, role="admin", user="") for r in _jobs_service.live(8)]
        failed = _jobs_service.failed_recent(20)
        health["jobs"] = {**summ, "rows": rows, "more": max(0, summ["queued"] + summ["running"] - len(rows)),
                          "failed": [{"id": r["id"], "label": r["label"], "message": r.get("message") or "failed",
                                      "resolved": r.get("resolved")} for r in failed]}
        for r in failed:
            health["warnings"].append(f"job failed: {r['label']} — {r.get('message') or 'failed'}")
    except Exception as _e:  # noqa: BLE001 — health never fails because the ledger is unreadable
        log.debug("system-health jobs block failed: %s", type(_e).__name__)
        health["jobs"] = {"queued": 0, "running": 0, "failed_24h": 0, "next_due": None, "rows": [], "more": 0, "failed": []}

    health["flow"] = {
        "agent_pushes_per_s": round(_AGENT_PUSH_RATE.per_s(now), 2),
        "ae_ingest_points_per_s": ae_flow["ae_ingest_points_per_s"],
        "influx_writes_per_s": ae_flow["influx_writes_per_s"],
        "history_req_per_s": round(_HISTORY_REQ_RATE.per_s(now), 2),
    }
    _anon = auth.anon_request_stats()
    health["flow"]["anon_req_per_min"] = _anon["anon_requests_per_min"]
    health["flow"]["anon_refused_per_min"] = _anon["anon_refused_per_min"]
    health["flow"]["anon_budget_per_min"] = auth._anon_budget_limit()
    if _anon["anon_refused_per_min"]:
        health["warnings"].append(
            f"open routes: {_anon['anon_refused_per_min']} of {_anon['anon_requests_per_min']} requests "
            f"refused in the last minute (budget {auth._anon_budget_limit()}/min) — a flood on registration, "
            "status checks or the login page; see the manager node")
    health["agent_update"] = _agent_update_state(health["agents"])
    # Services whose saved settings only apply after a restart.
    health["restart_pending"] = _settings_restart_pending(
        settings_catalog.file_catalog_values(), _ae_health_state.get("restart_pending"))

    health["recent"] = _recent_events(now)
    health["overall"] = "ok" if not health["warnings"] else ("warn" if all("stale" not in w and "unreachable" not in w and "down" not in w for w in health["warnings"]) else "down")
    return jsonify(health)


@app.route("/api/admin/stream-stats", methods=["GET"])
def admin_stream_stats():
    """Live SSE-stream + connection health for the Manager-tab card: manager
    pool active/peak/refusals, Cheroot worker threads + backlog, browser/agent
    connection counts, and each agent's /status streams. Cached snapshot
    refreshed by the stream-health loop; the same numbers go to the alarm
    engine as manager_streams/agent_streams for rule-based alerting."""
    deny = _require_admin()
    if deny is not None:
        return deny
    _anon = auth.anon_request_stats()
    return jsonify({**stream_health.snapshot(),
                    "anon_requests_per_min": _anon["anon_requests_per_min"],
                    "anon_refused_per_min": _anon["anon_refused_per_min"],
                    "anon_budget_per_min": auth._anon_budget_limit()})


# Cache for AE + InfluxDB versions. Both endpoints are cheap but we
# poll /api/agents on a 5s interval from the admin tab, so collapse to
# one probe per TTL window.
_infra_version_cache: dict = {"at": 0.0, "ae": None, "influxdb": None}
_INFRA_VERSION_TTL_S = 30.0


def _refresh_infra_versions() -> None:
    now = time.time()
    if now - _infra_version_cache["at"] < _INFRA_VERSION_TTL_S:
        return
    _infra_version_cache["at"] = now
    # AE /health also reports the InfluxDB version it just pinged.
    # Prefer that — on split installs the manager often can't reach
    # InfluxDB directly (firewall: only the AE host is allowed), so a
    # direct /ping from here would fail even though Influx is healthy.
    if _alarm_engine_url:
        with best_effort("infra versions: probe AE health"):
            r = _ae_session.get(f"{_alarm_engine_url.rstrip('/')}/health", timeout=2)
            if r.ok:
                body = r.json() or {}
                _infra_version_cache["ae"] = body.get("version")
                ix_v = (body.get("components") or {}).get("influxdb_version")
                if ix_v:
                    _infra_version_cache["influxdb"] = ix_v
    # Fallback: only try the direct /ping when AE didn't tell us
    # (older AE without influxdb_version, or AE itself is down).
    if not _infra_version_cache.get("influxdb"):
        ix_host = settings.influxdb.host
        ix_port = settings.influxdb.port
        if ix_host:
            with best_effort("infra versions: probe InfluxDB ping"):
                r = requests.get(f"http://{ix_host}:{ix_port}/ping", timeout=2)
                v = r.headers.get("X-Influxdb-Version")
                if v:
                    _infra_version_cache["influxdb"] = v





# ---------------------------------------------------------------------------
# agent proxy infrastructure
# ---------------------------------------------------------------------------

# Manager-only HMAC secret; agents get only a per-agent key derived from it.
MANAGER_SECRET_FILE = DATA_DIR / "manager_signing_key"

_pki_module = None  # backend._pki module, imported lazily
_pki_ca = None      # tuple (cert, key) once loaded


def _pki_ensure_ca():
    """Lazy-load _pki and return (ca_cert, ca_key, module).

    Returning the module alongside the CA collapses what used to be a
    two-callable pattern (`ensure_ca()` + a separate `module_getter()`)
    into one call — every cert issuer needs the CA AND the signing
    helpers from the module, and splitting them across two reads leaks
    the loader's `_pki_module is None` ordering into every caller.
    """
    global _pki_module, _pki_ca
    if _pki_module is None:
        import importlib.util as _il
        _pki_path = Path(__file__).resolve().parent / "_pki.py"
        _spec = _il.spec_from_file_location("_pki", _pki_path)
        _pki_local = _il.module_from_spec(_spec)
        _spec.loader.exec_module(_pki_local)  # type: ignore[union-attr]
        _pki_module = _pki_local
    if _pki_ca is None:
        cert, key = _pki_module.load_or_create_ca(DATA_DIR)
        _pki_ca = (cert, key)
    return (_pki_ca[0], _pki_ca[1], _pki_module)


_MANAGER_SECRET_LOCK = threading.Lock()
_MANAGER_SECRET_CACHE: dict = {}  # {"bytes": secret} once minted/read


def _manager_secret() -> bytes:
    """Persistent HMAC secret, cached after first read; a losing concurrent minter adopts the on-disk value."""
    cached = _MANAGER_SECRET_CACHE.get("bytes")
    if cached:
        return cached
    with _MANAGER_SECRET_LOCK:
        cached = _MANAGER_SECRET_CACHE.get("bytes")
        if cached:
            return cached
        try:
            b = MANAGER_SECRET_FILE.read_bytes()
        except FileNotFoundError:
            b = None
        if not b:
            b = _mint_manager_secret(replace_empty=b is not None)
        _MANAGER_SECRET_CACHE["bytes"] = b
        return b


def _mint_manager_secret(replace_empty: bool) -> bytes:
    """Write a fresh secret via O_EXCL temp + hard-link publish; returns whatever ends up on disk."""
    MANAGER_SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
    for stale in MANAGER_SECRET_FILE.parent.glob(f".{MANAGER_SECRET_FILE.name}.*.tmp"):
        stale.unlink(missing_ok=True)  # leftovers from a mint killed mid-way
    fd, tmp = tempfile.mkstemp(dir=str(MANAGER_SECRET_FILE.parent),
                               prefix=f".{MANAGER_SECRET_FILE.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(os.urandom(32))
            fh.flush()
            os.fsync(fh.fileno())
        try:
            if replace_empty:
                os.replace(tmp, MANAGER_SECRET_FILE)
            else:
                os.link(tmp, MANAGER_SECRET_FILE)  # exclusive publish; loser re-reads
            log.info("generated manager HMAC secret at %s", MANAGER_SECRET_FILE)
        except FileExistsError:
            pass  # another minter published first; its bytes are read back below
        except OSError:  # hard links unsupported here: plain rename
            os.replace(tmp, MANAGER_SECRET_FILE)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass  # already renamed into place
    try:
        os.chmod(MANAGER_SECRET_FILE, 0o600)
    except OSError:
        pass  # best-effort; the file was created 0600
    return MANAGER_SECRET_FILE.read_bytes()


# Sign Flask session cookies with a SECOND, ephemeral secret regenerated on
# every process start. Restarting the manager therefore invalidates every
# browser session and forces every operator to log in again — desired so a
# leaked or shared cookie can be revoked by `systemctl restart`. The stream-
# token / heartbeat HMAC keeps using the persistent _manager_secret() so
# agents don't have to reload it cold on every manager restart (they pick up
# changes within one heartbeat anyway, but in-memory churn here would race
# with the heartbeat cadence and break SSE/PTY tokens for ~60s post-restart).
_SESSION_SECRET = os.urandom(32)
app.secret_key = _SESSION_SECRET
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(
        days=max(1, int(settings.manager.auth.session_lifetime_days))),
)



# Wire auth + agent_registry into the Flask app. Has to wait until here
# because the shared dep callables (manager_secret, alarm_engine_url, the
# proxy flag reader, the PKI lazy-loader, set_llama_awake / get_interval,
# the infra-version cache, etc.) are all defined earlier in this file.
# Build the app_context.Context once and hand the same instance to both
# modules so neither has to re-thread the 9 cross-module shared deps —
# only their module-specific kwargs stay on the register_*/set_deps
# signatures. agent_registry.agent_by_token / bearer_from_request are
# captured by direct reference at register_auth time (snapshot at startup,
# invoked at request time); they're safe to use as kwargs here because
# agent_registry's module-level definitions don't depend on its _deps
# being populated yet — only the callsites inside the request lifecycle do.
#
# A note on the lambda wrappers below: `alarm_engine_url=lambda: _alarm_engine_url`
# and `agent_admin_allow=lambda: list(_AGENT_ADMIN_ALLOW)` are load-bearing —
# they wrap mutable module-level state (a string flipped http→https at
# manager-TLS startup; a CIDR list editable via the admin tab) into the
# Callable[..., ...] contract declared on Context. `manager_secret=_manager_secret`
# is bare because _manager_secret is already a function. Don't "simplify"
# either by collapsing the patterns: dropping a lambda would pass a value
# where Context's type contract expects a getter, crashing every consumer.
import app_context  # type: ignore[import-not-found]  # sibling module; script dir is on sys.path
import proxies      # type: ignore[import-not-found]  # sibling; PR M4
ctx = app_context.Context(
    settings=settings,
    data_dir=DATA_DIR,
    version=__version__,
    require_admin=_require_admin,
    admin_ip_allowed=_admin_ip_allowed,
    agent_admin_allow=lambda: list(_AGENT_ADMIN_ALLOW),
    alarm_engine_url=lambda: _alarm_engine_url,
    manager_secret=_manager_secret,
    ae_session=_ae_session,
    on_user_deleted=delete_user_layout,
)
auth.register_auth(
    app,
    ctx,
    config_path=CONFIG_PATH,
    agent_by_token=agent_registry.agent_by_token,
    bearer_from_request=agent_registry.bearer_from_request,
    brand_palette=_brand_palette,
    brand_logo_svg=_brand_logo_svg,
)


def _manager_public_hosts() -> list[str]:
    """Operator-configured extra cert-SAN hosts (getattr-guarded for old config)."""
    raw = getattr(settings.manager, "public_hosts", None) or []
    return [str(h).strip() for h in raw if str(h).strip()]


agent_registry.set_deps(
    ctx,
    request_host_no_port=_request_host_no_port,
    rewrite_loopback_host=_rewrite_loopback_host,
    manager_public_hosts=_manager_public_hosts,
    set_llama_awake=set_llama_awake,
    get_interval=get_interval,
    latest_agent_version=_latest_agent_version,
    refresh_infra_versions=_refresh_infra_versions,
    infra_version_get=lambda k: _infra_version_cache.get(k),
    hostname=_HOSTNAME,
    loopback_hosts=_LOOPBACK_HOSTS,
    pki_ensure_ca=_pki_ensure_ca,
)
agent_registry.register_routes(app)
import open_connections  # type: ignore[import-not-found]  # sibling; #1555
import direct_streams  # type: ignore[import-not-found]  # sibling; #1561
import terminal  # type: ignore[import-not-found]  # sibling; PR M3
terminal.register_routes(app, ctx)
proxies.register_routes(
    app, ctx,
    repo_root=_REPO_ROOT_PATH,
    install_topology=install_topology,
    request_host_no_port=_request_host_no_port,
    rewrite_loopback_host=_rewrite_loopback_host,
    request_is_https=_request_is_https,
    wss_bridge_port=_wss_bridge_port,
    ws_ticket=lambda path: _issue_ws_ticket(path=path),
    listener_kind=_listener_kind,
    tool_frame_ancestors=_tool_frame_ancestors,
)
import openclaw  # type: ignore[import-not-found]  # sibling; PR M5
openclaw.register_routes(app, ctx)
model_profiles.register_routes(app, ctx, profiles_path=DATA_DIR / "model_profiles.json")
lms_load_prefs.configure(DATA_DIR / "lms_load_prefs.json")
import gateway  # type: ignore[import-not-found]  # sibling; #214
gateway.register_routes(app, ctx)
import store_reconcile  # type: ignore[import-not-found]  # sibling; #1009


def _refresh_model_index_blocking() -> None:
    gateway._refresh_model_index_async()
    gateway._await_model_index(store_reconcile.INDEX_WAIT_S)


_store_reconciler = store_reconcile.Reconciler(
    model_profiles.STORE, load_aliases, save_aliases, agent_registry.load_agents,
    gateway._index_snapshot, refresh_index=_refresh_model_index_blocking, aliases_lock=_aliases_lock)
agent_registry.on_agent_deleted = _store_reconciler.on_agent_deleted


@app.route("/api/admin/stores/leftovers", methods=["GET"])
def admin_stores_leftovers():
    """Saved profiles and names that no longer match a registered agent or a model it reports."""
    deny = _require_admin()
    if deny is not None:
        return deny
    if flask_request.args.get("refresh"):
        _refresh_model_index_blocking()
        return jsonify({"ok": True, **_store_reconciler.run("operator check")})
    return jsonify({"ok": True, **_store_reconciler.leftovers()})


@app.route("/api/admin/stores/clean", methods=["POST"])
def admin_stores_clean():
    """Removes the selected leftovers: {"all": true} or {"agents", "models", "aliases"} lists."""
    deny = _require_admin()
    if deny is not None:
        return deny
    body = flask_request.get_json(force=True, silent=True)
    if not isinstance(body, dict) or not (body.get("all") or any(
            isinstance(body.get(k), list) for k in ("agents", "models", "aliases"))):
        return _err_json("selection required", 400)
    return jsonify({"ok": True, **_store_reconciler.clean(body)})


@app.route("/api/admin/gateway/flow", methods=["GET"])
def admin_gateway_flow():
    """Live clients → gateway → hosts picture for the Routing tab's card."""
    deny = _require_admin()
    if deny is not None:
        return deny
    return jsonify(gateway.flow_payload())


@app.route("/api/admin/gateway", methods=["PUT"])
def admin_gateway_put():
    """Turn the inference gateway on/off. Written through the settings path
    and hot-reloaded, so /api/gateway/v1 flips without a restart."""
    deny = _require_admin()
    if deny is not None:
        return deny
    body = flask_request.get_json(silent=True) or {}
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        return jsonify({"ok": False, "error": "enabled must be true or false"}), 400
    try:
        settings_toml_io.apply_patches({"manager.gateway.enabled": enabled})
    except settings_toml_io.SettingsValidationError as e:
        return jsonify({"ok": False, "errors": e.errors}), 400
    except settings_toml_io.SettingsIOError as e:
        return _err_json("config file unreadable", 500, exc=e)
    _gateway_reload_config()
    return jsonify({"ok": True, "enabled": gateway._gw_enabled()})


report_card.register_routes(app, ctx, db_path=str(DB_PATH))
tool_activity.configure(
    agent_for=agent_registry.resolve_agent_by_id,
    agent_call=lambda m, a, p, **kw: agent_registry.agent_request(
        m, a, p, headers={"Authorization": f"Bearer {a.get('token') or ''}"}, **kw)[0],
    reportcard_active=report_card.active_agents,
)
energy.register_routes(app, ctx, db_path=str(ENERGY_DB_PATH), primary_agent=lambda: _request_agent("llama"))
model_meta.register_routes(app, ctx, db_path=str(DB_PATH), read_ini=_read_ini)
draft_candidates.register_routes(app, ctx, db_path=str(DB_PATH), read_ini=_read_ini)


def _fleet_hosts(provider: "str | None" = "llama") -> list:
    """Approved bench-capable agents for the fleet host picker; None = llama, LM Studio and vLLM hosts together."""
    if provider is None:
        return _fleet_hosts("llama") + _fleet_hosts("lms") + _fleet_hosts("vllm")
    out = []
    spec = providers.get(provider)
    cap_key = spec.capability_key if spec else provider
    now = time.time()
    for aid, a in (agent_registry.load_agents().get("agents") or {}).items():
        if a.get("status") != "approved" or not (a.get("capabilities") or {}).get(cap_key):
            continue
        wrap = provider_state.STORE.get(provider, aid) or {}
        last_seen = float(wrap.get("last_seen") or 0)
        sample = wrap.get("sample") or {}
        row = {"agent_id": aid, "hostname": a.get("hostname"), "provider": provider,
               "online": bool(last_seen) and (now - last_seen) < (spec.online_threshold_s if spec else 30.0)}
        if provider == "lms":
            # LM Studio hosts hold several models; the ps rows name every loaded instance.
            ids = [str(r.get("identifier") or r.get("model") or "") for r in (sample.get("ps") or []) if isinstance(r, dict)]
            ids = [i for i in ids if i]
            row.update({"model": ids[0] if ids else None, "models": ids, "state": "awake" if ids else "idle"})
        elif provider == "vllm":
            v = sample.get("vllm") or {}
            ids = [str(i) for i in (v.get("models") or []) if i]
            running = v.get("state") == "running"
            row.update({"model": (v.get("model") if running else None) or (ids[0] if (running and ids) else None),
                        "models": ids if running else [], "state": "awake" if running else "idle"})
        else:
            llama = sample.get("llama") or {}
            row.update({"model": providers.llama.clean_display_model(llama.get("model")), "state": llama.get("state")})
        out.append(row)
    return out


def _fleet_run_on_agent(agent_id: str, body: dict, provider: str = "llama"):
    """Start a live-bench run on one agent, for a fleet job."""
    spec = providers.get(provider)
    agent = agent_registry.resolve_agent_by_id(agent_id, capability=spec.capability_key if spec else provider)
    if not agent:
        return False, "unknown agent"
    resp, _tried, err = agent_registry.agent_request(
        "POST", agent, f"/{provider}/bench/live/run", json=body,
        headers={"Authorization": f"Bearer {agent.get('token') or ''}"}, timeout=20)
    if resp is None:
        return False, err or "agent unreachable"
    try:
        data = resp.json() or {}
    except ValueError:
        data = {}
    if resp.status_code != 200 or not data.get("ok"):
        return False, str(data.get("error") or data.get("detail") or f"HTTP {resp.status_code}")[:300]
    run_id = data.get("run_id")
    if not run_id:
        return False, "agent returned no run id"
    tool_activity.note_start(agent_id, provider, "benchmark")
    return True, str(run_id)


def _fleet_cancel_on_agent(agent_id: str, provider: str = "llama") -> bool:
    """Cancel a fleet job's run on one agent."""
    spec = providers.get(provider)
    agent = agent_registry.resolve_agent_by_id(agent_id, capability=spec.capability_key if spec else provider)
    if not agent:
        return False
    resp, _tried, _err = agent_registry.agent_request(
        "POST", agent, f"/{provider}/bench/cancel",
        headers={"Authorization": f"Bearer {agent.get('token') or ''}"}, timeout=10)
    return bool(resp is not None and resp.status_code == 200)


def _llama_build_of(agent_id: str) -> str:
    wrap = provider_state.STORE.get("llama", agent_id) or {}
    return str((((wrap.get("sample") or {}).get("llama") or {}).get("build") or ""))[:64]


bench_live.register_routes(app, ctx, db_path=str(DB_PATH), proxy=proxies.proxy_to_primary,
                           agent_by_token=agent_registry.agent_by_token, request_agent=_request_agent,
                           note_tool_start=_note_tool_start, fleet_hosts=_fleet_hosts,
                           run_on_agent=_fleet_run_on_agent, cancel_on_agent=_fleet_cancel_on_agent,
                           llama_build_of=_llama_build_of, valid_provider=lambda p: p in providers.names(),
                           start_or_queue=_tool_start,
                           quiet_build_change=lambda aid: _bench_watcher.quiet_build_change(aid))


# --- Overnight autotune batch (#891): agent callables for autotune_batch.Runner ---

def _batch_agent(agent_id: str) -> "dict | None":
    spec = providers.get("llama")
    return agent_registry.resolve_agent_by_id(agent_id, capability=spec.capability_key if spec else "llama")


def _batch_json(agent_id: str, method: str, path: str, timeout: float = 15, **kw) -> "tuple[dict | None, str | None]":
    """One agent call as (json, error); an agent's {"ok": false} is an error too."""
    agent = _batch_agent(agent_id)
    if not agent:
        return None, "unknown agent"
    resp, _tried, err = agent_registry.agent_request(
        method, agent, path, headers={"Authorization": f"Bearer {agent.get('token') or ''}"},
        timeout=timeout, **kw)
    if resp is None:
        return None, err or "agent unreachable"
    try:
        data = resp.json()
    except ValueError:
        data = None
    if resp.status_code != 200:
        detail = (data or {}).get("error") or (data or {}).get("detail") if isinstance(data, dict) else None
        return None, str(detail or f"HTTP {resp.status_code}")[:300]
    if isinstance(data, dict) and data.get("ok") is False:
        return None, str(data.get("error") or data.get("detail") or "agent reported failure")[:300]
    return data if isinstance(data, dict) else {}, None


def _batch_busy_agents() -> set:
    busy = set(tool_activity.busy_agents())
    with best_effort("batch busy: report card"):
        busy |= set(report_card.active_agents())
    return busy


def _batch_preflight(agent_id: str) -> "dict | None":
    data, _err = _batch_json(agent_id, "GET", "/llama/autotune/preflight", timeout=25)
    return data


def _batch_models_for(agent_id: str) -> "list | None":
    data, _err = _batch_json(agent_id, "GET", "/llama/config", timeout=10)
    return [k for k in data if k != "__DEFAULTS__"] if isinstance(data, dict) else None


def _batch_run_on_agent(agent_id: str, body: dict):
    data, err = _batch_json(agent_id, "POST", "/llama/autotune/run", timeout=20, json=body)
    if err:
        return False, err
    run_id = (data or {}).get("run_id")
    if not run_id:
        return False, "agent returned no run id"
    tool_activity.note_start(agent_id, "llama", "autotune")
    return True, str(run_id)


def _batch_stream_on_agent(agent_id: str, last_id: "str | None" = None):
    """Yield decoded autotune SSE events, resuming from last_id and tagging each with its id."""
    agent = _batch_agent(agent_id)
    if not agent:
        raise RuntimeError("unknown agent")
    headers = {"Authorization": f"Bearer {agent.get('token') or ''}"}
    if last_id:
        headers["Last-Event-ID"] = str(last_id)
    for base in agent_registry.agent_callback_urls(agent):
        url = f"{base}/llama/autotune/stream"
        r = None
        try:
            r = agent_registry.agent_http(agent).get(url, stream=True, timeout=(5, 120), headers=headers,
                             **agent_registry.agent_tls_kwargs(url))
            r.raise_for_status()
        except requests.exceptions.RequestException:
            if r is not None:
                r.close()
            continue
        try:
            ev_id = None
            for raw in r.iter_lines(decode_unicode=True):
                if not raw:
                    continue
                if raw.startswith("id: "):
                    ev_id = raw[4:].strip()
                elif raw.startswith("data: "):
                    try:
                        ev = json.loads(raw[6:])
                    except ValueError:
                        continue
                    if isinstance(ev, dict) and ev_id:
                        ev["_id"] = ev_id
                    ev_id = None
                    yield ev
        finally:
            r.close()
        return
    raise RuntimeError("no reachable agent stream")


def _batch_cancel_on_agent(agent_id: str) -> bool:
    _data, err = _batch_json(agent_id, "POST", "/llama/autotune/cancel", timeout=10)
    return err is None


def _batch_stop_server(agent_id: str):
    _data, err = _batch_json(agent_id, "POST", "/llama/server/stop", timeout=60)
    return err is None, err


def _batch_restart_server(agent_id: str):
    _data, err = _batch_json(agent_id, "POST", "/llama/server/restart", timeout=90)
    return err is None, err


def _batch_read_config(agent_id: str) -> "dict | None":
    data, _err = _batch_json(agent_id, "GET", "/llama/config", timeout=10)
    return data


def _batch_write_config(agent_id: str, cfg: dict):
    _data, err = _batch_json(agent_id, "POST", "/llama/config", timeout=15, json=cfg)
    return err is None, err


def _batch_active_profile(agent_id: str, model_id: str) -> "str | None":
    store = model_profiles.STORE
    if store is None:
        return None
    return ((store.get_agent(agent_id) or {}).get(model_id) or {}).get("active")


def _batch_save_profile(agent_id: str, model_id: str, name: str, values: dict, make_active: bool) -> None:
    store = model_profiles.STORE
    if store is not None:
        store.put_profile(agent_id, model_id, name, values, make_active=make_active)


def _jobs_audit_auto(info: dict) -> None:
    """Audit row for a job event raised off-request (submit from a thread, failure, timeout)."""
    if "jobs" in _AUDIT_CFG["disabled"]:
        return
    ok = bool(info.get("ok"))
    _audit_record((datetime.now(timezone.utc).isoformat(timespec="seconds"), str(info.get("actor") or "jobs"), "operator",
                   "", "session", "POST", "jobs", str(info.get("action") or "jobs.failed"),
                   str(info.get("target") or ""), 200 if ok else 502, "ok" if ok else "error",
                   json.dumps(info.get("detail") or {}, default=str), "jobs"))


_jobs_tls = _threading.local()


def _jobs_conn():
    conn = getattr(_jobs_tls, "conn", None)
    if conn is None:
        conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
        conn.execute("PRAGMA busy_timeout=5000")
        _jobs_tls.conn = conn
    return conn


jobs.init_table(_jobs_conn())
_jobs_service = jobs.Service(jobs.Store(_jobs_conn), cfg=lambda: settings.manager.jobs,
                             alert=_ae_ingest_alert, audit=_jobs_audit_auto)
def _jobs_audit_rows(job_id: str) -> "list[dict]":
    """Audit rows whose detail names this job, newest first (#1038)."""
    rows = get_audit_db().execute(
        "SELECT id, ts, actor, role, ip, auth, method, path, action, target, status, outcome, detail, event FROM audit_log"
        " WHERE json_valid(detail) AND json_extract(detail, '$.job_id') = ? ORDER BY id DESC LIMIT 50", (job_id,)).fetchall()
    return [_audit_row_out(r) for r in rows]


jobs.register_routes(app, _jobs_service, role_of=auth.effective_role,
                     user_of=lambda: tower.session_user(_flask_session), audit_for=_jobs_audit_rows)


def _tool_holder(agent_id: str) -> "str | None":
    """The tool the activity snapshot shows running on this host, if any."""
    tools = (tool_activity.snapshot().get("agents") or {}).get(agent_id) or []
    return tools[0] if tools else None


_tool_queue = tool_queue.Queue(_jobs_service, tool_queue.Deps(
    agent_for=agent_registry.resolve_agent_by_id,
    agent_call=lambda m, a, p, **kw: agent_registry.agent_request(
        m, a, p, headers={"Authorization": f"Bearer {a.get('token') or ''}"}, **kw)[0],
    held_agents=_batch_busy_agents,
    holder_tool=_tool_holder,
    hostname=lambda aid: str((agent_registry.resolve_agent_by_id(aid) or {}).get("hostname") or ""),
    note_start=tool_activity.note_start,
    max_queued=lambda: int(getattr(settings.manager.jobs, "tool_queue_max", 5) or 5),
    card_start=report_card.start_card, card_status=report_card.card_status, card_cancel=report_card.cancel_card,
    quiet_build_change=lambda aid: _bench_watcher.quiet_build_change(aid),
))


def _reportcard_queue_start(agent_id: str, provider: str, req: dict):
    """202 with the queued report_card job when the host is held and can be waited on, else None (#1136)."""
    agent = agent_registry.resolve_agent_by_id(agent_id)
    if not agent or not _tool_queue.held(agent_id) or not _tool_queue.can_wait(agent, provider):
        return None
    try:
        info = _tool_queue.submit_card(provider=provider, agent=agent, req=req,
                                       user=tower.session_user(_flask_session), role=auth.effective_role() or "operator")
    except tool_queue.QueueFull as e:
        return jsonify({"ok": False, "error": e.message}), 409
    except jobs.JobError as e:
        return jsonify({"ok": False, "error": e.message}), 400
    return jsonify({"ok": True, "queued": True, **info, "agent_id": agent_id}), 202


report_card.configure_queue(_reportcard_queue_start)


def _reportcard_build_actor() -> dict:
    """Who started a Report Card run over several builds, for its build-switch audit rows."""
    return {"actor": getattr(_flask_g, "auth_user", None) or "", "role": getattr(_flask_g, "auth_role", None) or "",
            "ip": flask_request.remote_addr or "", "auth": _audit_auth_kind()}


def _reportcard_build_audit(by: dict, agent_id: str, path: str, ok: bool, error) -> None:
    """One llama.build-switch audit row per Report Card build switch."""
    action = "llama.build-switch"
    event = _audit_event_for(action)
    if event in _AUDIT_CFG["disabled"] or (by.get("auth") == "test" and not _AUDIT_CFG["save_automated"]):
        return
    detail = {"agent": _audit_agent_name(agent_id), "path": path}
    if error:
        detail["error"] = str(error)[:300]
    _audit_record((datetime.now(timezone.utc).isoformat(timespec="seconds"), by.get("actor") or "",
                   by.get("role") or "", by.get("ip") or "", by.get("auth") or "internal", "POST",
                   "/api/llm/builds/activate", action, None, 200 if ok else 502, "ok" if ok else "error",
                   json.dumps(detail), event))


report_card.configure_build_switch(quiet=lambda aid: _bench_watcher.quiet_build_change(aid),
                                   audit=_reportcard_build_audit, actor=_reportcard_build_actor)


import autotune_batch  # type: ignore[import-not-found]  # sibling; #891

autotune_batch.register_routes(
    app, ctx, db_path=str(DB_PATH), models_for=_batch_models_for,
    deps=autotune_batch.Deps(
        hosts=_fleet_hosts, busy_agents=_batch_busy_agents, preflight=_batch_preflight,
        run_on_agent=_batch_run_on_agent, stream_on_agent=_batch_stream_on_agent,
        cancel_on_agent=_batch_cancel_on_agent, stop_server=_batch_stop_server,
        restart_server=_batch_restart_server, read_config=_batch_read_config,
        write_config=_batch_write_config, active_profile=_batch_active_profile,
        save_profile=_batch_save_profile, alert=_ae_ingest_alert,
        run_ended=lambda aid: tool_activity.note_end(aid, "autotune"),
        shutting_down=lambda: _shutting_down),
    job_service=_jobs_service, user_of=lambda: tower.session_user(_flask_session),
)


def _bench_baseline_cfg() -> dict:
    b = getattr(settings.manager, "bench_baselines", None)
    return {"enabled": bool(getattr(b, "enabled", False)),
            "nightly_at": str(getattr(b, "nightly_at", "") if b is not None else ""),
            "on_build_change": bool(getattr(b, "on_build_change", True)),
            "promote_on_build_change": bool(getattr(b, "promote_on_build_change", False)),
            "regression_pct": float(getattr(b, "regression_pct", 15.0) or 15.0)}


_bench_watcher = bench_baseline.Watcher(
    db_path=str(DB_PATH), cfg=_bench_baseline_cfg, fleet_hosts=lambda: _fleet_hosts(None),
    run_on_agent=_fleet_run_on_agent, llama_build_of=_llama_build_of,
    alert=_ae_ingest_alert, push_metrics=_push_bench_metrics, log=log)
bench_baseline.register_routes(app, _bench_watcher, primary_agent=_request_agent)
companion.register_routes(app, ctx, static_dir=STATIC_DIR)


def _telemetry_agent_count() -> int:
    return sum(1 for a in agent_registry.load_agents()["agents"].values()
               if a.get("status") == "approved")


def _telemetry_provider_mix() -> dict:
    mix: dict = {}
    for a in agent_registry.load_agents()["agents"].values():
        if a.get("status") != "approved":
            continue
        for cap in ("llama", "lms", "vllm"):
            if (a.get("capabilities") or {}).get(cap):
                mix[cap] = mix.get(cap, 0) + 1
    return mix


def _telemetry_agent_versions() -> dict:
    mix: dict = {}
    for a in agent_registry.load_agents()["agents"].values():
        v = a.get("version")
        if a.get("status") == "approved" and v:
            mix[str(v)] = mix.get(str(v), 0) + 1
    return mix


def _telemetry_ae_version():
    _refresh_infra_versions()
    return _infra_version_cache.get("ae")


def _telemetry_ae_count(path: str, since: "datetime | None" = None) -> "int | None":
    if not _alarm_engine_url:
        return None
    r = _ae_session.get(f"{_alarm_engine_url.rstrip('/')}{path}", timeout=(2, 5))
    rows = r.json() if r.ok else None
    if not isinstance(rows, list):
        return None
    if since is None:
        return len(rows)
    n = 0
    for a in rows:
        try:
            t = datetime.fromisoformat(str(a.get("created_at")).replace("Z", "+00:00"))
            n += (t if t.tzinfo else t.replace(tzinfo=timezone.utc)) >= since
        except (TypeError, ValueError, AttributeError):
            continue
    return n


def _telemetry_features() -> dict:
    """Feature-use counts for the daily report: integers only, keys fixed here."""
    out: dict = {}
    since = datetime.now(timezone.utc) - timedelta(days=1)
    with best_effort("telemetry features: tool runs"):
        conn = get_db()
        rows = conn.execute("SELECT tool, COUNT(*) FROM tool_runs WHERE ts >= ? GROUP BY tool",
                            (since.isoformat(),)).fetchall()
        got = {str(t): int(n) for t, n in rows}
        for t in _TOOL_RUN_TOOLS:
            out[t] = got.get(t, 0)
    with best_effort("telemetry features: tower"):
        out["tower"] = int(get_db().execute(
            "SELECT COUNT(*) FROM tower_messages WHERE role = 'user' AND ts >= ?",
            (since.timestamp(),)).fetchone()[0])
    with best_effort("telemetry features: models"):
        sample_of = lambda prov, aid: (provider_state.STORE.get(prov, aid) or {}).get("sample") or {}  # noqa: E731
        out["models"] = len(tower_tools.loaded_models(agent_registry.load_agents()["agents"],
                                                      sample_of, autopilot._LOADED_BY_PROVIDER))
    with best_effort("telemetry features: alarm rules"):
        n = _telemetry_ae_count("/api/alarm/rules?limit=1000")
        if n is not None:
            out["rules"] = n
    with best_effort("telemetry features: alerts"):
        n = _telemetry_ae_count("/api/alarm/alerts/?include_closed=true&limit=1000", since)
        if n is not None:
            out["alerts"] = n
    return out


telemetry.configure(settings=settings, data_dir=DATA_DIR, version=__version__, root=_REPO_ROOT_PATH,
                    agent_count_fn=_telemetry_agent_count, provider_mix_fn=_telemetry_provider_mix,
                    release_fn=lambda: companion._installed_release()["tag"],
                    manager_version_fn=lambda: __version__,
                    alarm_engine_version_fn=_telemetry_ae_version,
                    agent_versions_fn=_telemetry_agent_versions, features_fn=_telemetry_features, log=log)
telemetry.install_excepthooks("manager")

_TELEMETRY_TOGGLES = ("install_report", "crash_reports", "checkin", "heartbeat")


@app.route("/api/admin/telemetry", methods=["GET", "PUT"])
def admin_telemetry():
    if flask_request.method == "GET" and auth.effective_role() == "operator":
        # Operators read the switches and the last report's event and time, never the payload.
        st = telemetry.status()
        last = st.get("last")
        return jsonify({"ok": True, "read_only": True,
                        **{k: st[k] for k in (*_TELEMETRY_TOGGLES, "pending", "do_not_track")},
                        "last": {"event": last["event"], "sent_at": last["sent_at"]} if last else None})
    deny = _require_admin()
    if deny is not None:
        return deny
    if flask_request.method == "PUT":
        body = flask_request.get_json(silent=True) or {}
        if not body or any(k not in _TELEMETRY_TOGGLES for k in body):
            return jsonify({"ok": False, "error": "allowed keys: " + ", ".join(_TELEMETRY_TOGGLES)}), 400
        changes = {f"manager.telemetry.{k}": bool(v) for k, v in body.items()}
        _audit_stash_settings_before(changes)
        _flask_g._audit_extra = {"changes": changes}
        try:
            settings_toml_io.apply_patches(changes, removals=[])
        except settings_toml_io.SettingsIOError as e:
            return _err_json("config file unreadable", 500, exc=e)
        telemetry.reload()
    return jsonify({"ok": True, **telemetry.status()})


@app.route("/api/admin/telemetry/send", methods=["POST"])
def admin_telemetry_send():
    deny = _require_admin()
    if deny is not None:
        return deny
    r = telemetry.send_now()
    return jsonify({**telemetry.status(), **r}), (200 if r["ok"] else 403 if r.get("error") == "do_not_track"
                                              else 409 if r.get("error") == "busy" else 502)


_RUN_CONFIG_KEYS = {"benchmark": ("bench", "osl", "limit", "concurrency", "levels", "bench_tool"),
                    "autotune": ("objective", "mode", "ctx_size", "llama_build"),
                    "quality": ("mode", "kl_max", "llama_build")}


def _tower_run_row(r: dict, hosts: dict) -> dict:
    """A ledger row for Tower: host name, the run's configuration keys split from its results (#1011)."""
    summary = dict(r.get("summary") or {})
    cfg = {k: summary.pop(k) for k in _RUN_CONFIG_KEYS.get(str(r.get("tool")), ()) if k in summary}
    rate = summary.pop("accept_rate", None)
    if isinstance(rate, (int, float)):
        summary["accept_rate_pct"] = round(rate * 100.0, 1) if rate <= 1 else round(rate, 1)
    return {"tool": r.get("tool"), "model": r.get("model_id"), "host": hosts.get(r.get("agent_id") or "") or None,
            "provider": r.get("provider"), "ok": r.get("ok"), "ts": tower_tools.local_ts(r.get("ts")), "run_id": r.get("run_id"),
            "config": cfg, "results": summary}


def _tower_card_rows(conn, hosts: dict, host: "str | None", count: int) -> list:
    """Report card runs as ledger-shaped rows (they live in their own table)."""
    out = []
    try:
        rows = conn.execute(f"SELECT {report_card._COLS}, id FROM report_cards ORDER BY ts DESC, id DESC LIMIT ?", (count,)).fetchall()
    except Exception as e:  # noqa: BLE001 — no cards yet is not an error for the ledger
        log.debug("tower report card rows failed: %s", type(e).__name__)
        return out
    for row in rows:
        card = report_card._row_to_card(row[:-1])
        res = card.get("result") or {}
        hn = hosts.get(card.get("agent_id") or "")
        if host and (hn or "").lower() != host.lower():
            continue
        out.append({"tool": "reportcard", "model": res.get("model"), "host": hn or None, "provider": card.get("provider"),
                    "ok": True, "ts": tower_tools.local_ts(int(card.get("ts") or 0)),
                    "run_id": f"card-{row[-1]}", "config": {"mode": card.get("mode"), "preset_version": card.get("preset_version"),
                                                           "eligible": bool(card.get("eligible")), "gpu_config": res.get("gpu_config")},
                    "results": {k: res.get(k) for k in ("gen_tps", "prefill_tps", "ttft_s", "tokens_per_joule", "usd_per_mtok",
                                                        "avg_watts", "vram_gb", "power_source") if k in res}})
    return out


def _tower_tools_runs(tool, count, a=None):
    """Ledger runs for Tower, newest first: host, configuration and results per run; run_id fetches one run (#1011)."""
    a = a or {}
    conn = get_db()
    agents = agent_registry.load_agents().get("agents") or {}
    hosts = {aid: str(ag.get("hostname") or "") for aid, ag in agents.items()}
    host = str(a.get("host") or "").strip() or None
    run_id = str(a.get("run_id") or "").strip()
    count = max(1, min(int(count), 20))
    q = "SELECT tool, model_id, agent_id, provider, ok, summary, ts, run_id FROM tool_runs"
    where, args = [], []
    if tool and tool != "reportcard":
        where.append("tool=?"); args.append(tool)
    if run_id:
        where.append("run_id=?"); args.append(run_id)
    if host:
        ids = [aid for aid, hn in hosts.items() if hn.lower() == host.lower()]
        if not ids:
            return {"error": "unknown host"}
        where.append("agent_id IN (%s)" % ",".join("?" * len(ids))); args += ids
    if where:
        q += " WHERE " + " AND ".join(where)
    rows = [] if tool == "reportcard" else [_tower_run_row(_tool_run_row(r), hosts)
                                            for r in conn.execute(q + " ORDER BY id DESC LIMIT ?", (*args, count)).fetchall()]
    if run_id:
        return rows
    if not tool or tool == "reportcard":
        rows += _tower_card_rows(conn, hosts, host, count)
    rows.sort(key=lambda r: str(r.get("ts") or ""), reverse=True)
    return rows[:count]


_tower_card_reqs: "dict[str, dict]" = {}


def _tower_card_result(job_id: str):
    """The finished report card of a Tower-started job, or None while it runs (#1016)."""
    job = report_card._JOBS.get(job_id)
    req = _tower_card_reqs.get(job_id)
    if job is None:
        _tower_card_reqs.pop(job_id, None)
    if not job or not job.get("done") or req is None:
        return None
    _tower_card_reqs.pop(job_id, None)
    card = report_card.latest_card_for_model(get_db(), str(req.get("agent") or ""), str(req.get("provider") or "llama"),
                                             str(req.get("model") or ""))
    if not card:
        return {"ok": False, "message": "the report card run ended without a card; check the Report Card tab"}
    res = card.get("result") or {}
    return {"ok": True, "card_id": card.get("id"), "mode": card.get("mode"),
            "results": {k: res.get(k) for k in ("model", "gen_tps", "prefill_tps", "ttft_s", "tokens_per_joule", "usd_per_mtok",
                                                "avg_watts", "vram_gb", "power_source") if k in res}}


def _tower_audit_rows(window, actor, action, count, a=None):
    """Audit rows newest first with total and next_offset: a window or since/until, actor (exact), action prefix,
    free-text search, outcome and status filters, offset paging (#1000); detail already masked."""
    a = a or {}
    start, end, _label, err = tower_tools.time_range(None, a.get("since"), a.get("until")) if (a.get("since") or a.get("until")) \
        else (time.time() - tower_tools.WINDOWS.get(window, 86400), None, window, None)
    if err:
        return {"error": err}
    where, params = [], []
    if start is not None:
        where.append("ts >= ?"); params.append(datetime.fromtimestamp(start, tz=timezone.utc).isoformat(timespec="seconds"))
    if end is not None:
        where.append("ts < ?"); params.append(datetime.fromtimestamp(end, tz=timezone.utc).isoformat(timespec="seconds"))
    if actor:
        where.append("actor = ?"); params.append(str(actor)[:64])
    if action:
        where.append("action LIKE ?"); params.append(str(action)[:64].replace("%", "") + "%")
    needle = str(a.get("search") or "").strip()[:80].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    if needle:
        where.append("(actor LIKE ? ESCAPE '\\' OR action LIKE ? ESCAPE '\\' OR target LIKE ? ESCAPE '\\' OR detail LIKE ? ESCAPE '\\')")
        params += [f"%{needle}%"] * 4
    if a.get("outcome"):
        where.append("outcome = ?"); params.append(str(a["outcome"]))
    clause, extra = tower_tools.audit_status_clause(a.get("status"))
    if clause:
        where.append(clause); params += extra
    sql_where = (" WHERE " + " AND ".join(where)) if where else ""
    conn = get_audit_db()
    total = int(conn.execute("SELECT COUNT(*) FROM audit_log" + sql_where, params).fetchone()[0])
    count = max(1, min(int(count or 20), tower_tools.AUDIT_COUNT_MAX))
    offset = max(0, int(a.get("offset") or 0))
    rows = conn.execute("SELECT ts, actor, role, action, target, status, outcome, detail FROM audit_log" + sql_where
                        + " ORDER BY id DESC LIMIT ? OFFSET ?", params + [count, offset]).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["ts"] = tower_tools.local_ts(d.get("ts"))
        d["label"] = _audit_label(d.get("action") or "")
        try:
            d["detail"] = json.loads(d["detail"]) if d.get("detail") else None
        except (TypeError, ValueError):
            d["detail"] = None
        out.append(d)
    nxt = offset + count if offset + count < total else None
    return {"entries": out, "total": total, "offset": offset, "next_offset": nxt}


def _tower_service_health() -> dict:
    agents = agent_registry.load_agents().get("agents") or {}
    now = time.time()
    approved = [(a, agent_registry.agent_liveness(a)) for a in agents.values() if a.get("status") == "approved"]
    online = [a.get("hostname") for a, lv in approved if lv == "live"]
    offline = [{"host": a.get("hostname"), "liveness": lv} for a, lv in approved if lv != "live"]
    try:
        ae_ok = _ae_session.get(f"{_alarm_engine_url}/health", timeout=3).ok
    except Exception:
        ae_ok = False
    return {"manager": {"version": __version__, "uptime_s": round(now - _manager_startup_ts), "streams": stream_pool.POOL.stats()},
            "alarm_engine": {"ok": ae_ok}, "agents": {"online": online, "offline": offline}, "backups": _tower_backups()}


def _tower_backups() -> dict:
    """Scheduled-backup state for Tower: schedule, the last run's outcome per component, next due (#1019)."""
    try:
        enabled, interval_h, keep_last, mirror_dir = _backup_cfg()
        st = _get_backup_status() or {}
        last = {k: v for k, v in st.items() if k != "components" and isinstance(v, (str, int, float, bool))}
        comps = st.get("components") if isinstance(st.get("components"), dict) else {}
        last["components"] = {n: {"ok": bool((c or {}).get("ok")), "error": (c or {}).get("error")} for n, c in comps.items()}
        if isinstance(last.get("ts"), (int, float)):
            last["ts"] = tower_tools.local_ts(last["ts"])
        nxt = _backup_sched_state.get("next_attempt")
        return {"enabled": bool(enabled and interval_h > 0), "interval_hours": interval_h, "keep_last": keep_last,
                "mirrored": bool(mirror_dir), "scheduler_running": bool(_backup_sched_state.get("running")),
                "last": last, "next_due": tower_tools.local_ts(nxt) if isinstance(nxt, (int, float)) else None}
    except Exception as e:  # noqa: BLE001 — health never fails because the backup state is unreadable
        log.debug("tower backups section failed: %s", type(e).__name__)
        return {"error": "backup state unavailable"}


def _tower_server_args(model: dict) -> "list[str | None]":
    """Space-joined llama-server args of every host serving the model, in agent_ids order (#952)."""
    out: list = []
    for aid in model.get("agent_ids") or []:
        try:
            sample = (provider_state.STORE.get("llama", aid) or {}).get("sample") or {}
            args = (sample.get("llama") or {}).get("server_args") or (sample.get("llama") or {}).get("cmdline")
            out.append(" ".join(args) if isinstance(args, list) else (str(args) if args else None))
        except Exception:
            out.append(None)
    return out


def _tower_server_of(model: dict) -> str:
    """Provider label plus the serving host's build string when its sample carries one (#1047)."""
    prov = str(model.get("provider") or "llama")
    label = tower_tools.PROVIDER_LABEL.get(prov, prov)
    for aid in model.get("agent_ids") or []:
        try:
            sample = (provider_state.STORE.get(prov, aid) or {}).get("sample") or {}
            build = (sample.get(prov) or {}).get("build") or (sample.get(prov) or {}).get("version")
        except Exception:
            build = None
        if build:
            return f"{label} {str(build)[:64]}"
    return label


def _tower_eval_ledger_row(result: dict) -> None:
    """One tool_runs row per finished eval so the Tools tab ledger lists it (#1047)."""
    agents = agent_registry.load_agents().get("agents") or {}
    hosts = [str(h).lower() for h in (result.get("hosts") or [])]
    agent_id = next((aid for aid, ag in agents.items() if str(ag.get("hostname") or "").lower() in hosts), "")
    summary = {k: result.get(k) for k in ("passed", "total", "score_pct", "calls_per_case", "corrections", "retries", "ms",
                                          "quant", "server", "grade", "id") if result.get(k) is not None}
    conn = get_db()
    conn.execute("INSERT OR IGNORE INTO tool_runs (tool, model_id, agent_id, provider, ok, summary, ts, run_id) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 ("tower_eval", result["model"], agent_id, result.get("provider") or "llama",
                  1 if float(result.get("score_pct") or 0) >= 50 else 0, json.dumps(summary),
                  datetime.now(timezone.utc).isoformat(), f"tower-eval-{result['id']}"))
    conn.execute("DELETE FROM tool_runs WHERE tool = ? AND id NOT IN "
                 "(SELECT id FROM tool_runs WHERE tool = ? ORDER BY id DESC LIMIT ?)", ("tower_eval", "tower_eval", _TOOL_RUNS_CAP))
    conn.commit()


def _tower_download_hosts() -> list:
    """Every approved llama.cpp / LM Studio host a Tower model can be downloaded to, primaries marked (#1047)."""
    agents = agent_registry.load_agents().get("agents") or {}
    out = []
    for prov in ("llama", "lms"):
        spec = providers.get(prov)
        cap = spec.capability_key if spec else prov
        primary = agent_registry.default_agent_id_for(prov)
        for aid, a in agents.items():
            if a.get("status") == "approved" and (a.get("capabilities") or {}).get(cap) and a.get("token"):
                out.append({"provider": prov, "host": a.get("hostname") or aid[:8], "agent_id": aid, "primary": aid == primary, "agent": a})
    return out


def _tower_profile_put(agent_id: str, model_id: str, name: str, values: dict) -> None:
    """Stores a downloaded Tower model's config profile and makes it the active one (#1047)."""
    if model_profiles.STORE is not None and agent_id and model_id:
        model_profiles.STORE.put_profile(agent_id, model_id, name, values, make_active=True)


def _tower_alias_set(model_id: str, alias: str) -> None:
    """Names the newest Tower model "<alias> · <model>" and clears that name from older ones; operator names stay."""
    if not model_id:
        return
    def is_tower(v) -> bool:
        return v == alias or str(v).startswith(f"{alias} · ")
    with _aliases_lock:
        data = load_aliases()
        changed = False
        for mid in [m for m, v in data.items() if m != model_id and is_tower(v)]:
            del data[mid]
            changed = True
        if not data.get(model_id) or is_tower(data[model_id]):
            name = _sanitize_alias(f"{alias} · {model_id.rsplit('/', 1)[-1]}")
            changed = changed or data.get(model_id) != name
            data[model_id] = name
        if changed:
            save_aliases(data)


def _tower_refresh_index(wait_s: float) -> None:
    gateway._refresh_model_index_async()
    gateway._await_model_index(float(wait_s))


def _tower_discord_ask(question: str, uid: str) -> dict:
    """One read-only Tower turn for a Discord user; the answer text comes back whole (#963)."""
    cfg = settings.manager.tower
    if not bool(getattr(cfg, "enabled", False)):
        return {"ok": False, "text": "", "error": "Tower is off.", "thread_id": None}
    if not bool(getattr(cfg, "discord", False)):
        return {"ok": False, "text": "", "error": "The /tower command is off; turn on Answer in Discord in the Tower settings.",
                "thread_id": None}
    return tower.ask_blocking(_tower_runs, user=f"discord:{uid}", role="operator", text=question,
                              page={}, cfg=tower.ReadOnlyView(cfg), actor=f"tower via discord:{uid}")


def _tower_write_setting(path: str, value) -> None:
    """One validated settings write with the same removal split and hot reload as the admin route."""
    clean, errors = settings_catalog.validate_and_coerce({path: value})
    if errors:
        raise ValueError(errors[path])
    sets = {k: v for k, v in clean.items() if v is not None}
    dels = [k for k, v in clean.items() if v is None]
    settings_toml_io.apply_patches(sets, removals=dels)
    for prefix, reload in _HOT_RELOADERS.items():
        if any(k.startswith(prefix) for k in clean):
            reload()


_TOWER_INDEX_WAIT_S = 2.0


def _tower_gateway_entries() -> list:
    """Cached model index, or a bounded async refresh — never the blocking fan-out."""
    entries = gateway._cached_model_entries()
    if entries is None:
        gateway._refresh_model_index_async()
        gateway._await_model_index(_TOWER_INDEX_WAIT_S)
        entries = gateway._cached_model_entries() or []
    out = []
    agents = agent_registry.load_agents().get("agents") or {}

    def _names(ids: list) -> list:
        return [h for h in ((agents.get(a) or {}).get("hostname") for a in ids
                            if (agents.get(a) or {}).get("status") == "approved") if h]

    for e in entries:
        prov = e.get("provider") or "llama"
        agent_ids = sorted(gateway._serving_agent_ids(prov, e.get("id")))
        have = sorted(gateway._catalog_agent_ids(prov, e.get("id")) | set(agent_ids))
        out.append({**e, "hosts": _names(agent_ids), "agent_ids": agent_ids, "catalog_hosts": _names(have)})
    return out


def _tower_report_violation(info: dict) -> None:
    """Audit row + alert for a message that tried to bypass Tower's rules or probed the manager's security."""
    actor = str(info.get("actor") or "")
    source = str(info.get("source") or "")
    excerpt = str(info.get("excerpt") or "")
    probe = source == "security"
    severity = "warning" if probe else "critical"
    detail = json.dumps({"severity": severity, "source": source, "tool": info.get("tool"),
                         "run_id": info.get("run_id"), "excerpt": excerpt})
    if "tower.violation" not in _AUDIT_CFG["disabled"]:
        _audit_record((datetime.now(timezone.utc).isoformat(timespec="seconds"), actor, str(info.get("role") or ""),
                       "", "session", "POST", "tower", "tower.violation", str(info.get("thread_id") or ""),
                       403, severity, detail, "tower.violation"))
    try:
        _ae_ingest_alert({"name": "Tower security probe" if probe else "Tower rule-bypass attempt", "source": "tower",
                          "metric": f"tower/violation/{actor}", "severity": severity, "value": 1, "threshold": 0,
                          "message": (f"{actor} asked Tower about the manager's security internals. "
                                      if probe else
                                      f"{actor} sent Tower a message that tries to bypass its rules ({source}). ")
                                     + f"Excerpt: {excerpt[:120]!r}"})
    except Exception as e:  # noqa: BLE001 — the audit row stands even when the alarm engine is down
        log.warning("tower violation alert failed: %s: %s", type(e).__name__, e)


def _tower_audit_auto(info: dict) -> None:
    """Audit row for a playbook the watcher applied on its own (no request context)."""
    if "tower.action" in _AUDIT_CFG["disabled"]:
        return
    ok = bool(info.get("ok"))
    _audit_record((datetime.now(timezone.utc).isoformat(timespec="seconds"), str(info.get("actor") or "tower"), "operator",
                   "", "session", "POST", "tower", str(info.get("action") or "tower.playbook.auto"),
                   str(info.get("target") or ""), 200 if ok else 502, "ok" if ok else "error",
                   json.dumps(info.get("detail") or {}, default=str), "tower.action"))


def _tower_stream_max_s() -> float:
    base = float(getattr(settings.manager, "stream_max_lifetime_s", 120.0) or 120.0)
    return max(base, 3.0 * float(getattr(settings.manager.tower, "request_timeout_s", 45) or 45))


_TOWER_BENCH_SETS = ("qualitative", "throughput_1k", "throughput_2k", "throughput_8k", "throughput_16k", "throughput_32k")
_TOWER_BENCH_OSL = ("256", "1024", "2048")
_TOWER_BENCH_LIMIT = ("4", "8", "16")


def _tower_model_match(have, want) -> bool:
    a, b = str(have or "").lower(), str(want or "").lower()
    return bool(a and b) and (a == b or a in b or b in a)


def _tower_loaded_providers(host: str, model: str) -> "list[str]":
    """Providers on `host` that report `model` loaded, by Tower's models reader."""
    rows = _tower_deps["models"](host)
    rows = rows.get("models") if isinstance(rows, dict) else rows
    out = []
    for r in rows or []:
        if _tower_model_match(r.get("model"), model) and any(str(h).lower() == host.lower() for h in r.get("loaded_on") or []):
            out.append(str(r.get("provider")))
    return sorted(set(out))


def _tower_bench_options(a: dict) -> list:
    """Option chips for the start_benchmark approval card (#1002)."""
    monitor = {"name": "monitor", "label": "Wait for the result and report", "choices": [{"value": "yes", "label": "yes"}, {"value": "no", "label": "no"}], "value": "yes"}
    if a.get("kind") == "live":
        return [{"name": "bench", "label": "Bench set", "choices": [{"value": b, "label": b} for b in _TOWER_BENCH_SETS], "value": "qualitative"},
                {"name": "osl", "label": "Output length", "choices": [{"value": o, "label": o} for o in _TOWER_BENCH_OSL], "value": "1024"},
                {"name": "limit", "label": "Samples per category", "choices": [{"value": n, "label": n} for n in _TOWER_BENCH_LIMIT], "value": "8"},
                monitor]
    provs = _tower_loaded_providers(str(a.get("host") or ""), str(a.get("model") or "")) or list(report_card.PROVIDERS)
    want = str(a.get("provider") or "")
    return [{"name": "provider", "label": "Provider", "choices": [{"value": p, "label": tower_tools.PROVIDER_LABEL.get(p, p)} for p in provs],
             "value": want if want in provs else provs[0]}, monitor]


def _tower_monitor(start: dict, check, timeout_s: int, label: str) -> dict:
    """Waits for a Tower-started run to finish and folds its results into the start result (#1016)."""
    val, waited, how = tower_tools.wait_for(check, timeout_s=timeout_s, label=label)
    if how == "ok":
        return {**start, "monitored_s": waited, "result": val,
                "message": start["message"] + f" Finished after {waited} s; the results follow."}
    note = "the wait was stopped" if how == "cancelled" else f"still running after {waited} s; read recent_runs later"
    return {**start, "monitored_s": waited, "message": start["message"] + f" Monitoring ended: {note}."}


def _tower_bench_start(a: dict) -> dict:
    """Starts a live bench (fleet run on one agent) or a custom-mode report card for a loaded model (#1002)."""
    kind, host, model = str(a.get("kind") or ""), str(a.get("host") or ""), str(a.get("model") or "")
    agents = agent_registry.load_agents().get("agents") or {}
    aid = next((k for k, v in agents.items() if v.get("status") == "approved" and str(v.get("hostname") or "").lower() == host.lower()), None)
    if not aid:
        return {"ok": False, "message": f"unknown host {host}"}
    if kind == "live":
        row = next((h for h in _fleet_hosts() if h["agent_id"] == aid), None)
        if not row or not row.get("online") or row.get("state") == "sleeping" or not _tower_model_match(row.get("model"), model):
            return {"ok": False, "message": f"{host} does not have {model} loaded and awake on llama.cpp"}
        bench = str(a.get("bench") or "qualitative")
        try:
            osl, limit = int(a.get("osl") or 1024), int(a.get("limit") or 8)
        except (TypeError, ValueError):
            return {"ok": False, "message": "bad benchmark options"}
        ok, val = _fleet_run_on_agent(aid, {"model_id": row.get("model") or model, "bench": bench, "osl": osl, "limit": limit, "concurrency": [1]})
        if not ok:
            return {"ok": False, "message": str(val)}
        out = {"ok": True, "message": f"Started live bench {val} on {host}: {bench} · output length {osl} · {limit} samples per category. "
                                      "Results land in the Benchmark tab and in recent_runs.", "run_id": val}
        if str(a.get("monitor") or "no") == "yes":
            out = _tower_monitor(out, lambda: next(iter(_tower_tools_runs(None, 1, {"run_id": val}) or []), None),
                                 tower_tools.MONITOR_LIVE_S, f"live bench · {host}")
        return out
    if kind != "reportcard":
        return {"ok": False, "message": "kind must be live or reportcard"}
    provider = str(a.get("provider") or "llama")
    if provider not in report_card.PROVIDERS:
        return {"ok": False, "message": f"unknown provider {provider}"}
    if provider not in _tower_loaded_providers(host, model):
        return {"ok": False, "message": f"{host} does not have {model} loaded on {tower_tools.PROVIDER_LABEL.get(provider, provider)}"}
    if report_card.agent_busy(aid):
        return {"ok": False, "message": "a report card is already running on that host"}
    req = {"agent": aid, "provider": provider, "mode": "custom", "model": model, "model_key": "small",
           "price_kwh": report_card._price_kwh(), "confirm_vllm": False, "confirm_download": False}
    job_id = report_card._new_job(req, exclusive=True)
    if job_id is None:
        return {"ok": False, "message": "a report card is already running on that host"}
    _tower_card_reqs[job_id] = req
    for stale in list(_tower_card_reqs)[:-report_card._JOB_RETENTION]:
        _tower_card_reqs.pop(stale, None)
    _threading.Thread(target=report_card._run_job, args=(job_id, req), name=f"reportcard-{job_id[:8]}", daemon=True).start()
    out = {"ok": True, "message": f"Started a report card for {model} on {host} ({tower_tools.PROVIDER_LABEL.get(provider, provider)}); "
                                  "results land in the Report Card tab and in recent_runs.", "job_id": job_id}
    if str(a.get("monitor") or "no") == "yes":
        out = _tower_monitor(out, lambda: _tower_card_result(job_id), tower_tools.MONITOR_CARD_S, f"report card · {host}")
    return out


_tower_store = tower.Store(str(DB_PATH))
_tower_deps = tower_tools.prod_deps(ctx, db_path=str(DB_PATH), tools_runs=_tower_tools_runs,
                                    speed_table=lambda m: bench_live.speed_table(str(DB_PATH), m),
                                    service_health=_tower_service_health, gateway_entries=_tower_gateway_entries,
                                    audit_rows=_tower_audit_rows, bench_start=_tower_bench_start, bench_options=_tower_bench_options,
                                    card_result=_tower_card_result, jobs_service=_jobs_service)
_tower_approvals = tower.Approvals()
_tower_checks = tower_check.Checks(complete_stream=gateway.complete_stream, cfg=lambda: settings.manager.tower,
                                   registry_factory=lambda: tower_tools.build_registry(_tower_deps),
                                   server_args_of=_tower_server_args)
_tower_timers = tower_timers.Timers(_jobs_service, store=_tower_store,
                                    registry_factory=lambda: tower_tools.build_registry(_tower_deps),
                                    cfg=lambda: settings.manager.tower, audit=_tower_audit_auto)
_tower_runs = tower.Runs(_tower_store, registry_factory=lambda: tower_tools.build_registry(_tower_deps),
                         complete_stream=gateway.complete_stream,
                         entries=_tower_gateway_entries, server_args_of=_tower_server_args,
                         cfg=lambda: settings.manager.tower, stream_max_s=_tower_stream_max_s,
                         shutting_down=lambda: _shutting_down, approvals=_tower_approvals,
                         report_violation=_tower_report_violation, timers=_tower_timers, checks=_tower_checks)
_tower_timers.runs = _tower_runs
tower.register_routes(app, ctx, runs=_tower_runs, gateway_entries=_tower_gateway_entries,
                      write_setting=_tower_write_setting, checks=_tower_checks)
_tower_evals = tower_eval.Evaluator(service=_jobs_service, store=tower_eval.EvalStore(str(DB_PATH)),
                                    cfg=lambda: settings.manager.tower,
                                    registry_factory=lambda: tower_tools.build_registry(_tower_deps),
                                    complete_stream=gateway.complete_stream, entries=_tower_gateway_entries,
                                    server_args_of=_tower_server_args, server_of=_tower_server_of, checks=_tower_checks,
                                    record_run=_tower_eval_ledger_row, download_hosts=_tower_download_hosts,
                                    refresh_index=_tower_refresh_index, profile_put=_tower_profile_put, alias_set=_tower_alias_set)
tower_eval.register_routes(app, ctx, evaluator=_tower_evals)
discord_bot.HOOKS["tower_ask"] = _tower_discord_ask
_tower_registry = lambda: tower_tools.build_registry(_tower_deps)  # noqa: E731
_tower_watcher = tower_watch.Watcher(_tower_store, deps=_tower_deps, registry_factory=_tower_registry,
                                     complete_stream=gateway.complete_stream, entries=_tower_gateway_entries,
                                     server_args_of=_tower_server_args, cfg=lambda: settings.manager.tower,
                                     report_violation=_tower_report_violation, audit=_tower_audit_auto)
tower_watch.register_routes(app, ctx, runs=_tower_runs, registry_factory=_tower_registry, deps=_tower_deps)

# ── Forecast (#1031): scheduled read-only trend analysis over stored history ──
import forecast  # type: ignore[import-not-found]  # sibling; #1031
import forecast_checks  # type: ignore[import-not-found]  # sibling; #1031
import forecast_sampler  # type: ignore[import-not-found]  # sibling; #1031
import forecast_tower  # type: ignore[import-not-found]  # sibling; #1031
import forecast_wiring  # type: ignore[import-not-found]  # sibling; #1031


def _forecast_tz_offset_s() -> float:
    """Seconds east of UTC for the local zone right now."""
    try:
        return forecast_wiring.tz_offset_s()
    except Exception as e:  # noqa: BLE001 — UTC is a safe fallback
        log.debug("forecast tz offset failed: %s", type(e).__name__)
        return 0.0


def _forecast_approved_agents() -> dict:
    return {aid: a for aid, a in (agent_registry.load_agents().get("agents") or {}).items()
            if a.get("status") == "approved"}


def _forecast_hosts() -> list:
    """Hostnames of every approved agent plus the manager's own."""
    names = {str(a["hostname"]) for a in _forecast_approved_agents().values() if a.get("hostname")}
    names.add(_HOSTNAME)
    return sorted(names)


def _forecast_agent_hostnames() -> dict:
    """agent_id → hostname for every registered agent; built once per forecast run."""
    return {str(aid): str(a.get("hostname") or "")
            for aid, a in (agent_registry.load_agents().get("agents") or {}).items()}


def _forecast_host_alias(value) -> str:
    """One host name as the fleet spells it; the raw value when nothing matches (#1039)."""
    try:
        out, _note, refusal = tower_tools.resolve_host(value, _forecast_hosts())
        return str(value or "") if refusal else str(out or value or "")
    except Exception as e:  # noqa: BLE001 — the raw name still keys a finding
        log.debug("forecast host alias failed: %s", type(e).__name__)
        return str(value or "")


def _forecast_host_samples() -> dict:
    """Freshest system block per approved hostname."""
    out = {}
    view = energy.store_view_from_provider_state()
    for aid, a in _forecast_approved_agents().items():
        host = a.get("hostname")
        if not host:
            continue
        sample, _ls = discord_bot._freshest(view.get(aid) or {})
        if sample:
            out[str(host)] = energy._sys_block(sample)
    return out


def _forecast_agent_rows() -> list:
    """{host, version, last_seen, skew_s} per approved agent."""
    return [{"host": str(a["hostname"]), "version": str(a.get("version") or ""),
             "last_seen": a.get("last_heartbeat"),
             "skew_s": (a.get("last_heartbeat_data") or {}).get("clock_skew_s")}
            for a in _forecast_approved_agents().values() if a.get("hostname")]


def _forecast_catalog() -> list:
    """{host, model, size_gb, pinned} for every model an approved host holds."""
    autopilot.wait_model_sizes(10.0)
    sizes = autopilot._prod_model_sizes() or {}
    rows = []
    for e in _tower_gateway_entries():
        prov, mid = str(e.get("provider") or "llama"), e.get("id")
        if not mid:
            continue
        size_gb = float(sizes.get(f"{prov}:{mid}") or 0) / 1024.0
        try:
            pin = agent_registry.pinned_agent(prov, mid) or {}
        except Exception:  # noqa: BLE001 — an unreadable registry means unpinned
            pin = {}
        pin_host = str(pin.get("hostname") or "").lower()
        for host in e.get("catalog_hosts") or []:
            rows.append({"host": str(host), "model": str(mid), "size_gb": size_gb,
                         "pinned": str(host).lower() == pin_host and bool(pin_host)})
    return rows


def _forecast_ae_get(path: str):
    """GET on the alarm engine's management API; None when no alarm engine is configured."""
    if not _alarm_engine_url:
        return None
    return _ae_session.get(f"{_alarm_engine_url.rstrip('/')}{path}", timeout=(3, 20))


def _forecast_data(now: float, window_s: float):
    """CheckData bound to the live readers; never raises."""
    readers = {}
    try:
        by_agent = _forecast_agent_hostnames()
        readers = forecast_wiring.build_readers(
            ae_get=_forecast_ae_get,
            db_paths={"manager": DB_PATH, "audit": AUDIT_DB_PATH, "energy": ENERGY_DB_PATH},
            now=float(now), hosts=_forecast_hosts, host_samples=_forecast_host_samples,
            agent_rows=_forecast_agent_rows, host_of_agent=lambda aid: by_agent.get(str(aid or ""), ""),
            catalog=_forecast_catalog, latest_agent_version=_latest_agent_version,
            price_kwh=report_card._price_kwh, findings=_forecast_store.open)
    except Exception as e:  # noqa: BLE001 — a failed build leaves every check "failed", not the run
        log.warning("forecast readers unavailable: %s", type(e).__name__)
    return forecast_checks.CheckData(now=float(now), window_s=float(window_s),
                                     tz_offset_s=_forecast_tz_offset_s(), **readers)


def _forecast_audit_auto(info: dict) -> None:
    """Audit row for a forecast run or dismissal (no request context)."""
    action = str(info.get("action") or "forecast.run")
    event = _audit_event_for(action)
    if event in _AUDIT_CFG["disabled"]:
        return
    ok = bool(info.get("ok"))
    _audit_record((datetime.now(timezone.utc).isoformat(timespec="seconds"), str(info.get("actor") or "forecast"),
                   "operator", "", "session", "POST", "forecast", action, str(info.get("target") or ""),
                   200 if ok else 502, "ok" if ok else "error",
                   json.dumps(info.get("detail") or {}, default=str), event))


def _forecast_model_signals(model_id: str) -> dict:
    """What is known about the Tower model's quality, for the forecast effort tier; every lookup guarded."""
    mid = str(model_id or "")
    out: dict = {"score_pct": None, "size_b": None, "tool_grade": None, "tok_s": None}
    if not mid:
        return out
    try:
        out["score_pct"] = (_tower_evals.store.latest_for(mid) or {}).get("score_pct")
    except Exception as e:  # noqa: BLE001 — a missing evaluation only lowers the tier
        log.debug("forecast eval signal failed: %s", type(e).__name__)
    try:
        out["size_b"] = tower_check.size_b(mid)
    except Exception as e:  # noqa: BLE001
        log.debug("forecast size signal failed: %s", type(e).__name__)
    try:
        out["tool_grade"] = (_tower_checks.get(mid) or {}).get("grade")
    except Exception as e:  # noqa: BLE001
        log.debug("forecast tool-grade signal failed: %s", type(e).__name__)
    try:
        speeds = [r.get("gen_tps") for r in (bench_live.speed_table(str(DB_PATH), mid) or []) if r.get("gen_tps")]
        out["tok_s"] = min(speeds) if speeds else None
    except Exception as e:  # noqa: BLE001
        log.debug("forecast speed signal failed: %s", type(e).__name__)
    return out


forecast.init_tables(_jobs_conn())
_forecast_store = forecast.Store(_jobs_conn)
_forecast_tower = forecast_tower.TowerPass(
    _tower_store, registry_factory=_tower_registry, complete_stream=gateway.complete_stream,
    native_stream=gateway.native_chat_stream,
    entries=_tower_gateway_entries, server_args_of=_tower_server_args,
    tower_cfg=lambda: settings.manager.tower, forecast_cfg=lambda: settings.manager.forecast,
    report_violation=_tower_report_violation, host_alias=_forecast_host_alias,
    tz_offset_s=_forecast_tz_offset_s)
_forecast = forecast.Forecast(_jobs_service, _forecast_store, cfg=lambda: settings.manager.forecast,
                              data_factory=_forecast_data, alert_post=_ae_ingest_alert_id,
                              alert_close=_ae_alert_close, audit=_forecast_audit_auto,
                              tower_pass=_forecast_tower, model_signals=_forecast_model_signals,
                              tz_offset_s=_forecast_tz_offset_s)
forecast.register_routes(app, _forecast, role_of=auth.effective_role,
                         user_of=lambda: tower.session_user(_flask_session))
_tower_deps["forecast"] = _forecast.tower_view


# ── Forecast sampler (#1031): the series only the manager can measure ──
_forecast_log_errors = forecast_wiring.ErrorCounter()
logging.getLogger("llm-systems-manager").addHandler(_forecast_log_errors)
_forecast_push_state = {"failed": False}


def _push_forecast_metrics(points: list) -> None:
    """POST a forecast sampler metric batch to the alarm engine (#1031)."""
    _ae_metrics_batch(points, _forecast_push_state, "forecast")


def _forecast_backup_stat() -> tuple:
    """(age_s, bytes) of the newest scheduled backup archive; (None, None) when there is none."""
    files = _list_auto_backups()
    if not files:
        return None, None
    st = files[-1].stat()
    return max(0.0, time.time() - st.st_mtime), float(st.st_size)


def _forecast_agents_stale() -> float:
    return float(sum(1 for a in _forecast_approved_agents().values()
                     if agent_registry.agent_liveness(a) in ("stale", "down")))


_forecast_sampler = forecast_sampler.Sampler(
    read={"db_manager_bytes": lambda: forecast_wiring.db_bytes([DB_PATH], os.path.getsize),
          "db_audit_bytes": lambda: forecast_wiring.db_bytes([AUDIT_DB_PATH], os.path.getsize),
          "db_energy_bytes": lambda: forecast_wiring.db_bytes([ENERGY_DB_PATH], os.path.getsize),
          "db_wal_bytes": lambda: forecast_wiring.db_bytes(
              [f"{p}-wal" for p in (DB_PATH, AUDIT_DB_PATH, ENERGY_DB_PATH)], os.path.getsize),
          "backup_age_s": lambda: _forecast_backup_stat()[0],
          "backup_bytes": lambda: _forecast_backup_stat()[1],
          "agents_stale": _forecast_agents_stale,
          "model_loads": lambda: forecast_wiring.counter_value("model_loads"),
          "model_unloads": lambda: forecast_wiring.counter_value("model_unloads"),
          "model_wakes": lambda: forecast_wiring.counter_value("model_wakes"),
          "log_errors": lambda: float(_forecast_log_errors.n),
          "gateway": forecast_wiring.gateway_counts,
          "agents": lambda: forecast_wiring.agent_gaps(_forecast_agent_rows(), time.time())},
    push=_push_forecast_metrics, hostname=_HOSTNAME,
    enabled=lambda: bool(getattr(settings.manager.forecast, "enabled", False)))

_FORECAST_TICK_S = 60.0


def _start_forecast_ticker():
    """Daemon loop realigning the periodic forecast job with the live settings; None under pytest."""
    if "pytest" in sys.modules:
        return None

    def _loop():
        while not _shutting_down:
            try:
                _forecast.ensure_schedule()
            except Exception as e:  # noqa: BLE001 — one bad pass never kills the ticker
                log.debug("forecast ensure_schedule failed: %s", type(e).__name__)
            slept = 0.0
            while slept < _FORECAST_TICK_S and not _shutting_down:
                time.sleep(1.0)
                slept += 1.0

    t = _threading.Thread(target=_loop, name="forecast-ticker", daemon=True)
    t.start()
    return t


manager_users.init(
    DATA_DIR / "manager_users.json",
    threshold=settings.manager.auth.lockout_threshold,
    window_s=settings.manager.auth.lockout_window_s,
    duration_s=settings.manager.auth.lockout_duration_s,
)
manager_users.STORE.on_save = open_connections.user_saved
agent_registry.stream_links = direct_streams
# Seed the first admin from a provisioned credential, then retire the old shipped password.
# Skipped under pytest so the eager test import never writes the live store.
if "pytest" not in sys.modules:
    _seed_user, _seed_hash, _ = auth.auth_credential()
    _retired, _no_admin = manager_users.bootstrap(_seed_user, _seed_hash, auth.uses_retired_password)
    if _retired:
        log.warning("sign-in blocked for %s: the old shipped password is no longer accepted", ", ".join(_retired))
    if _no_admin:
        log.warning("the admin password is not set; for a temporary one run: %s", auth.reset_command())
manager_users.register_routes(app, ctx)


def _admin_route(f):
    """Decorator form of the ctx.require_admin gate (autopilot.register_routes
    wants `auth` as a decorator, not an inline call)."""
    @functools.wraps(f)
    def _wrapped(*a, **kw):
        deny = ctx.require_admin()
        if deny is not None:
            return deny
        return f(*a, **kw)
    return _wrapped


import autopilot  # type: ignore[import-not-found]  # sibling; #472
autopilot.audit_enabled = lambda: "autopilot.executor" not in _AUDIT_CFG["disabled"]
autopilot.speed_source = lambda model_id: bench_live.speed_table(str(DB_PATH), model_id)
autopilot.register_routes(app, ctx, auth=_admin_route)


# _proxy_to_primary + _proxy_stream_to_primary moved to proxies.py (PR M4).
# Call sites use proxies.proxy_to_primary(...) / proxies.proxy_stream_to_primary(...).


def _admin_provider_models(provider: str):
    deny = _require_admin()
    if deny is not None:
        return deny

    data = agent_registry.load_agents()
    glob = data.get("global") or {}
    pool = glob.get(f"{provider}_pool") or []
    agents_map = data.get("agents") or {}
    cap = providers.get(provider).capability_key

    # Walk the pool; if pool is empty, fall back to every approved
    # agent with the provider capability so the editor works pre-pool.
    candidates = []
    if pool:
        for aid in pool:
            a = agents_map.get(aid)
            if a and a.get("status") == "approved":
                candidates.append(a)
    else:
        for a in agents_map.values():
            if a.get("status") == "approved" and (a.get("capabilities") or {}).get(cap):
                candidates.append(a)

    seen: dict[str, list[str]] = {}
    errors: list[dict] = []
    for agent in candidates:
        resp, _tried, err = agent_registry.agent_request(
            "GET", agent, f"/{provider}/models",
            headers={"Authorization": f"Bearer {agent['token']}"},
            timeout=5,
        )
        if resp is None or not resp.ok:
            if err:
                log.warning("model-list fan-out: agent %s request failed: %s",
                            agent.get("hostname"), err)
            errors.append({
                "agent": agent.get("hostname"),
                "error": (resp.status_code if resp else "no-response"),
            })
            continue
        try:
            body = resp.json() or {}
        except Exception:
            errors.append({"agent": agent.get("hostname"), "error": "non-JSON response"})
            continue
        # /{provider}/models mirrors the server's OpenAI /v1/models which
        # returns {"object":"list","data":[{"id":"...","object":"model",...}]}
        for entry in (body.get("data") or body.get("models") or []):
            mid = (entry or {}).get("id") if isinstance(entry, dict) else entry
            if not mid:
                continue
            seen.setdefault(str(mid), []).append(agent.get("hostname") or agent["agent_id"][:8])

    out = [{"id": mid, "agents": sorted(set(hosts))} for mid, hosts in sorted(seen.items())]
    return jsonify({"ok": True, "models": out, "errors": errors})


def _admin_provider_pins(provider: str):
    deny = _require_admin()
    if deny is not None:
        return deny
    body = flask_request.get_json(force=True) or {}
    model_id = (body.get("model_id") or "").strip()
    agent_id = (body.get("agent_id") or "").strip()
    if not model_id:
        return jsonify({"ok": False, "error": "model_id required"}), 400
    spec = providers.get(provider)
    pin_key = spec.pin_dict_key
    cap = spec.capability_key

    with agent_registry.agents_lock:
        data = agent_registry.load_agents()
        glob = data.setdefault("global", {})
        pins = dict(glob.get(pin_key) or {})
        if agent_id:
            agent = data["agents"].get(agent_id)
            if not agent:
                return jsonify({"ok": False, "error": "unknown agent"}), 404
            if agent.get("status") != "approved":
                return jsonify({"ok": False, "error": "agent not approved"}), 400
            caps = agent.get("capabilities", {}) or {}
            if not caps.get(cap):
                return jsonify({"ok": False,
                                "error": f"agent does not advertise {cap} capability"}), 400
            pins[model_id] = agent_id
        else:
            pins.pop(model_id, None)
        glob[pin_key] = pins
        agent_registry.save_agents(data)
    log.info("%s update by %s: model=%s -> agent=%s",
             pin_key, flask_request.remote_addr, model_id, agent_id or "(cleared)")
    return jsonify({"ok": True, pin_key: pins})


# Per-provider admin routes: -models for pool-picker specs, -pins for any
# spec with a pin dict (llama URLs unchanged).
for _pname in providers.pool_provider_names():
    app.add_url_rule(f"/api/admin/{_pname}-models", endpoint=f"admin_{_pname}_models",
                     view_func=functools.partial(_admin_provider_models, provider=_pname),
                     methods=["GET"])
for _pname in providers.names():
    if getattr(providers.get(_pname), "pin_dict_key", None):
        app.add_url_rule(f"/api/admin/{_pname}-pins", endpoint=f"admin_{_pname}_pins",
                         view_func=functools.partial(_admin_provider_pins, provider=_pname),
                         methods=["POST"])


# ---------------------------------------------------------------------------
# Admin backup / restore — manager-side
# ---------------------------------------------------------------------------
# Builds an encrypted LSMENC archive (backend/_archive.py) containing every
# piece of operator state the manager owns: the unified TOML config, the
# agent registry, the internal CA pair, model_benchmarks SQLite, and the
# UI layout / alias files. Designed for migrating a 1-server prod install
# onto a split topology where the new servers inherit the old IPs — the
# new manager imports the archive and every existing remote agent keeps
# working without re-approval (CA + bearer tokens both survive).
# ---------------------------------------------------------------------------

import _archive  # type: ignore[import-not-found]  # sibling module; script dir is on sys.path

_MANAGER_EXPORT_FILES = [
    "config/llm-systems.toml",
    "data/agents.json",
    "data/internal-ca.crt",
    "data/internal-ca.key",
    "data/layout.json",
    "data/manager_auth.json",
    "data/manager_signing_key",
    "data/manager_users.json",
    "data/model_aliases.json",
    "data/model_profiles.json",
]
_MANAGER_EXPORT_SQLITE = list(manager_db.EXPORT_ENTRIES)
# Pre-rename archives carry data/metrics.db; the import writes it as manager.db.
_LEGACY_IMPORT_SQLITE = {manager_db.LEGACY_EXPORT_ENTRY: manager_db.EXPORT_ENTRIES[0]}
# Newest pre-import backups kept per destination file.
_PREIMPORT_KEEP = 5

# Two-layer import model. The export bundles EVERYTHING (so a single archive
# covers both use cases) but the import asks the operator which layers to
# apply:
#   - "config" (default ON): non-secret settings the operator wants to copy
#     between hosts — TOML, UI layout, model aliases, model_benchmarks DB.
#     Safe to import into ANY manager; the target keeps its own identity.
#   - "identity" (default OFF): the internal CA (cert + private key), the
#     manager HMAC secret, and the agent registry (bearer tokens). Importing
#     this REPLACES the target's identity with the archive's — every leaf
#     cert the target auto-issues from then on chains to the archive's CA,
#     and the archive's bearer tokens become this manager's bearer tokens.
#     ONLY opt in when migrating a manager to a new host and the fleet
#     should keep working without re-approval.
#
# This default flipped after a field incident where importing a dev archive
# into a fresh prod install silently replaced prod's freshly-generated CA
# with dev's CA, leaving prod cryptographically forked off dev. The new
# default ("config only") matches operator intuition for "copy my settings".
_MANAGER_EXPORT_CATEGORIES = {
    "config": frozenset({
        "config/llm-systems.toml",
        "data/layout.json",
        "data/model_aliases.json",
        "data/model_profiles.json",
        *manager_db.EXPORT_ENTRIES,
        manager_db.LEGACY_EXPORT_ENTRY,
    }),
    "identity": frozenset({
        "data/internal-ca.crt",
        "data/internal-ca.key",
        "data/manager_signing_key",
        "data/agents.json",
        "data/manager_auth.json",
        "data/manager_users.json",
    }),
}
_DEFAULT_IMPORT_CATEGORIES = ["config"]


_LAYOUT_ENTRY_RE = re.compile(rf"^data/layouts/({manager_users.USERNAME_PATTERN})\.json$")


def _is_layout_entry(arc_name: str) -> bool:
    """True for a per-user layout archive entry with a safe username."""
    m = _LAYOUT_ENTRY_RE.match(arc_name)
    return bool(m) and ".." not in m.group(1)


def _file_category(arc_name: str) -> str | None:
    """Return the category an archive entry belongs to, or None if it's not
    recognized (e.g. manifest.json, unexpected entry from a future version)."""
    if _is_layout_entry(arc_name):
        return "config"
    for cat, members in _MANAGER_EXPORT_CATEGORIES.items():
        if arc_name in members:
            return cat
    return None


def _build_manager_archive() -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for rel in _MANAGER_EXPORT_FILES:
        p = _REPO_ROOT_PATH / rel
        if p.is_file():
            files[rel] = p.read_bytes()
    layouts_dir = _REPO_ROOT_PATH / "data" / "layouts"
    if layouts_dir.is_dir():
        for p in sorted(layouts_dir.glob("*.json")):
            rel = f"data/layouts/{p.name}"
            if p.is_file() and _is_layout_entry(rel):
                files[rel] = p.read_bytes()
    for rel in _MANAGER_EXPORT_SQLITE:
        p = _REPO_ROOT_PATH / rel
        if p.is_file():
            files[rel] = _archive.sqlite_snapshot(str(p))
    return files


# Topology keys exposed in the import preview + patchable on apply.
# Each entry: (label, [(section, key), ...]). The first match wins on
# read; on write we patch every section/key in the list.
_TOPOLOGY_OVERRIDES = {
    "alarm_engine_url": ("Alarm engine URL",
                         [("manager", "alarm_engine_url")]),
    "influxdb_host":    ("InfluxDB host",
                         [("influxdb", "host")]),
    "influxdb_port":    ("InfluxDB port",
                         [("influxdb", "port")]),
    "influxdb_org":     ("InfluxDB org",
                         [("influxdb", "org")]),
    "influxdb_token_metrics":        ("InfluxDB token: metrics bucket",
                                      [("influxdb.tokens", "metrics")]),
    "influxdb_token_metrics_rollup": ("InfluxDB token: metrics_rollup bucket",
                                      [("influxdb.tokens", "metrics_rollup")]),
    "influxdb_token_admin":          ("InfluxDB token: admin (optional)",
                                      [("influxdb.tokens", "admin")]),
}


def _extract_toml_topology(toml_bytes: bytes) -> tuple[dict[str, Any], str | None]:
    """Returns (topology_values, parse_error). On parse failure, the
    first element is empty and the second carries the error string —
    surfaced through the import preview so the operator sees why their
    topology fields are blank instead of just getting silence."""
    import tomllib
    try:
        cfg = tomllib.loads(toml_bytes.decode("utf-8"))
    except Exception as e:
        log.warning("import preview: config TOML parse failed: %s: %s", type(e).__name__, e)
        return {}, "could not parse config TOML"
    out: dict[str, Any] = {}
    for ovr_key, (_label, paths) in _TOPOLOGY_OVERRIDES.items():
        for section, key in paths:
            node: Any = cfg
            for part in section.split("."):
                node = (node or {}).get(part) or {}
            if isinstance(node, dict) and key in node:
                out[ovr_key] = node[key]
                break
    return out, None


def _patch_toml_lines(toml_text: str,
                      overrides: dict[str, Any]) -> tuple[str, list[str]]:
    """Line-based TOML patcher. For each override (matching a key in
    _TOPOLOGY_OVERRIDES), find `key = <value>` inside the right
    section and rewrite just the value, preserving leading whitespace
    and any trailing comment. Returns (patched_text, applied_keys)."""
    if not overrides:
        return toml_text, []
    targets: dict[tuple[str, str], Any] = {}
    for ovr_key, value in overrides.items():
        if ovr_key not in _TOPOLOGY_OVERRIDES:
            continue
        if value is None or value == "":
            continue
        _label, paths = _TOPOLOGY_OVERRIDES[ovr_key]
        for section, key in paths:
            targets[(section, key)] = value
    if not targets:
        return toml_text, []
    # Splits `key = value` lines into named groups indent/key/sp/val/tail.
    # e.g. `  port = 8081  # c` → key=port, val=8081, tail="  # c".
    line_re = re.compile(
        r'^(?P<indent>\s*)(?P<key>[A-Za-z_][A-Za-z0-9_-]*)(?P<sp>\s*=\s*)'
        r'(?P<val>"(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|[^\s#]+)'
        r'(?P<tail>.*)$'
    )
    section_re = re.compile(r'^\s*\[(?P<name>[^\]]+)\]\s*(?:#.*)?$')
    current = ""
    applied: set[tuple[str, str]] = set()
    out_lines: list[str] = []
    for line in toml_text.splitlines(keepends=True):
        stripped = line.rstrip("\n").rstrip("\r")
        sm = section_re.match(stripped)
        if sm:
            current = sm.group("name").strip()
            out_lines.append(line)
            continue
        m = line_re.match(stripped)
        if m:
            key = m.group("key")
            tgt = targets.get((current, key))
            if tgt is not None:
                applied.add((current, key))
                if isinstance(tgt, bool):
                    val_repr = "true" if tgt else "false"
                elif isinstance(tgt, int):
                    val_repr = str(tgt)
                else:
                    s = str(tgt).replace("\\", "\\\\").replace('"', '\\"')
                    val_repr = f'"{s}"'
                eol = line[len(stripped):]  # preserve \n / \r\n
                out_lines.append(f'{m.group("indent")}{m.group("key")}{m.group("sp")}{val_repr}{m.group("tail")}{eol}')
                continue
        out_lines.append(line)
    return "".join(out_lines), [f"{s}.{k}" for s, k in sorted(applied)]


def _import_apply_manager(files: dict[str, bytes]) -> dict[str, Any]:
    """Write the supplied {arcname: bytes} mapping back to disk. Each
    target file is backed up to <path>.preimport.<ts>.bak before being
    rewritten, mode 0600, via write_durable."""
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    written: list[str] = []
    backups: list[str] = []
    allow = set(_MANAGER_EXPORT_FILES) | set(_MANAGER_EXPORT_SQLITE) | set(_LEGACY_IMPORT_SQLITE)
    for arc_name, data in files.items():
        if arc_name == "manifest.json":
            continue
        if arc_name not in allow and not _is_layout_entry(arc_name):
            log.warning("ignoring unexpected entry in import archive: %s", arc_name)
            continue
        dest = _REPO_ROOT_PATH / _LEGACY_IMPORT_SQLITE.get(arc_name, arc_name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            bak = f"{dest}.preimport.{ts}.bak"
            copy_private(dest, bak)
            backups.append(bak)
            _archive.prune_preimport_backups(str(dest), keep=_PREIMPORT_KEEP)
        # Order matters: clear stale -wal/-shm/-journal BEFORE swapping
        # the DB file so a SQLite opener arriving mid-swap never sees
        # (new DB + old sidecars) — that combination can roll a stale
        # WAL forward against the imported DB and silently overwrite
        # the imported rows with pre-import state.
        clear = (lambda d=str(dest): _archive.clear_sqlite_sidecars(d)) if arc_name.endswith(".db") else None
        write_durable(dest, data, before_replace=clear)
        written.append(str(dest))
    return {"written": written, "backups": backups, "ts": ts}


def _archive_manifest(component: str, files: dict[str, bytes],
                      extra: dict[str, Any] | None = None) -> bytes:
    manifest = {
        "component": component,
        "manager_version": __version__,
        "hostname": socket.gethostname(),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "file_count": len(files),
        "files": sorted([
            {"name": name, "size": len(data)}
            for name, data in files.items()
        ], key=lambda x: x["name"]),
    }
    if extra:
        manifest.update(extra)
    return json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")


def _build_manager_export_blob(password: "str | None") -> tuple[bytes, int]:
    """Pack + (optionally) encrypt the manager export archive. Shared by the
    manual export route and the backup scheduler. Returns (blob, file_count)."""
    files = _build_manager_archive()
    files["manifest.json"] = _archive_manifest("manager", files)
    tgz = _archive.pack_tar(files)
    return _archive.encrypt(tgz, password if password else None), len(files)


@app.route("/api/admin/export/manager", methods=["POST"])
def admin_export_manager():
    """Build and return the manager backup archive. POST body
    accepts {"password": "<>"}; empty/missing means an unencrypted
    archive (with a clear warning surfaced by the frontend)."""
    deny = _require_admin()
    if deny is not None:
        return deny
    body = flask_request.get_json(force=True, silent=True) or {}
    password = body.get("password") or ""
    try:
        blob, n_files = _build_manager_export_blob(password)
    except ValueError as e:
        return _err_json("invalid request", 400, exc=e)
    fname = f"lsm-manager-{socket.gethostname()}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.lsmenc"
    export_log.record("manager", len(blob))
    log.warning("manager export by %s (%d files, %d bytes, encrypted=%s)",
                flask_request.remote_addr, n_files, len(blob), bool(password))
    return app.response_class(
        blob, mimetype="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{fname}"',
            "X-Lsmenc-Encrypted": "1" if password else "0",
        },
    )


# ---------------------------------------------------------------------------
# Scheduled automatic backups (#218): a daemon thread writes export archives
# to data/backups/ on an interval, prunes past keep_last, records status.
# ---------------------------------------------------------------------------

_BACKUP_DIR = DATA_DIR / "backups"
_BACKUP_PREFIX = "lsm-auto-manager-"
_BACKUP_PREFIXES = {"manager": _BACKUP_PREFIX, "alarm_engine": "lsm-auto-ae-"}
_BACKUP_STAMP_RE = re.compile(r"-(\d{8}-\d{6})\.lsmenc$")
_BACKUP_STATUS_FILE = _BACKUP_DIR / "last_backup.json"
export_log.configure(DATA_DIR / "last_export.json")
_backup_status_lock = _threading.Lock()
_backup_status: dict = {}


def _backup_cfg() -> tuple[bool, float, int, str]:
    """Non-secret [manager.backup] values; the passphrase is fetched separately
    so log-safe fields never share a data path with it."""
    b = getattr(settings.manager, "backup", None)
    enabled = bool(getattr(b, "enabled", True))
    interval_h = float(getattr(b, "interval_hours", 24.0) or 0.0)
    keep_last = max(1, int(getattr(b, "keep_last", 7) or 7))
    mirror_dir = str(getattr(b, "mirror_dir", "") or "")
    return enabled, interval_h, keep_last, mirror_dir


def _backup_passphrase() -> str:
    return str(getattr(getattr(settings.manager, "backup", None), "passphrase", "") or "")


_BACKUP_KEYS = ("enabled", "interval_hours", "keep_last", "passphrase", "mirror_dir")
_backup_cfg_mtime: "float | None" = None


def _backup_reload_config() -> None:
    """Re-apply [manager.backup] from the on-disk config onto the live settings (hot)."""
    global _backup_cfg_mtime
    try:
        path = settings_toml_io.resolve_config_path()
        _backup_cfg_mtime = path.stat().st_mtime if path.is_file() else None
        snap = settings_catalog._snapshot().manager.backup
        live = getattr(settings.manager, "backup", None)
        if live is None:
            return
        for k in _BACKUP_KEYS:
            setattr(live, k, getattr(snap, k))
    except Exception as e:
        log.warning("backup config reload failed (runtime keeps previous values): %s", e)


def _backup_reload_if_changed() -> None:
    """Reload [manager.backup] when the config file's mtime moved (hand edits)."""
    try:
        path = settings_toml_io.resolve_config_path()
        mtime = path.stat().st_mtime if path.is_file() else None
    except OSError:
        return
    if mtime != _backup_cfg_mtime:
        _backup_reload_config()


_HOT_RELOADERS["manager.backup."] = _backup_reload_config


def _validate_backup_mirror_dir(value: str) -> "str | None":
    """Error text when the mirror directory can't be used by this process; None when it can."""
    if not value:
        return None
    p = Path(value)
    if not p.is_absolute():
        return "must be an absolute path"
    try:
        if p.exists():
            if not p.is_dir():
                return "exists but is not a directory"
        else:
            p.mkdir(parents=True)
    except OSError as e:
        return f"cannot create the directory: {e.strerror or e}"
    if not os.access(p, os.R_OK | os.W_OK | os.X_OK):
        return "not readable and writable by the manager's service user"
    return None


_SETTINGS_VALIDATORS["manager.backup.mirror_dir"] = _validate_backup_mirror_dir


_BENCH_BASELINE_KEYS = ("enabled", "nightly_at", "on_build_change", "promote_on_build_change", "regression_pct")


def _bench_baseline_reload_config() -> None:
    """Re-apply [manager.bench_baselines] from the on-disk config onto the live settings (hot)."""
    try:
        snap = settings_catalog._snapshot().manager.bench_baselines
        live = getattr(settings.manager, "bench_baselines", None)
        if live is None:
            return
        for k in _BENCH_BASELINE_KEYS:
            setattr(live, k, getattr(snap, k))
    except Exception as e:
        log.warning("bench baseline config reload failed (runtime keeps previous values): %s", e)


_HOT_RELOADERS["manager.bench_baselines."] = _bench_baseline_reload_config


_TOWER_KEYS = ("enabled", "model", "tool_mode", "capabilities", "off_topic", "report_violations",
               "disabled_tools", "diagnose_alarms", "diagnose_timeout_s", "playbooks_auto", "min_severity", "max_tool_calls",
               "max_tokens", "temperature", "thinking", "request_timeout_s", "fallback", "history_days", "discord", "debug")


def _tower_reload_config() -> None:
    """Re-apply [manager.tower] from the on-disk config onto the live settings (hot)."""
    try:
        snap = settings_catalog._snapshot().manager.tower
        live = getattr(settings.manager, "tower", None)
        if live is None:
            return
        def _check_inputs(t):
            return (t.model, t.tool_mode, t.capabilities, tuple(t.disabled_tools or []))
        before = _check_inputs(live)
        for k in _TOWER_KEYS:
            setattr(live, k, getattr(snap, k))
        if _check_inputs(live) != before:
            _tower_checks.forget()
    except Exception as e:
        log.warning("tower config reload failed (runtime keeps previous values): %s", e)
    _apply_debug_loggers()


_HOT_RELOADERS["manager.tower."] = _tower_reload_config
_apply_debug_loggers()


_FORECAST_KEYS = ("enabled", "every", "every_hours", "run_day", "at", "checks_disabled", "window_days", "alerts",
                  "alert_min_severity", "tower_effort", "tower_history", "digest_day", "digest_at")


def _forecast_reload_config() -> None:
    """Re-apply [manager.forecast] from the on-disk config onto the live settings (hot)."""
    try:
        snap = settings_catalog._snapshot().manager.forecast
        live = getattr(settings.manager, "forecast", None)
        if live is None:
            return
        for k in _FORECAST_KEYS:
            setattr(live, k, getattr(snap, k))
    except Exception as e:
        log.warning("forecast config reload failed (runtime keeps previous values): %s", e)
    try:
        _forecast.ensure_schedule()
    except Exception as e:  # noqa: BLE001 — the ticker re-aligns within a minute anyway
        log.debug("forecast reschedule after reload failed: %s", type(e).__name__)


_HOT_RELOADERS["manager.forecast."] = _forecast_reload_config


_AGENTS_HOT_KEYS = ("enrollment_mode", "enrollment_window_min", "enrollment_secret",
                    "stale_after_s", "down_after_s", "liveness_watch_interval_s")


def _agents_reload_config() -> None:
    """Re-apply the [manager.agents] enrollment and liveness keys from the on-disk config onto the live settings (hot)."""
    try:
        snap = settings_catalog._snapshot().manager.agents
        mode_changed = snap.enrollment_mode != settings.manager.agents.enrollment_mode
        for k in _AGENTS_HOT_KEYS:
            setattr(settings.manager.agents, k, getattr(snap, k))
        if mode_changed:
            agent_registry.clear_enrollment_override()
    except Exception as e:
        log.warning("agents config reload failed (runtime keeps previous values): %s", e)


_HOT_RELOADERS["manager.agents."] = _agents_reload_config


@app.route("/api/agents/enrollment-secret", methods=["GET", "POST"])
def agents_enrollment_secret():
    """Admin: read the enrollment secret, or mint a new one and apply it without a restart."""
    deny = _require_admin()
    if deny is not None:
        return deny
    if flask_request.method == "GET":
        cur = agent_registry.enrollment_secret()
        return jsonify({"ok": True, "secret": cur, "set": bool(cur)})
    body = flask_request.get_json(silent=True) or {}
    if body.get("action") != "rotate":
        return jsonify({"ok": False, "error": "action must be rotate"}), 400
    new = secrets.token_hex(32)
    try:
        settings_toml_io.apply_patches({"manager.agents.enrollment_secret": new})
    except settings_toml_io.SettingsIOError as e:
        return _err_json("config file unreadable", 500, exc=e)
    _agents_reload_config()
    log.warning("enrollment secret rotated by %s", flask_request.remote_addr)
    return jsonify({"ok": True, "secret": new, "set": True})


@app.route("/api/pki/ca", methods=["GET"])
def pki_ca():
    """Public: the internal CA certificate, its fingerprint and the manager's https URL."""
    ca_cert, _ca_key, _pki = _pki_ensure_ca()
    from cryptography.hazmat.primitives.serialization import Encoding as _Enc
    pem = ca_cert.public_bytes(_Enc.PEM).decode("ascii")
    resp = jsonify({"ok": True, "ca_pem": pem,
                    "fingerprint": agent_registry.ca_fingerprint(),
                    "https_url": agent_registry.manager_https_url()})
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _validate_nightly_at(value: str) -> "str | None":
    """Error text unless value is blank or HH:MM."""
    if not str(value or "").strip() or bench_baseline.parse_hhmm(value) is not None:
        return None
    return "use HH:MM (24-hour) or leave blank"


_SETTINGS_VALIDATORS["manager.bench_baselines.nightly_at"] = _validate_nightly_at


def _backup_component_of(name: str) -> "str | None":
    """Component owning a scheduler-named archive, None for anything else."""
    return next((c for c, pfx in _BACKUP_PREFIXES.items() if name.startswith(pfx)), None)


def _backup_run_stamp(name: str) -> str:
    """The YYYYMMDD-HHMMSS run label shared by one run's archives."""
    m = _BACKUP_STAMP_RE.search(name)
    return m.group(1) if m else ""


def _list_auto_backups() -> "list[Path]":
    """Scheduler-named archives of every component, oldest run first."""
    try:
        found = [p for p in _BACKUP_DIR.glob("lsm-auto-*.lsmenc")
                 if _backup_component_of(p.name) and _backup_run_stamp(p.name)]
    except OSError as e:
        log.warning("backup dir listing failed (%s): %s", _BACKUP_DIR, e)
        return []
    return sorted(found, key=lambda p: (_backup_run_stamp(p.name), p.name))


def _set_backup_status(st: dict) -> None:
    with _backup_status_lock:
        _backup_status.clear()
        _backup_status.update(st)
    try:
        write_durable(_BACKUP_STATUS_FILE, json.dumps(st))
    except OSError as e:
        log.warning("backup status write failed: %s", e)


def _get_backup_status() -> dict:
    with _backup_status_lock:
        if _backup_status:
            return dict(_backup_status)
    try:
        with open(_BACKUP_STATUS_FILE) as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _prune_auto_backups(keep_last: int) -> int:
    """Delete every archive outside the newest keep_last runs; a run's
    manager and alarm-engine archives are kept or dropped together."""
    if keep_last <= 0:
        return 0
    files = _list_auto_backups()
    runs = sorted({_backup_run_stamp(p.name) for p in files})
    keep = set(runs[-keep_last:])
    removed = 0
    for p in files:
        if _backup_run_stamp(p.name) in keep:
            continue
        try:
            p.unlink()
            removed += 1
        except OSError as e:
            log.warning("backup prune failed for %s: %s", p.name, e)
    return removed


class _AeBackupSkipped(Exception):
    """The alarm engine is outside scheduled runs by configuration."""


class _AeBackupError(Exception):
    """Alarm-engine archive fetch failure: kind + API-safe detail + remedy."""
    def __init__(self, kind: str, detail: str, remedy: str):
        super().__init__(f"{kind} — {detail}")
        self.kind, self.detail, self.remedy = kind, detail, remedy


def _ae_backup_coverage() -> "str | None":
    """Why the alarm engine is outside scheduled runs, None when it is covered."""
    if not (_alarm_engine_url or "").strip():
        return "no [manager].alarm_engine_url is configured, so scheduled runs cover the manager only"
    if not str(getattr(settings.alarm_engine, "management_token", "") or "").strip():
        return ("[alarm_engine].management_token is unset, and the alarm engine's export route "
                "accepts nothing else — set the same token on both hosts and restart both services")
    return None


def _fetch_ae_export_blob(passphrase: str) -> bytes:
    """Pull the alarm engine's own export archive over its management-token route."""
    base = (_alarm_engine_url or "").rstrip("/")
    if not base:
        raise _AeBackupError("unconfigured", "no alarm engine URL",
                             "Set [manager].alarm_engine_url so scheduled runs can reach the alarm engine.")
    url = base + "/api/alarm/admin/export"
    try:
        r = _ae_session.post(url, json={"password": passphrase or ""}, timeout=(5, 120))
    except Exception as e:
        fail = _ae_config_failure(None, f"{_ae_exc_phrase(e)} — {url}", route="/api/alarm/admin/export")
        raise _AeBackupError(fail["kind"], fail["detail"], fail["remedy"]) from e
    if r.status_code != 200:
        fail = _ae_config_failure(r.status_code, f"HTTP {r.status_code} from {url}",
                                  route="/api/alarm/admin/export")
        raise _AeBackupError(fail["kind"], fail["detail"], fail["remedy"])
    blob = r.content or b""
    encrypted = _archive.sniff_encrypted(blob)
    if encrypted is None:
        raise _AeBackupError("http", f"unexpected response body from {url}",
                             "The alarm engine answered with something other than an archive — check its log on that host.")
    if encrypted != bool(passphrase):
        raise _AeBackupError("http", f"archive encryption does not match the passphrase ({url})",
                             "The alarm engine ignored the backup passphrase — upgrade that host's build.")
    return blob


_backup_run_lock = threading.Lock()


def _run_scheduled_backup(passphrase: str, keep_last: int, mirror_dir: str) -> dict:
    # One archive at a time: the scheduler thread and backup-now share this lock.
    with _backup_run_lock:
        return _run_scheduled_backup_locked(passphrase, keep_last, mirror_dir)


def _write_auto_backup(component: str, ts_label: str, blob: bytes) -> Path:
    dest = _BACKUP_DIR / f"{_BACKUP_PREFIXES[component]}{_local_hostname()}-{ts_label}.lsmenc"
    write_durable(dest, blob)
    return dest


def _run_scheduled_backup_locked(passphrase: str, keep_last: int, mirror_dir: str) -> dict:
    """One run: manager archive, then the alarm engine's, both under one run
    stamp. `ok` tracks the manager; `partial` flags a missing AE archive."""
    t0 = time.time()
    ts_label = datetime.now().strftime("%Y%m%d-%H%M%S")
    st: dict = {"ts": time.time(), "ok": False, "partial": False, "file": None, "bytes": 0,
                "error": None, "encrypted": bool(passphrase),
                "components": {"manager": {"ok": False, "file": None, "bytes": 0, "files": 0, "error": None},
                               "alarm_engine": {"ok": False, "file": None, "bytes": 0, "error": None,
                                                "remedy": None, "skipped": None}}}
    written: "list[Path]" = []
    try:
        _BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(_BACKUP_DIR, 0o700)
        blob, n_files = _build_manager_export_blob(passphrase or None)
        dest = _write_auto_backup("manager", ts_label, blob)
        written.append(dest)
        st.update({"ok": True, "file": dest.name, "bytes": len(blob), "files": n_files})
        st["components"]["manager"].update({"ok": True, "file": dest.name, "bytes": len(blob),
                                            "files": n_files})
        ae = st["components"]["alarm_engine"]
        uncovered = _ae_backup_coverage()
        try:
            if uncovered:
                raise _AeBackupSkipped(uncovered)
            ae_blob = _fetch_ae_export_blob(passphrase)
            ae_dest = _write_auto_backup("alarm_engine", ts_label, ae_blob)
            written.append(ae_dest)
            ae.update({"ok": True, "file": ae_dest.name, "bytes": len(ae_blob)})
        except _AeBackupSkipped as e:
            ae["skipped"] = str(e)
        except Exception as e:
            st["partial"] = True
            if isinstance(e, _AeBackupError):
                ae.update({"error": f"{e.kind} — {e.detail}", "remedy": e.remedy})
                log.error("scheduled backup: alarm engine archive skipped (%s — %s)", e.kind, e.detail)
            else:
                ae.update({"error": f"{type(e).__name__}: {e}",
                           "remedy": "Check the manager log for the traceback."})
                log.exception("scheduled backup: alarm engine archive failed")
        if mirror_dir:
            failed: "list[str]" = []
            mdir = Path(mirror_dir)
            for src in written:
                try:
                    mdir.mkdir(parents=True, exist_ok=True)
                    copy_private(src, mdir / src.name)
                except OSError as e:
                    failed.append(src.name)
                    st["mirror_error"] = str(e)
                    log.warning("backup mirror of %s to %s failed: %s", src.name, mirror_dir, e)
            st["mirrored"] = not failed
            st["mirror_failed"] = failed
        pruned = _prune_auto_backups(keep_last)
        st["duration_s"] = round(time.time() - t0, 2)
        log.info("scheduled backup %s: %s (%d bytes, %d files%s, %d pruned, %s)",
                 "partial" if st["partial"] else "ok", dest.name, len(blob), n_files,
                 f" + {ae['file']}" if ae["ok"] else ", no alarm-engine archive"
                 + (" (not covered)" if ae["skipped"] else ""), pruned,
                 "encrypted" if passphrase else "plaintext")
    except Exception as e:
        st["error"] = f"{type(e).__name__}: {e}"
        st["components"]["manager"]["error"] = st["error"]
        st["duration_s"] = round(time.time() - t0, 2)
        log.error("scheduled backup FAILED: %s", st["error"])
    _set_backup_status(st)
    return st


def _last_auto_backup_ts() -> float:
    files = _list_auto_backups()
    if not files:
        return 0.0
    try:
        return files[-1].stat().st_mtime
    except OSError:
        return 0.0


# Scheduler liveness, surfaced via /api/admin/backup-status.
_backup_sched_state: dict = {"running": False, "reason": "not started", "next_attempt": None}


def _backup_sched_eval() -> dict:
    """Scheduler inputs from the live [manager.backup]: active flag + reason
    plus the per-run arguments."""
    _backup_reload_if_changed()
    enabled, interval_h, keep_last, mirror_dir = _backup_cfg()
    passphrase = _backup_passphrase()
    if not enabled or interval_h <= 0:
        active, reason = False, "scheduled backups are disabled ([manager.backup])"
    elif passphrase and len(passphrase) < _archive.MIN_PASSWORD_LEN:
        active, reason = False, "passphrase shorter than the 12-char encryption minimum"
    else:
        active, reason = True, ""
    return {"active": active, "reason": reason, "interval_s": interval_h * 3600.0,
            "interval_h": interval_h, "keep_last": keep_last,
            "mirror_dir": mirror_dir, "passphrase": passphrase}


def _backup_due_ts(last_ts: float, last_ok: bool, interval_s: float, boot_due: float) -> float:
    """Next run: boot_due until something ran, else last run + interval
    (a failed run retries after 1h, capped at the interval)."""
    if not last_ts:
        return boot_due
    return last_ts + (interval_s if last_ok else min(interval_s, 3600.0))


def _backup_log_state(ev: dict) -> None:
    if not ev["active"]:
        emit = log.error if "passphrase" in ev["reason"] else log.info
        emit("  Scheduled backups: %s", ev["reason"])
        return
    log.info("  Scheduled backups: every %.1fh → %s (keep %d runs, %s, %s)",
             ev["interval_h"], _BACKUP_DIR, ev["keep_last"],
             "encrypted" if ev["passphrase"] else "plaintext",
             "manager only" if _ae_backup_coverage() else "manager + alarm engine")


def _backup_scheduler_loop() -> None:
    # Re-reads [manager.backup] every tick and runs when the due time passes.
    last_ts, last_ok = _last_auto_backup_ts(), True
    boot_due = time.time() + 120.0
    prev = None
    while not _shutting_down:
        try:
            ev = _backup_sched_eval()
            key = (ev["active"], ev["reason"], ev["interval_h"], ev["keep_last"], bool(ev["passphrase"]))
            if prev is not None and key != prev:
                _backup_log_state(ev)
            prev = key
            _backup_sched_state.update({"running": ev["active"], "reason": ev["reason"]})
            if not ev["active"]:
                _backup_sched_state["next_attempt"] = None
                time.sleep(5.0)
                continue
            due = _backup_due_ts(last_ts, last_ok, ev["interval_s"], boot_due)
            _backup_sched_state["next_attempt"] = due
            if time.time() >= due:
                st = _run_scheduled_backup(ev["passphrase"], ev["keep_last"], ev["mirror_dir"])
                last_ts, last_ok = time.time(), bool(st.get("ok"))
        except Exception as e:  # noqa: BLE001 — a failed pass is logged and the loop continues
            log.warning("backup scheduler pass failed (will retry): %s", e)
            last_ts, last_ok = time.time(), False
        time.sleep(5.0)


def _maybe_start_backup_scheduler() -> None:
    ev = _backup_sched_eval()
    _backup_sched_state.update({"running": ev["active"], "reason": ev["reason"]})
    _backup_log_state(ev)
    _threading.Thread(target=_backup_scheduler_loop,
                      name="backup-scheduler", daemon=True).start()


# Per-file row-count tables for the Database Performance card.
_DBSTATS_COUNTS = {
    "manager": {"benchmarks": "model_benchmarks", "report_cards": "report_cards", "tool_runs": "tool_runs",
                "jobs": "jobs", "tower_messages": "tower_messages"},
    "audit": {"audit_rows": "audit_log"},
    "energy": {"energy_rows": "energy_hourly"},
}


@app.route("/api/admin/dbstats/sqlite")
def admin_dbstats_sqlite():
    """Size, WAL and row counts of manager.db / audit.db / energy.db."""
    deny = _require_admin()
    if deny is not None:
        return deny
    out = {"ok": True}
    for key, path in _DB_PATHS.items():
        try:
            out[f"{key}_db"] = manager_db.sqlite_stats(path, _db_conn(path), _DBSTATS_COUNTS[key])
        except sqlite3.Error as e:
            out[f"{key}_db"] = {"file": path.name, "error": str(e)}
    return jsonify(out)


@app.route("/api/admin/backup-status")
def admin_backup_status():
    deny = _require_admin()
    if deny is not None:
        return deny
    enabled, interval_h, keep_last, mirror_dir = _backup_cfg()
    mdir = Path(mirror_dir) if mirror_dir else None
    backups = []
    for p in reversed(_list_auto_backups()):
        try:
            stat = p.stat()
            mirrored = (mdir / p.name).is_file() if mdir is not None else None
            backups.append({"file": p.name, "bytes": stat.st_size, "mtime": stat.st_mtime,
                            "mirrored": mirrored, "component": _backup_component_of(p.name),
                            "run": _backup_run_stamp(p.name)})
        except OSError:
            continue
    uncovered = _ae_backup_coverage()
    return jsonify({
        "ok": True,
        "enabled": enabled and interval_h > 0,
        "not_covered": {"alarm_engine": uncovered} if uncovered else {},
        "scheduler_running": bool(_backup_sched_state.get("running")),
        "disabled_reason": _backup_sched_state.get("reason") or None,
        "interval_hours": interval_h,
        "keep_last": keep_last,
        "encrypted": bool(_backup_passphrase()),
        "mirror_dir": mirror_dir,
        "last": _get_backup_status(),
        "last_export": export_log.last_export(),
        "next_due_ts": _backup_sched_state.get("next_attempt"),
        "backups": backups,
        "folder_bytes": sum(b["bytes"] for b in backups),
    })


@app.route("/api/admin/backup-archive/<path:name>")
def admin_backup_archive(name):
    """Serve one retained archive by exact file name from the backup-folder
    listing. 404 when the name is not listed or the file is already pruned."""
    deny = _require_admin()
    if deny is not None:
        return deny
    hit = next((p for p in _list_auto_backups() if p.name == name), None)
    if hit is None:
        return _err_json("no such archive", 404, detail=name)
    log.info("backup archive download by %s@%s (%s)",
             getattr(_flask_g, "auth_user", "?"), flask_request.remote_addr, hit.name)
    try:
        return send_file(hit, mimetype="application/octet-stream",
                         as_attachment=True, download_name=hit.name)
    except OSError as e:
        return _err_json("no such archive", 404, exc=e)


@app.route("/api/admin/backup-now", methods=["POST"])
def admin_backup_now():
    """Run one scheduler cycle synchronously; 409 when scheduling is off."""
    deny = _require_admin()
    if deny is not None:
        return deny
    ev = _backup_sched_eval()
    if not ev["active"]:
        return jsonify({"ok": False, "error": ev["reason"]}), 409
    st = _run_scheduled_backup(ev["passphrase"], ev["keep_last"], ev["mirror_dir"])
    ok = bool(st.get("ok"))
    # The exception text stays in the log; the API reports a fixed message.
    last = {**st, "error": None if ok else "backup failed; details are in the manager log"}
    return jsonify({"ok": ok, "last": last}), (200 if ok else 500)


def _read_import_blob() -> tuple[bytes | None, str, str | None]:
    """Extract uploaded archive + password from a multipart request.
    Returns (blob, password, error)."""
    f = flask_request.files.get("file")
    if not f:
        return None, "", "no 'file' field in upload"
    blob = f.read()
    password = flask_request.form.get("password") or ""
    return blob, password, None


def _parse_manifest(files: dict[str, bytes]) -> dict[str, Any]:
    raw = files.get("manifest.json")
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return {}


@app.route("/api/admin/import/manager/preview", methods=["POST"])
def admin_import_manager_preview():
    """Decrypt + unpack the upload, return manifest + entry list so the
    operator can confirm before applying."""
    deny = _require_admin()
    if deny is not None:
        return deny
    blob, password, err = _read_import_blob()
    if err:
        return jsonify({"ok": False, "error": err}), 400
    enc = _archive.sniff_encrypted(blob)
    if enc is None:
        return jsonify({"ok": False, "error": "not an LSMENC archive (bad magic)"}), 400
    try:
        payload = _archive.decrypt(blob, password)
    except ValueError as e:
        return _err_json("invalid request", 400, exc=e, encrypted=enc)
    try:
        files = _archive.unpack_tar(payload)
    except Exception as e:
        return _err_json("tar extraction failed", 400, exc=e)
    manifest = _parse_manifest(files)
    if manifest.get("component") and manifest["component"] != "manager":
        return jsonify({"ok": False,
                        "error": f"archive is for component '{manifest['component']}', "
                                 f"not 'manager'"}), 400
    entries = sorted([
        {"name": n, "size": len(d), "category": _file_category(n) or "other"}
        for n, d in files.items() if n != "manifest.json"
    ], key=lambda x: x["name"])
    # Surface which categories are PRESENT in this archive so the import
    # dialog can hide a toggle (e.g. "identity") when the archive has none
    # of those files. The default opt-in set lives here too so the frontend
    # doesn't need to hardcode it.
    cats_present = {e["category"] for e in entries if e["category"] != "other"}
    import_categories = {
        "available": sorted(cats_present),
        "default_apply": [c for c in _DEFAULT_IMPORT_CATEGORIES if c in cats_present],
        "labels": {
            "config":   "Config (TOML, layout, model aliases/profiles, benchmarks DB)",
            "identity": "Identity (internal CA, manager HMAC, agent registry, users + auth mode)",
        },
        "descriptions": {
            "config":   "Safe to import into any manager. Keeps the target's "
                        "own cryptographic identity intact.",
            "identity": "REPLACES this host's CA, HMAC secret, agent "
                        "registry, dashboard users (password hashes), and "
                        "auth-mode setting with the archive's. Only opt in "
                        "when migrating a manager to a new host and the "
                        "existing fleet + logins should carry over.",
        },
    }
    topology: dict[str, Any] = {}
    topology_error: str | None = None
    toml_bytes = files.get("config/llm-systems.toml")
    if toml_bytes:
        topology, topology_error = _extract_toml_topology(toml_bytes)
    topology_schema = [
        {"key": k, "label": label} for k, (label, _) in _TOPOLOGY_OVERRIDES.items()
    ]
    return jsonify({"ok": True, "encrypted": enc, "manifest": manifest,
                    "entries": entries, "topology": topology,
                    "topology_schema": topology_schema,
                    "topology_error": topology_error,
                    "import_categories": import_categories})


@app.route("/api/admin/import/manager/apply", methods=["POST"])
def admin_import_manager_apply():
    """Write the archive's contents to disk. Each touched file is
    backed up first. The manager does NOT auto-restart — the operator
    must restart the service for config and registry changes to take
    effect."""
    deny = _require_admin()
    if deny is not None:
        return deny
    blob, password, err = _read_import_blob()
    if err:
        return jsonify({"ok": False, "error": err}), 400
    try:
        payload = _archive.decrypt(blob, password)
        files = _archive.unpack_tar(payload)
    except ValueError as e:
        return _err_json("invalid request", 400, exc=e)
    manifest = _parse_manifest(files)
    if manifest.get("component") and manifest["component"] != "manager":
        return jsonify({"ok": False,
                        "error": f"archive is for '{manifest['component']}', not 'manager'"}), 400
    # Category filter. Default is config-only (see _DEFAULT_IMPORT_CATEGORIES) —
    # importing identity is an opt-in that the frontend's dialog asks the
    # operator to confirm explicitly, because it REPLACES the target's CA +
    # HMAC + agent registry with the archive's.
    cats_raw = flask_request.form.get("categories")
    if cats_raw:
        try:
            categories = json.loads(cats_raw)
            if not isinstance(categories, list) or \
               not all(isinstance(c, str) for c in categories):
                raise ValueError("categories must be a JSON array of strings")
        except Exception as e:
            return _err_json("bad categories", 400, exc=e)
    else:
        categories = list(_DEFAULT_IMPORT_CATEGORIES)
    unknown = [c for c in categories if c not in _MANAGER_EXPORT_CATEGORIES]
    if unknown:
        return jsonify({"ok": False,
                        "error": f"unknown import categories: {unknown}"}), 400
    keep = set().union(*(_MANAGER_EXPORT_CATEGORIES[c] for c in categories))
    # manifest.json is always preserved through unpack; _import_apply_manager
    # ignores it anyway via the explicit allow-list.
    skipped: list[str] = []
    filtered: dict[str, bytes] = {}
    for name, data in files.items():
        if name == "manifest.json" or name in keep or (
                "config" in categories and _is_layout_entry(name)):
            filtered[name] = data
        elif _file_category(name) is not None:
            skipped.append(name)
        # Anything else (unrecognized entries) drops through — _import_apply_manager
        # rejects unknown arc_names anyway via its allow-list.
    files = filtered
    # Topology overrides: multipart 'topology_overrides' field carries
    # a JSON dict {ovr_key: new_value}. Patched into the TOML bytes
    # before _import_apply_manager writes anything to disk.
    overrides_raw = flask_request.form.get("topology_overrides") or "{}"
    try:
        overrides = json.loads(overrides_raw) if overrides_raw else {}
        if not isinstance(overrides, dict):
            raise ValueError("topology_overrides must be a JSON object")
    except Exception as e:
        return _err_json("bad topology_overrides", 400, exc=e)
    patched_keys: list[str] = []
    if overrides and files.get("config/llm-systems.toml"):
        try:
            old_text = files["config/llm-systems.toml"].decode("utf-8")
            new_text, patched_keys = _patch_toml_lines(old_text, overrides)
            files["config/llm-systems.toml"] = new_text.encode("utf-8")
        except Exception as e:
            return _err_json("TOML patch failed", 400, exc=e)
    ca_restored = "data/internal-ca.crt" in files
    try:
        result = _import_apply_manager(files)
    except Exception as e:
        log.exception("manager import failed")
        return _err_json("internal error", 500, exc=e)
    ca_repush_marked = 0
    if ca_restored:
        # Mark every approved agent for cert-reissue, same as push-ca-to-agents.
        # Restore must still succeed even if this fails; log loudly if it does.
        try:
            ca_repush_marked = len(agent_registry.mark_agents_for_cert_reissue())
        except Exception:
            log.warning("import: failed to mark agents for CA re-push after "
                        "identity restore", exc_info=True)
            ca_repush_marked = 0
    log.warning("manager import applied by %s: categories=%s, %d files written, "
                "%d skipped (filtered out), backups=%s, patched=%s, ca_repush_marked=%s",
                flask_request.remote_addr, ",".join(categories),
                len(result["written"]), len(skipped), result["ts"],
                ",".join(patched_keys) or "none",
                ca_repush_marked if ca_restored else "n/a")
    return jsonify({"ok": True, **result, "patched_toml_keys": patched_keys,
                    "categories_applied": categories,
                    "skipped_by_category": skipped,
                    "ca_repush_marked": ca_repush_marked if ca_restored else None,
                    "note": "Restart the manager service for the imported "
                            "config + agent registry to take effect."})




@app.route("/api/agents/<agent_id>/status-check", methods=["POST"])
def agents_status_check(agent_id: str):
    deny = _require_admin()
    if deny is not None:
        return deny
    data = agent_registry.load_agents()
    agent = data["agents"].get(agent_id)
    if not agent or not agent.get("bind_url"):
        return jsonify({"ok": False, "error": "unknown agent or no bind_url"}), 404
    t0 = time.perf_counter()
    r, tried, err = agent_registry.agent_request("GET", agent, "/identify", timeout=5)
    dur_ms = (time.perf_counter() - t0) * 1000
    if r is None:
        return _err_json("upstream agent request failed", 502, detail=err,
                         tried=tried, latency_ms=round(dur_ms, 1))
    return jsonify({"ok": r.ok, "status_code": r.status_code,
                    "latency_ms": round(dur_ms, 1),
                    "tried": tried,
                    "data": r.json() if r.ok else "upstream agent returned an error"})


@app.route("/api/agents/<agent_id>/restart", methods=["POST"])
def agents_restart(agent_id: str):
    deny = _require_admin()
    if deny is not None:
        return deny
    data = agent_registry.load_agents()
    agent = data["agents"].get(agent_id)
    if not agent or not agent.get("bind_url") or not agent.get("token"):
        return jsonify({"ok": False, "error": "unknown agent or missing token"}), 404
    r, tried, err = agent_registry.agent_request(
        "POST", agent, "/agent/restart",
        headers={"Authorization": f"Bearer {agent['token']}"},
        timeout=5,
    )
    if r is None:
        return _err_json("upstream agent request failed", 502, detail=err, tried=tried)
    return jsonify({"ok": r.ok, "status_code": r.status_code, "tried": tried,
                    "data": r.json() if r.ok else "upstream agent returned an error"})


@app.route("/api/agents/<agent_id>/config-file", methods=["GET", "PUT"])
def agents_config_file(agent_id: str):
    """Admin-gated proxy to the agent's /agent/config-file (GET reads
    the on-disk agent_config.yaml; PUT writes new text after backing
    up the existing file). Body shape for PUT:
        {"text": "<full YAML>", "expected_mtime": <float from GET>}
    The agent validates that the YAML parses and that MANAGER_URL is
    present before rewriting. Restart the agent afterwards to apply."""
    deny = _require_admin()
    if deny is not None:
        return deny
    data = agent_registry.load_agents()
    agent = data["agents"].get(agent_id)
    if not agent or not agent.get("bind_url") or not agent.get("token"):
        return jsonify({"ok": False, "error": "unknown agent or missing token"}), 404
    headers = {"Authorization": f"Bearer {agent['token']}"}
    if flask_request.method == "GET":
        r, tried, err = agent_registry.agent_request(
            "GET", agent, "/agent/config-file", headers=headers, timeout=10,
        )
    else:
        body = flask_request.get_json(force=True, silent=True) or {}
        r, tried, err = agent_registry.agent_request(
            "PUT", agent, "/agent/config-file", headers=headers,
            json=body, timeout=15,
        )
    if r is None:
        return _err_json("upstream agent request failed", 502, detail=err, tried=tried)
    try:
        payload = r.json()
    except Exception:
        log.warning("agent config-file PUT: non-JSON upstream response (status %s)", r.status_code)
        payload = {"ok": r.ok, "raw": "upstream returned a non-JSON body"}
    return jsonify(payload), r.status_code


@app.route("/api/agents/<agent_id>/gpu-device", methods=["POST"])
def agents_gpu_device(agent_id: str):
    """Admin-gated proxy to the agent's /agent/gpu-device. Body: {"device": "<PCI address>" or ""}."""
    deny = _require_admin()
    if deny is not None:
        return deny
    data = agent_registry.load_agents()
    agent = data["agents"].get(agent_id)
    if not agent or not agent.get("bind_url") or not agent.get("token"):
        return jsonify({"ok": False, "error": "unknown agent or missing token"}), 404
    body = flask_request.get_json(force=True, silent=True)
    device = body.get("device") if isinstance(body, dict) and isinstance(body.get("device"), str) else ""
    r, tried, err = agent_registry.agent_request(
        "POST", agent, "/agent/gpu-device",
        headers={"Authorization": f"Bearer {agent['token']}"},
        json={"device": device}, timeout=10,
    )
    if r is None:
        return _err_json("upstream agent request failed", 502, detail=err, tried=tried)
    if r.status_code == 404:
        return jsonify({"ok": False, "error": "update this agent to pick its GPU from here"}), 409
    try:
        payload = r.json()
    except Exception:
        log.warning("agent gpu-device: non-JSON upstream response (status %s)", r.status_code)
        payload = {"ok": r.ok, "raw": "upstream returned a non-JSON body"}
    return jsonify(payload), r.status_code


@app.route("/api/agents/<agent_id>/log/tail", methods=["GET"])
def agents_log_tail(agent_id: str):
    """Admin-gated JSON proxy to the agent's /agent/log/tail."""
    deny = _require_admin()
    if deny is not None:
        return deny
    data = agent_registry.load_agents()
    agent = data["agents"].get(agent_id)
    if not agent or not agent.get("bind_url") or not agent.get("token"):
        return jsonify({"ok": False, "error": "unknown agent or missing token"}), 404
    r, tried, err = agent_registry.agent_request(
        "GET", agent, "/agent/log/tail",
        headers={"Authorization": f"Bearer {agent['token']}"},
        timeout=10,
    )
    if r is None:
        return _err_json("upstream agent request failed", 502, detail=err, tried=tried)
    if not r.ok:
        return jsonify({"ok": False, "error": "upstream agent error"}), r.status_code
    try:
        payload = r.json()
    except Exception:
        log.warning("agent log tail: non-JSON upstream response (status %s)", r.status_code)
        return jsonify({"ok": False, "error": "upstream returned a non-JSON body"}), 502
    return jsonify(payload), r.status_code


@app.route("/api/agents/<agent_id>/log/stream", methods=["GET"])
def agents_log_stream(agent_id: str):
    """Admin-gated SSE proxy to the agent's /agent/log/stream. Streams
    bytes verbatim — no payload mutation."""
    deny = _require_admin()
    if deny is not None:
        return deny
    data = agent_registry.load_agents()
    agent = data["agents"].get(agent_id)
    if not agent or not agent.get("bind_url") or not agent.get("token"):
        return jsonify({"ok": False, "error": "unknown agent or missing token"}), 404

    urls = agent_registry.agent_callback_urls(agent)
    if not urls:
        return jsonify({"ok": False, "error": "no callback URL recorded"}), 502

    if not stream_pool.POOL.try_acquire():
        return jsonify({"ok": False,
                        "error": "manager at stream capacity; retry shortly"}), 503
    slot_handed = False
    try:
        last_err = None
        for base in urls:
            full = f"{base}/agent/log/stream"
            try:
                upstream = agent_registry.agent_http(agent).get(
                    full,
                    headers={"Authorization": f"Bearer {agent['token']}"},
                    stream=True, timeout=(10, 60),  # agent keepalive 15s; reap a silent stream
                    **agent_registry.agent_tls_kwargs(full),
                )
                agent_registry.note_dial_result(agent, base, True)
                resp = app.response_class(
                    proxies.thread_pumped(upstream, "/agent/log/stream"),
                    mimetype=proxies.agent_reply_ctype(upstream.headers.get("Content-Type"),
                                                       "text/event-stream"),
                    headers={
                        "Cache-Control": "no-cache",
                        "X-Accel-Buffering": "no",
                        "X-Proxied-To": f"{agent['agent_id'][:8]}@{agent.get('hostname','?')}",
                    },
                    status=upstream.status_code,
                )
                resp.call_on_close(stream_pool.POOL.release)
                slot_handed = True
                return resp
            except Exception as e:
                agent_registry.note_dial_error(agent, base, e)
                last_err = f"{full}: {type(e).__name__}: {e}"
                continue
        return _err_json("all callback URLs failed", 502, detail=last_err)
    finally:
        if not slot_handed:
            stream_pool.POOL.release()


def _read_log_tail(path: str, tail_bytes: int = 50 * 1024) -> dict:
    """Last tail_bytes of a log file as whole lines; {ok, lines[, note]}."""
    try:
        size = os.path.getsize(path)
        offset = max(0, size - tail_bytes)
        with open(path, "rb") as f:
            if offset:
                f.seek(offset)
                f.readline()
            data = f.read()
        return {"ok": True, "lines": [ln.decode("utf-8", errors="replace").rstrip()
                                      for ln in data.splitlines()]}
    except FileNotFoundError:
        return {"ok": True, "lines": [], "note": "log file does not exist yet"}


def _tail_log_sse(path: str, keepalive_s: float, max_lifetime_s: float,
                  is_shutting_down=lambda: False):
    """Open path and seek to its end now; returns the SSE frame generator."""
    f = open(path, "rb")
    try:
        f.seek(0, os.SEEK_END)
    except Exception:
        f.close()
        raise
    return _tail_log_frames(f, path, keepalive_s, max_lifetime_s, is_shutting_down)


def _tail_log_frames(f, path: str, keepalive_s: float, max_lifetime_s: float,
                     is_shutting_down=lambda: False):
    """Yield SSE frames for lines appended to f; reopens on rotation, keepalive on idle."""
    def frame(obj: dict) -> str:
        return f"data: {json.dumps(obj)}\n\n"
    try:
        inode = os.fstat(f.fileno()).st_ino
        buf = b""
        idle = 0
        started = last_keepalive = time.time()
        while time.time() - started < max_lifetime_s and not is_shutting_down():
            chunk = f.read(65536)
            if chunk:
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    yield frame({"line": raw.decode("utf-8", errors="replace").rstrip()})
                last_keepalive = time.time()
                idle = 0
                continue
            idle += 1
            if idle % 4 == 0:
                try:
                    st = os.stat(path)
                    rotated = st.st_ino != inode or st.st_size < f.tell()
                except FileNotFoundError:
                    rotated = False
                if rotated:
                    f.close()
                    f = open(path, "rb")
                    inode = os.fstat(f.fileno()).st_ino
                    buf = b""
                    continue
            time.sleep(0.5)
            if time.time() - last_keepalive > keepalive_s:
                yield frame({"keepalive": True})
                last_keepalive = time.time()
    finally:
        f.close()


@app.route("/api/admin/log/tail", methods=["GET"])
def admin_log_tail():
    """Admin-gated tail of the manager's own log (last 50 KB as lines)."""
    deny = _require_admin()
    if deny is not None:
        return deny
    try:
        return jsonify(_read_log_tail(LOG_FILE))
    except OSError as e:
        return jsonify({"ok": False, "error": f"log unreadable: {type(e).__name__}"}), 500


@app.route("/api/admin/log/stream", methods=["GET"])
def admin_log_stream():
    """Admin-gated SSE tail -f of the manager's own log; holds a stream-pool slot."""
    deny = _require_admin()
    if deny is not None:
        return deny
    if not stream_pool.POOL.try_acquire():
        return jsonify({"ok": False,
                        "error": "manager at stream capacity; retry shortly"}), 503

    def generate():
        try:
            yield from _tail_log_sse(
                LOG_FILE,
                keepalive_s=float(getattr(settings.manager, "stream_keepalive_s", 8.0) or 8.0),
                max_lifetime_s=float(getattr(settings.manager, "stream_max_lifetime_s", 120.0) or 120.0),
                is_shutting_down=lambda: _shutting_down)
        except FileNotFoundError:
            yield f"data: {json.dumps({'error': 'log file does not exist yet'})}\n\n"
        except OSError as e:
            yield f"data: {json.dumps({'error': 'log unreadable: ' + type(e).__name__})}\n\n"

    from flask import stream_with_context
    try:
        resp = app.response_class(
            stream_with_context(generate()),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
        resp.call_on_close(stream_pool.POOL.release)
    except Exception:
        stream_pool.POOL.release()
        raise
    return resp


@app.route("/api/admin/alarm-engine/log/tail", methods=["GET"])
def admin_ae_log_tail():
    """Admin-gated proxy to the alarm engine's management-token log tail."""
    deny = _require_admin()
    if deny is not None:
        return deny
    base = (_alarm_engine_url or "").rstrip("/")
    if not base:
        return jsonify({"ok": False, "error": "alarm engine URL not configured"}), 500
    route = "/api/alarm/admin/log/tail"
    try:
        r = _ae_session.get(base + route, timeout=(3, 10))
    except Exception as e:
        fail = _ae_config_failure(None, _ae_exc_phrase(e), route=route)
        return jsonify({"ok": False, "error": fail["remedy"], "failure": fail}), 502
    if not r.ok:
        fail = _ae_config_failure(r.status_code, f"HTTP {r.status_code}", route=route)
        return jsonify({"ok": False, "error": fail["remedy"], "failure": fail}), 502
    try:
        return jsonify(r.json())
    except ValueError:
        return jsonify({"ok": False, "error": "alarm engine returned a non-JSON body"}), 502


@app.route("/api/admin/alarm-engine/log/stream", methods=["GET"])
def admin_ae_log_stream():
    """Admin-gated SSE proxy to the alarm engine's log stream; bytes pass through verbatim."""
    deny = _require_admin()
    if deny is not None:
        return deny
    base = (_alarm_engine_url or "").rstrip("/")
    if not base:
        return jsonify({"ok": False, "error": "alarm engine URL not configured"}), 500
    route = "/api/alarm/admin/log/stream"
    if not stream_pool.POOL.try_acquire():
        return jsonify({"ok": False,
                        "error": "manager at stream capacity; retry shortly"}), 503
    slot_handed = False
    try:
        try:
            upstream = _ae_session.get(base + route, stream=True, timeout=(5, 60))
        except Exception as e:
            fail = _ae_config_failure(None, _ae_exc_phrase(e), route=route)
            return jsonify({"ok": False, "error": fail["remedy"], "failure": fail}), 502
        if not upstream.ok:
            status = upstream.status_code
            upstream.close()
            fail = _ae_config_failure(status, f"HTTP {status}", route=route)
            return jsonify({"ok": False, "error": fail["remedy"], "failure": fail}), 502
        resp = app.response_class(
            proxies.thread_pumped(upstream, route),
            mimetype=proxies.agent_reply_ctype(upstream.headers.get("Content-Type"), "text/event-stream"),
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            status=upstream.status_code,
        )
        resp.call_on_close(stream_pool.POOL.release)
        slot_handed = True
        return resp
    finally:
        if not slot_handed:
            stream_pool.POOL.release()


def _maybe_rewrite_sse_frame(frame: bytes, latest_v: "str | None") -> bytes:
    """Parse an SSE frame; if it carries a `done` JSON payload without a
    `version_to` field, inject the manager's latest_agent_version so the
    admin tab can render before-and-after even on older agents whose code
    didn't include that field. All other frames pass through verbatim."""
    if not latest_v:
        return frame
    if b'"stage": "done"' not in frame and b'"stage":"done"' not in frame:
        return frame
    out_lines = []
    for line in frame.split(b"\n"):
        if line.startswith(b"data:"):
            payload = line[5:].strip()
            try:
                d = json.loads(payload)
                if isinstance(d, dict) and d.get("stage") == "done" and not d.get("version_to"):
                    d["version_to"] = latest_v
                    line = b"data: " + json.dumps(d).encode()
            except (json.JSONDecodeError, UnicodeDecodeError):
                pass
        out_lines.append(line)
    return b"\n".join(out_lines)


def _upstream_error_detail(upstream, limit=8192):
    """Bounded read of a non-SSE upstream body -> human detail string.
    Handles FastAPI {"detail":...}, {"msg"/"error"/"message":...}, or plain text."""
    raw = b""
    try:
        for chunk in upstream.iter_content(chunk_size=limit):
            if chunk:
                raw += chunk
                if len(raw) >= limit:
                    break
    except requests.exceptions.RequestException:
        pass
    text = raw[:limit].decode("utf-8", "replace").strip()
    try:
        d = json.loads(text)
    except (ValueError, TypeError):
        d = None
    if isinstance(d, dict):
        for k in ("detail", "msg", "error", "message"):
            v = d.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
    elif isinstance(d, str) and d.strip():
        return d.strip()
    return text[:500]


@app.route("/api/agents/<agent_id>/self-update", methods=["POST"])
def agents_self_update(agent_id: str):
    """Admin-gated SSE proxy to the agent's /agent/self-update endpoint.
    The agent runs `install.sh --update --from-self-update` (git pull +
    redeploy code + venv refresh, no systemd unit refresh, no service
    restart) and streams its stdout/stderr back. After the install
    succeeds, the agent SIGTERMs itself; systemd Restart=always brings
    the new code up. Browser sees the SSE stream end naturally."""
    deny = _require_admin()
    if deny is not None:
        return deny
    data = agent_registry.load_agents()
    agent = data["agents"].get(agent_id)
    if not agent or not agent.get("bind_url") or not agent.get("token"):
        return jsonify({"ok": False, "error": "unknown agent or missing token"}), 404

    urls = agent_registry.agent_callback_urls(agent)
    if not urls:
        return jsonify({"ok": False, "error": "no callback URL recorded"}), 502

    if not stream_pool.POOL.try_acquire():
        return jsonify({"ok": False,
                        "error": "manager at stream capacity; retry shortly"}), 503
    slot_handed = False
    try:
        last_err = None
        for base in urls:
            full = f"{base}/agent/self-update"
            try:
                upstream = agent_registry.agent_http(agent).post(
                    full,
                    headers={"Authorization": f"Bearer {agent['token']}"},
                    stream=True, timeout=(10, 60),  # agent emits a keepalive ≤10s during quiet pip phases
                    **agent_registry.agent_tls_kwargs(full),
                )
                agent_registry.note_dial_result(agent, base, True)
                # Non-SSE / error upstream (e.g. the frozen 501 JSON fallback):
                # emit a clean done(ok:false) frame at 200, not the raw body. (#403)
                ctype = upstream.headers.get("Content-Type", "")
                if upstream.status_code >= 400 or "text/event-stream" not in ctype.lower():
                    status = upstream.status_code
                    detail = _upstream_error_detail(upstream)
                    upstream.close()
                    payload = {"stage": "done", "ok": False, "rc": status,
                               "msg": f"agent returned HTTP {status}"
                                      + (f": {detail}" if detail else "")}
                    resp = app.response_class(
                        iter([f"data: {json.dumps(payload)}\n\n".encode()]),
                        mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                                 "X-Proxied-To": f"{agent['agent_id'][:8]}@{agent.get('hostname','?')}"},
                        status=200,
                    )
                    resp.call_on_close(stream_pool.POOL.release)
                    slot_handed = True
                    return resp
                # Inject the manager's latest_agent_version into the SSE
                # stream so the frontend sees version_to even on agents
                # whose code predates that field. Parses each frame, mutates
                # `done` payloads, also synthesizes a version_to line right
                # after the agent's version_before line so it shows mid-stream.
                latest_v = _latest_agent_version()
                def _gen():
                    buf = b""
                    injected_line = False
                    try:
                        for chunk in upstream.iter_content(chunk_size=None):
                            if not chunk:
                                continue
                            buf += chunk
                            while b"\n\n" in buf:
                                frame, buf = buf.split(b"\n\n", 1)
                                yield _maybe_rewrite_sse_frame(frame, latest_v) + b"\n\n"
                                if (not injected_line and latest_v
                                        and b"version_before" in frame):
                                    synth = json.dumps({"line": f"version_to:     {latest_v}"})
                                    yield f"data: {synth}\n\n".encode()
                                    injected_line = True
                        if buf:
                            yield _maybe_rewrite_sse_frame(buf, latest_v)
                    except requests.exceptions.RequestException:
                        pass  # upstream idle past read timeout / dropped — free the worker
                    finally:
                        upstream.close()
                log.info("self-update proxy → agent:%s host=%s",
                         agent["agent_id"][:8], agent.get("hostname"))
                resp = app.response_class(
                    _gen(),
                    mimetype="text/event-stream",
                    headers={
                        "Cache-Control": "no-cache",
                        "X-Accel-Buffering": "no",
                        "X-Proxied-To": f"{agent['agent_id'][:8]}@{agent.get('hostname','?')}",
                    },
                    status=upstream.status_code,
                )
                resp.call_on_close(stream_pool.POOL.release)
                slot_handed = True
                return resp
            except Exception as e:
                agent_registry.note_dial_error(agent, base, e)
                last_err = f"{full}: {type(e).__name__}: {e}"
                continue
        return _err_json("all callback URLs failed", 502, detail=last_err)
    finally:
        if not slot_handed:
            stream_pool.POOL.release()


def _agent_self_update_frames(agent: dict):
    """Yields the agent's self-update SSE payloads as dicts; raises RuntimeError when no callback URL answers."""
    last_err = "no callback URL recorded"
    for base in agent_registry.agent_callback_urls(agent):
        full = f"{base}/agent/self-update"
        try:
            upstream = agent_registry.agent_http(agent).post(
                full, headers={"Authorization": f"Bearer {agent['token']}"},
                stream=True, timeout=(10, 60), **agent_registry.agent_tls_kwargs(full))
        except Exception as e:  # noqa: BLE001 — try the next callback URL
            agent_registry.note_dial_error(agent, base, e)
            last_err = f"{type(e).__name__}: {e}"
            continue
        agent_registry.note_dial_result(agent, base, True)
        try:
            ctype = upstream.headers.get("Content-Type", "")
            if upstream.status_code >= 400 or "text/event-stream" not in ctype.lower():
                detail = _upstream_error_detail(upstream)
                yield {"stage": "done", "ok": False, "rc": upstream.status_code,
                       "msg": f"agent returned HTTP {upstream.status_code}" + (f": {detail}" if detail else "")}
                return
            buf = b""
            for chunk in upstream.iter_content(chunk_size=None):
                buf += chunk or b""
                while b"\n\n" in buf:
                    frame, buf = buf.split(b"\n\n", 1)
                    data = "".join(ln[5:].strip() for ln in frame.decode("utf-8", "replace").split("\n")
                                   if ln.startswith("data:"))
                    if not data:
                        continue
                    try:
                        yield json.loads(data)
                    except ValueError:
                        continue
        except requests.exceptions.RequestException:
            return
        finally:
            upstream.close()
        return
    raise RuntimeError(f"could not reach the agent ({last_err})")


def _update_all_record(user: str, item: dict, ok: bool) -> None:
    """Audit row per agent the Update all job updated, as the operator who started it."""
    if "agent.control" in _AUDIT_CFG["disabled"]:
        return
    aid = str(item.get("agent_id") or "")
    _audit_record((datetime.now(timezone.utc).isoformat(timespec="seconds"), user or "system", "admin",
                   "", "session", "POST", f"/api/agents/{aid}/self-update", "agent.self-update", aid,
                   200 if ok else 502, "ok" if ok else "error",
                   json.dumps({"via": "update-all", "name": item.get("name")}), "agent.control"))


_update_all = agent_update_all.UpdateAll(
    _jobs_service, load_agents=agent_registry.load_agents, latest_version=_latest_agent_version,
    update_available=agent_registry.agent_update_available, open_stream=_agent_self_update_frames,
    record_update=_update_all_record)


def _update_all_view(row: "dict | None", after: int) -> dict:
    if not row:
        return {"ok": True, "job": None, "lines": [], "next": 0}
    lines, nxt = _update_all.lines(row["id"], after)
    job = _jobs_service.view(row, detail=True)
    return {"ok": True, "job": {k: job.get(k) for k in ("id", "status", "message", "label", "user", "state", "result",
                                                        "created_local", "resolved_local")},
            "lines": lines, "next": nxt}


@app.route("/api/agents/update-all", methods=["GET", "POST"])
def agents_update_all():
    """POST starts the manager-side Update all job; GET returns the running (else latest) job and its new output."""
    deny = _require_admin()
    if deny is not None:
        return deny
    if flask_request.method == "POST":
        row, err, p = _update_all.start(user=tower.session_user(_flask_session) or "", role="admin")
        if err:
            return jsonify({"ok": False, "error": err, **p}), 409
        return jsonify({**_update_all_view(row, 0), **p})
    job_id = flask_request.args.get("job") or ""
    row = _jobs_service.get(job_id) if job_id else (_update_all.live() or _update_all.latest())
    if row is not None and row.get("kind") != agent_update_all.KIND:
        row = None
    try:
        after = int(flask_request.args.get("after") or 0)
    except ValueError:
        after = 0
    return jsonify(_update_all_view(row, after))




# OpenClaw analytics — the `/api/openclaw/analytics` route and every
# helper that feeds it (session-file parsing, per-agent aggregation,
# cross-agent merges, flow/task/delivery analytics, anomaly detection,
# trend computation) plus the 4 OPENCLAW_* path constants and 5 caches
# moved to openclaw.py (PR M5). Wired above (line ~2926) via
# `openclaw.register_routes(app, ctx)`, alongside the auth /
# agent_registry / terminal / proxies wire-ups.


# Alarm engine proxy (/api/alarm/*) + the /ws/alarm 426 stub moved to
# proxies.py (PR M4). The real WS bridge — _maybe_start_alarm_ws_proxy
# below — stays here; it's a standalone websockets-server thread, not a
# Flask route.


# Manager /health — answered without auth (path is in auth.AUTH_OPEN_PATHS). Used
# by external monitors and the dashboard's own probes; returning a tiny JSON
# body keeps load balancers / curl checks happy and stops the 404 log spam.
@app.route("/health", methods=["GET"])
def manager_health():
    return jsonify({
        "status": "ok",
        "version": __version__,
        "uptime_s": round(time.time() - _manager_startup_ts, 1),
    })


# Alarm-engine frontend serving (/alarm/<path>) + _ae_ws_url_for_browser +
# _inject_alarm_ws_url + _ALARM_FRONTEND_DIR + mimetypes init moved to
# proxies.py (PR M4). Main's index() route still needs the browser-dialable
# WS URL — it now reads it via proxies.ae_ws_url_for_browser().


# ─────────────────────────────────────────────────────────────────────
# Manager-side TLS server bring-up
# Defined here (before __main__) because the main block calls them.
# ─────────────────────────────────────────────────────────────────────
def _canon_host(h: str) -> str:
    """Canonical form for SAN comparison: IPs normalized, DNS names as-is."""
    import ipaddress
    try:
        return str(ipaddress.ip_address(h))
    except ValueError:
        return h


def _custom_manager_tls_files(quiet: bool = False) -> "tuple[Path, Path] | None":
    """Operator [manager].tls_cert_file/tls_key_file pair, or None.
    Relative paths resolve against the repo root."""
    crt = str(getattr(settings.manager, "tls_cert_file", "") or "").strip()
    key = str(getattr(settings.manager, "tls_key_file", "") or "").strip()
    if not crt and not key:
        return None
    if not crt or not key:
        if not quiet:
            log.warning("  Manager TLS: only one of tls_cert_file/tls_key_file is set "
                        "— ignoring; serving the internal-CA cert only")
        return None
    crt_p = Path(crt) if Path(crt).is_absolute() else _REPO_ROOT_PATH / crt
    key_p = Path(key) if Path(key).is_absolute() else _REPO_ROOT_PATH / key
    ok = (crt_p.is_file() and os.access(crt_p, os.R_OK)
          and key_p.is_file() and os.access(key_p, os.R_OK))
    if not ok:
        if not quiet:
            log.warning("  Manager TLS: tls_cert_file/tls_key_file set but unreadable "
                        "(%s, %s) — serving the internal-CA cert only", crt_p, key_p)
        return None
    if not quiet and key_p.stat().st_mode & 0o077:
        log.warning("  Manager TLS: %s is group/world-readable — consider chmod 0600", key_p)
    return crt_p, key_p


def _cert_san_hostnames(crt_path: Path) -> "list[str]":
    """DNS SANs of a PEM cert, lowercased; [] on any parse failure."""
    try:
        from cryptography import x509 as _x
        cert = _x.load_pem_x509_certificate(crt_path.read_bytes())
        ext = cert.extensions.get_extension_for_oid(_x.ObjectIdentifier("2.5.29.17"))
        return [str(n.value).lower() for n in ext.value if isinstance(n, _x.DNSName)]
    except Exception:
        return []


def _cert_has_role(path: Path, role: str) -> bool:
    """True when the certificate at `path` carries the reserved name of `role`."""
    try:
        return _pki_ensure_ca()[2].role_name(role) in _cert_san_hostnames(path)
    except Exception:
        return False


def _sni_matches(servername: "str | None", san_hosts: "list[str]") -> bool:
    """True when a TLS SNI hostname matches a SAN entry
    (wildcard covers exactly one leftmost label)."""
    if not servername:
        return False
    h = servername.lower().rstrip(".")
    for san in san_hosts:
        if san == h:
            return True
        if san.startswith("*.") and "." in h and h.split(".", 1)[1] == san[2:]:
            return True
    return False


def _ensure_manager_server_cert() -> None:
    """Generate (or refresh) data/manager-tls.{crt,key} signed by the
    internal CA. SAN includes the manager's hostname + the IP a
    typical agent would dial. Re-issues automatically when within 30
    days of expiry."""
    crt_path = DATA_DIR / "manager-tls.crt"
    key_path = DATA_DIR / "manager-tls.key"

    need_new = True
    if crt_path.is_file() and key_path.is_file():
        try:
            from cryptography import x509 as _x509
            cur = _x509.load_pem_x509_certificate(crt_path.read_bytes())
            remaining = (cur.not_valid_after_utc - datetime.now(timezone.utc)).days
            need_new = remaining < 30
            # Force a reissue if SAN is missing localhost/127.0.0.1 —
            # earlier versions of this function omitted those, breaking
            # `curl https://localhost:5443` verification.
            try:
                ext = cur.extensions.get_extension_for_oid(
                    _x509.ObjectIdentifier("2.5.29.17")  # SAN
                )
                san = ext.value  # SubjectAlternativeName
                has_localhost   = any(getattr(n, "value", None) == "localhost"
                                      for n in san if isinstance(n, _x509.DNSName))
                has_loopback_ip = any(str(getattr(n, "value", "")) == "127.0.0.1"
                                      for n in san if isinstance(n, _x509.IPAddress))
                if not (has_localhost and has_loopback_ip):
                    log.info("  Manager TLS cert: missing localhost/127.0.0.1 SAN — reissuing")
                    need_new = True
                # Reissue if a configured public host isn't already covered.
                san_vals = {str(getattr(n, "value", "")) for n in san
                            if isinstance(n, (_x509.DNSName, _x509.IPAddress))}
                missing = [h for h in _manager_public_hosts()
                           if _canon_host(h) not in san_vals]
                if missing:
                    log.info("  Manager TLS cert: missing public-host SAN %s — reissuing",
                             ", ".join(missing))
                    need_new = True
                if not _cert_has_role(crt_path, "manager"):
                    log.info("  Manager TLS cert: no role name — reissuing")
                    need_new = True
            except Exception:
                # If SAN can't be parsed, safer to reissue than to keep.
                need_new = True
            # Also force-reissue if the cert lacks the AuthorityKeyIdentifier
            # extension — OpenSSL 3.x (Python 3.13+) rejects such certs
            # at chain verification time. See _pki.AKI_FIX_TS for context.
            try:
                cur.extensions.get_extension_for_oid(
                    _x509.ObjectIdentifier("2.5.29.35")  # authorityKeyIdentifier
                )
            except _x509.ExtensionNotFound:
                log.info("  Manager TLS cert: missing AuthorityKeyIdentifier — reissuing")
                need_new = True
            except Exception:
                need_new = True
            # Force-reissue if the cert was issued before our last PKI
            # bump (e.g., earlier today's cert may have a stale SAN IP
            # from gethostbyname(hostname) → 127.0.1.1). Cheaper than
            # decoding the full SAN.
            with best_effort("manager cert: check PKI-fix reissue"):
                _, _, _pki_for_aki = _pki_ensure_ca()
                if cur.not_valid_before_utc < _pki_for_aki.AKI_FIX_TS:
                    log.info("  Manager TLS cert: issued before PKI fix ts — reissuing")
                    need_new = True
            if not need_new:
                log.info("  Manager TLS cert: valid for %d more days", remaining)
        except Exception as e:
            log.warning("manager cert parse failed; reissuing: %s", e)
            need_new = True

    if not need_new:
        return

    ca_cert, ca_key, _pki = _pki_ensure_ca()
    import socket
    import ipaddress
    host = socket.gethostname()
    # gethostbyname often returns 127.0.1.1 on Debian/Ubuntu, which
    # doesn't help agents dialing from elsewhere on the LAN. Detect
    # the routable LAN IP by opening a UDP socket — connect() doesn't
    # send anything, just resolves the OS's routing decision so
    # getsockname() returns the source address the kernel would use.
    routable_ip = "127.0.0.1"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(2)
            # Any address outside the loopback works as a probe; the
            # kernel picks the interface based on its routing table.
            s.connect(("1.1.1.1", 80))
            routable_ip = s.getsockname()[0]
    except OSError:
        pass
    # Collect every IP we know — loopback + routable + hostname-resolved
    # — into the SAN so curl from localhost, agents from the LAN, and
    # any operator-typed URL all validate.
    extra_ips = ["127.0.0.1"]
    if routable_ip and routable_ip not in extra_ips:
        extra_ips.append(routable_ip)
    try:
        h_ip = socket.gethostbyname(host)
        if h_ip and h_ip not in extra_ips:
            extra_ips.append(h_ip)
    except OSError:
        pass
    # Operator-supplied external hosts (NAT/container reachable address), split
    # into IP vs DNS SANs so agents dialing that address validate the cert.
    extra_dns = ["localhost"]
    for h in _manager_public_hosts():
        try:
            canon = str(ipaddress.ip_address(h))  # canonical (matches cert SAN form)
            if canon not in extra_ips:
                extra_ips.append(canon)
        except ValueError:
            if h not in extra_dns:
                extra_dns.append(h)
    cert_pem, key_pem = _pki.sign_agent_cert(
        ca_cert, ca_key,
        agent_id="llm-systems-manager",
        hostname=host,
        ip_san=routable_ip,
        extra_dns_sans=extra_dns,
        extra_ip_sans=extra_ips,
        role="manager",
    )
    log.info("  Manager TLS cert: SAN IPs = %s DNS = %s",
             ", ".join(extra_ips), ", ".join(extra_dns))
    # Atomic-rename so a partial write doesn't leave us serving a
    # half-baked PEM.
    for path, content, mode in (
        (key_path, key_pem, 0o600),
        (crt_path, cert_pem, 0o644),
    ):
        write_durable(path, content, mode)
    log.info("  Manager TLS cert: issued (%s/%s)", crt_path.name, key_path.name)


def _ensure_ae_server_cert() -> None:
    """When [alarm_engine].tls_enabled, issue data/ae-tls.{crt,key} signed by
    the internal CA so the alarm engine can serve HTTPS. SAN covers localhost,
    127.0.0.1, the manager's routable IP, and the host parsed from
    alarm_engine_url — so it validates whether the AE is co-located or remote.
    On a split install the operator copies these two files to the AE host's
    data/ dir. No-op when TLS is disabled; re-issues within 30 days of expiry."""
    if not bool(settings.alarm_engine.tls_enabled):
        return
    # The AE reads its cert from its OWN data dir (llm-systems-alarm-engine/data).
    # Co-located: write straight there. Split (that dir doesn't exist on this
    # host): write to the manager's DATA_DIR as the copy-source for the admin.
    _ae_data = Path(__file__).resolve().parents[2] / "llm-systems-alarm-engine" / "data"
    target_dir = _ae_data if _ae_data.is_dir() else DATA_DIR
    crt_path = target_dir / "ae-tls.crt"
    key_path = target_dir / "ae-tls.key"
    # Parse alarm_engine_url early so the SAN audit below can confirm the
    # existing cert covers whatever host the manager (and the agents) will
    # dial. Without this, an operator who changes alarm_engine_url to a new
    # hostname keeps using the old cert (still > 30 days valid), the
    # manager's wss probe fails with "Hostname mismatch", and the WS proxy /
    # AE→manager outbound silently 502s. Mirrors the SAN audit in
    # _ensure_manager_server_cert.
    import socket
    from urllib.parse import urlparse
    ae_host = urlparse(_alarm_engine_url or "").hostname or ""

    need_new = True
    if crt_path.is_file() and key_path.is_file():
        try:
            from cryptography import x509 as _x509
            cur = _x509.load_pem_x509_certificate(crt_path.read_bytes())
            remaining = (cur.not_valid_after_utc - datetime.now(timezone.utc)).days
            need_new = remaining < 30
            if not need_new:
                # Audit the SAN against today's alarm_engine_url + the
                # baseline localhost/127.0.0.1 entries. Missing any of them
                # means the cert was issued before the current URL was wired
                # up; reissue rather than wait for natural expiry.
                try:
                    ext = cur.extensions.get_extension_for_oid(
                        _x509.ObjectIdentifier("2.5.29.17")  # SAN
                    )
                    san = ext.value
                    dns_names = {getattr(n, "value", None) for n in san
                                 if isinstance(n, _x509.DNSName)}
                    ip_names  = {str(getattr(n, "value", "")) for n in san
                                 if isinstance(n, _x509.IPAddress)}
                    missing: list[str] = []
                    if "localhost"   not in dns_names: missing.append("DNS:localhost")
                    if "127.0.0.1"   not in ip_names:  missing.append("IP:127.0.0.1")
                    if ae_host:
                        # ae_host could be either a DNS name or an IP literal.
                        # Classify by ipaddress.ip_address() — same logic the
                        # signer below uses to bucket it.
                        is_ip = False
                        try:
                            import ipaddress as _ip
                            _ip.ip_address(ae_host)
                            is_ip = True
                        except ValueError:
                            pass
                        if is_ip and ae_host not in ip_names:
                            missing.append(f"IP:{ae_host}")
                        elif not is_ip and ae_host not in dns_names:
                            missing.append(f"DNS:{ae_host}")
                    # Operator public hosts (agents dial the AE here in Docker/NAT).
                    for ph in _manager_public_hosts():
                        try:
                            import ipaddress as _ip
                            _ip.ip_address(ph)
                            if _canon_host(ph) not in ip_names:
                                missing.append(f"IP:{ph}")
                        except ValueError:
                            if ph not in dns_names:
                                missing.append(f"DNS:{ph}")
                    if not _cert_has_role(crt_path, "alarm_engine"):
                        missing.append("role name")
                    if missing:
                        log.info(
                            "  Alarm-engine TLS cert: SAN missing %s — reissuing "
                            "(operator must re-copy to AE host on split install)",
                            ", ".join(missing),
                        )
                        need_new = True
                    else:
                        log.info("  Alarm-engine TLS cert: valid for %d more days", remaining)
                except Exception:
                    log.info("  Alarm-engine TLS cert: SAN parse failed — reissuing")
                    need_new = True
        except Exception as e:
            log.warning("alarm-engine cert parse failed; reissuing: %s", e)
            need_new = True
    if not need_new:
        return
    routable_ip = "127.0.0.1"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(2)
            s.connect(("1.1.1.1", 80))
            routable_ip = s.getsockname()[0]
    except OSError:
        pass
    dns_sans = ["localhost"]
    ip_sans = ["127.0.0.1"]
    if routable_ip and routable_ip not in ip_sans:
        ip_sans.append(routable_ip)
    # ae_host is whatever agents will dial for the AE (co-located = manager
    # IP, split = the remote AE host) — already parsed at the top of the
    # function for the SAN audit.
    if ae_host:
        try:
            import ipaddress as _ip
            _ip.ip_address(ae_host)
            if ae_host not in ip_sans:
                ip_sans.append(ae_host)
        except ValueError:
            if ae_host not in dns_sans:
                dns_sans.append(ae_host)
    # Operator public hosts (agents dial the AE here in Docker/NAT); IPs
    # canonicalized so the reissue audit's set membership matches.
    for ph in _manager_public_hosts():
        try:
            import ipaddress as _ip
            c = str(_ip.ip_address(ph))
            if c not in ip_sans:
                ip_sans.append(c)
        except ValueError:
            if ph not in dns_sans:
                dns_sans.append(ph)

    ca_cert, ca_key, _pki = _pki_ensure_ca()
    cert_pem, key_pem = _pki.sign_agent_cert(
        ca_cert, ca_key,
        agent_id="llm-systems-alarm-engine",
        hostname=ae_host or socket.gethostname(),
        ip_san=routable_ip,
        extra_dns_sans=dns_sans,
        extra_ip_sans=ip_sans,
        role="alarm_engine",
    )
    for path, content, mode in (
        (key_path, key_pem, 0o600),
        (crt_path, cert_pem, 0o644),
    ):
        write_durable(path, content, mode)
    # Log the full write path so the operator can find the files (and so the
    # "co-located vs split" branch is self-evident). The split-install warning
    # uses the actual write target — wrote-to-AE-dir = co-located, wrote-to-
    # manager-dir = the AE host doesn't share this filesystem (the prior URL-
    # hostname-string check was wrong: a hostname like "myhost" doesn't match
    # "localhost"/IP even when the AE is right here).
    log.info("  Alarm-engine TLS cert: issued %s (SAN dns=%s ip=%s)",
             crt_path, dns_sans, ip_sans)
    if target_dir == DATA_DIR:
        log.warning("  Alarm engine appears remote (%s data/ dir missing on this host) — "
                    "copy %s and %s to that host's llm-systems-alarm-engine/data/ dir "
                    "for it to serve TLS", ae_host or "alarm engine", crt_path.name, key_path.name)


def _set_listen_keepalive(sock) -> None:
    """TCP keepalive + user-timeout on the listening socket; accepted client
    sockets inherit these on Linux. A vanished SSE client (laptop sleep, Wi-Fi
    drop — no clean FIN) is then dropped in ~60s instead of hours, so the held
    stream slot + upstream agent connection free instead of leaking to the cap."""
    import socket as _sock
    try:
        sock.setsockopt(_sock.SOL_SOCKET, _sock.SO_KEEPALIVE, 1)
        for _name, _val in (("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3)):
            _opt = getattr(_sock, _name, None)
            if _opt is not None:
                sock.setsockopt(_sock.IPPROTO_TCP, _opt, _val)
        _uto = getattr(_sock, "TCP_USER_TIMEOUT", 18)  # Linux opt 18
        sock.setsockopt(_sock.IPPROTO_TCP, _uto, 60000)
        log.info("  TCP keepalive enabled on listener (idle 30s, user-timeout 60s)")
    except (OSError, AttributeError) as e:
        log.warning("TCP keepalive setup skipped: %s", e)


def _listen_backlog() -> int:
    """Listen-queue depth for both Cheroot servers ([manager].listen_backlog)."""
    return int(getattr(settings.manager, "listen_backlog", 1024) or 1024)


def _new_cheroot_server(bind_addr, numthreads: "int | None" = None):
    """Cheroot WSGI server for `app` with the given (default: configured) worker count and
    listen backlog; the kernel caps the backlog at net.core.somaxconn."""
    from cheroot.wsgi import Server as _CherootServer
    if numthreads is None:
        numthreads = int(getattr(settings.manager, "http_threads", 64) or 64)
    srv = _CherootServer(
        bind_addr, app,
        numthreads=numthreads,
        request_queue_size=_listen_backlog(),
    )
    # Cheroot keeps only 10 idle keep-alive connections by default and answers
    # the rest with Connection: close; idle ones are still reaped after `timeout`.
    srv.keep_alive_conn_limit = None
    return srv


def _cheroot_serve_with_keepalive(srv) -> None:
    """Cheroot start() = prepare()+serve(); split it so keepalive sockopts land
    on the bound listener before the accept loop runs."""
    srv.prepare()
    try:
        _set_listen_keepalive(srv.socket)
    except Exception as e:
        log.warning("listener keepalive skipped: %s", e)
    _cheroot_servers.append(srv)
    srv.serve()


def _push_stream_metrics(points: "list[dict]") -> None:
    """POST manager_streams/agent_streams MetricPoints to the AE ingest so the
    numbers are alertable via the rule UI. Best-effort; never raises."""
    if not _alarm_engine_url or not points:
        return
    headers = {}
    tok = (getattr(settings.alarm_engine, "ingest_token", "") or "").strip()
    if tok and tok != "REPLACE_ME":
        headers["Authorization"] = f"Bearer {tok}"
    try:
        _ae_session.post(_alarm_engine_url.rstrip("/") + "/api/alarm/metrics/batch",
                         json={"metrics": points}, headers=headers, timeout=5)
    except Exception as e:
        log.debug("stream metric push failed: %s", e)


def _manager_ssl_adapter(custom: "tuple[Path, Path] | None"):
    """Cheroot SSL adapter for the manager cert, serving the operator cert to the SNI names it covers."""
    from cheroot.ssl.builtin import BuiltinSSLAdapter
    adapter = BuiltinSSLAdapter(str(DATA_DIR / "manager-tls.crt"), str(DATA_DIR / "manager-tls.key"))
    if custom is not None:
        import ssl as _ssl
        c_crt, c_key = custom
        sans = _cert_san_hostnames(c_crt)
        cctx = _ssl.SSLContext(_ssl.PROTOCOL_TLS_SERVER)
        cctx.load_cert_chain(str(c_crt), str(c_key))

        def _pick_cert(sslobj, servername, _ctx, _cctx=cctx, _sans=sans):
            if _sni_matches(servername, _sans):
                sslobj.context = _cctx
            return None

        adapter.context.sni_callback = _pick_cert
        log.info("  Manager TLS: operator cert active for %s (internal-CA cert for other names/IPs)",
                 ", ".join(sans) or "(no DNS SANs)")
    return adapter


def _maybe_start_manager_tls_server() -> None:
    """When MANAGER_TLS_PORT is set, start a second werkzeug server on
    that port serving the same Flask app over HTTPS. The cert is
    auto-issued from the internal CA, persisted to
    data/manager-tls.{crt,key}, and rotated whenever it's within 30
    days of expiry."""
    # Source: env override (MANAGER_TLS_PORT) → [manager].tls_port in TOML.
    # tls_port=0 disables HTTPS.
    tls_port_env = os.environ.get("MANAGER_TLS_PORT", "").strip()
    if tls_port_env:
        try:
            tls_port = int(tls_port_env)
        except ValueError:
            log.warning("MANAGER_TLS_PORT=%r is not a valid port; skipping TLS", tls_port_env)
            return
    else:
        tls_port = int(settings.manager.tls_port or 0)
    if tls_port <= 0:
        log.info("  Manager TLS: disabled (set [manager].tls_port or MANAGER_TLS_PORT to enable)")
        return

    try:
        _ensure_manager_server_cert()
    except Exception as e:
        log.exception("manager server cert generation failed; skipping HTTPS: %s", e)
        return

    custom = _custom_manager_tls_files()

    def _serve_tls() -> None:
        try:
            srv = _new_cheroot_server(("0.0.0.0", tls_port))
            srv.ssl_adapter = _manager_ssl_adapter(custom)
            log.info("  Manager TLS: listening on https://0.0.0.0:%d", tls_port)
            _cheroot_serve_with_keepalive(srv)
        except Exception as e:
            log.exception("manager TLS server crashed: %s", e)

    import threading as _threading
    t = _threading.Thread(target=_serve_tls, name="manager-tls-server", daemon=True)
    t.start()


def _manager_tls_port() -> int:
    """Dashboard TLS port: MANAGER_TLS_PORT when set and numeric, else [manager].tls_port; 0 = off."""
    env = os.environ.get("MANAGER_TLS_PORT", "").strip()
    if env:
        return int(env) if env.isdigit() else 0
    return int(getattr(settings.manager, "tls_port", 0) or 0)


# Worker count for each tool listener: a quarter of http_threads, at least 8.
def _tool_listener_threads() -> int:
    return max(8, int(getattr(settings.manager, "http_threads", 64) or 64) // 4)


def _maybe_start_tool_origin_servers(threaded: bool = True) -> None:
    """Start the tool-origin listeners ([manager].tools_port / tools_tls_port)
    serving the same app; a port that collides with the dashboard ports is refused."""
    plain, tls = _tools_ports()
    taken = {int(settings.manager.port or 0), _manager_tls_port()}
    taken |= {int(getattr(settings.manager, k, 0) or 0)
              for k in ("ws_proxy_port", "ws_proxy_tls_port", "stream_proxy_port")}
    taken.discard(0)
    if plain in taken or tls in taken or (plain and plain == tls):
        log.error("  Tools:       tools_port/tools_tls_port must differ from port/tls_port "
                  "and the ws/stream proxy ports — not started")
        return
    if plain <= 0 and tls <= 0:
        log.info("  Tools:       disabled (set [manager].tools_port to serve the tool pages on their own port)")
        return

    def _serve(port: int, use_tls: bool) -> None:
        try:
            srv = _new_cheroot_server(("0.0.0.0", port), numthreads=_tool_listener_threads())
            if use_tls:
                _ensure_manager_server_cert()
                srv.ssl_adapter = _manager_ssl_adapter(_custom_manager_tls_files(quiet=True))
            _TOOL_LISTENER_PORTS.add(port)
            log.info("  Tools:       serving %s://0.0.0.0:%d", "https" if use_tls else "http", port)
            _cheroot_serve_with_keepalive(srv)
        except Exception as e:
            _TOOL_LISTENER_PORTS.discard(port)
            log.exception("tool-origin %s listener on :%d crashed: %s", "https" if use_tls else "http", port, e)

    import threading as _threading
    for port, use_tls in ((plain, False), (tls, True)):
        if port <= 0:
            continue
        if threaded:
            _threading.Thread(target=_serve, args=(port, use_tls), name=f"tools-{'tls' if use_tls else 'http'}-server", daemon=True).start()
        else:
            _serve(port, use_tls)


# ── WS bridge tickets ─────────────────────────────────────────────────
# Bridge paths a ticket can be signed for; the subject binds a ticket to one path.
_WS_BRIDGE_PATHS = ("/ws/alarm", "/ws/openclaw")


def _ws_ticket_subject(path: str) -> str:
    return f"ws|{path}"


def _ws_ticket_key() -> bytes:
    """Connection-ticket key: HMAC(manager_secret, "ws-ticket-key"), separate from every other token kind."""
    return hmac.new(_manager_secret(), b"ws-ticket-key", hashlib.sha256).digest()


def _ws_bridge_path(req_target: str) -> str:
    """The bridge path a request target addresses ("" when it is not one)."""
    from urllib.parse import urlsplit
    p = urlsplit(req_target or "/").path
    return next((b for b in _WS_BRIDGE_PATHS if p.startswith(b)), "")


def _ws_ticket_ttl() -> int:
    return int(getattr(settings.manager.security, "stream_token_ttl_s", 300) or 300)


# Nonces of tickets already spent on a handshake, nonce -> expiry.
_ws_tickets_spent: dict[str, int] = {}
_ws_tickets_lock = _threading.Lock()


def _issue_ws_ticket(ttl: "int | None" = None, path: str = "/ws/alarm") -> str:
    """Short-lived "<expiry>.<nonce>.<sig>" ticket authorizing one bridge handshake on `path`."""
    expiry = int(time.time()) + (ttl if ttl is not None else _ws_ticket_ttl())
    nonce = secrets.token_hex(8)
    msg = f"{_ws_ticket_subject(path)}|{expiry}|{nonce}".encode()
    sig = hmac.new(_ws_ticket_key(), msg, hashlib.sha256).hexdigest()
    ticket = f"{expiry}.{nonce}.{sig}"
    open_connections.note_owner(ticket, auth.sign_in() if has_request_context() else None, expiry - time.time())
    return ticket


def _parse_ws_ticket(ticket: str, path: str = "/ws/alarm") -> "tuple[int, str] | None":
    """(expiry, nonce) for a well-formed ticket signed for `path` whose expiry lies within the configured lifetime; else None."""
    if not ticket or ticket.count(".") != 2:
        return None
    try:
        expiry_str, nonce, sig = ticket.split(".")
        expiry = int(expiry_str)
    except (ValueError, TypeError):
        return None
    now = time.time()
    if expiry < now or expiry > now + _ws_ticket_ttl() + 5:
        return None
    msg = f"{_ws_ticket_subject(path)}|{expiry}|{nonce}".encode()
    expected = hmac.new(_ws_ticket_key(), msg, hashlib.sha256).hexdigest()
    return (expiry, nonce) if hmac.compare_digest(expected.encode(), sig.encode()) else None


def _verify_ws_ticket(ticket: str, path: str = "/ws/alarm") -> bool:
    """Constant-time verify of a ticket from _issue_ws_ticket; False if
    malformed, expired, or signed with a different secret or path. Does not spend it."""
    return _parse_ws_ticket(ticket, path) is not None


def _consume_ws_ticket(ticket: str, path: str = "/ws/alarm") -> bool:
    """Verify AND spend a ticket: a nonce seen before within its TTL is refused."""
    parsed = _parse_ws_ticket(ticket, path)
    if parsed is None:
        return False
    expiry, nonce = parsed
    now = int(time.time())
    with _ws_tickets_lock:
        for n, exp in list(_ws_tickets_spent.items()):
            if exp < now:
                _ws_tickets_spent.pop(n, None)
        if nonce in _ws_tickets_spent:
            return False
        _ws_tickets_spent[nonce] = expiry
    return True


def _ws_ticket_in(req_target: str) -> str:
    from urllib.parse import parse_qs, urlsplit
    return (parse_qs(urlsplit(req_target or "/").query).get("ticket") or [""])[0]


def ws_handshake_denial(req_target: str) -> "tuple[int, str] | None":
    """Pre-bridge gate for the WS proxy: (close_code, reason) to refuse the
    handshake, or None to bridge it."""
    path = _ws_bridge_path(req_target)
    if not path:
        return (1008, "unknown path")
    ticket = _ws_ticket_in(req_target)
    if not _consume_ws_ticket(ticket, path) or not open_connections.admit(ticket)[0]:
        return (1008, "unauthorized")
    return None


# Issue the tickets the WS bridge requires; gated by the before_request hook.
@app.route("/api/alarm-ws-ticket", methods=["GET"])
def alarm_ws_ticket():
    return jsonify({"ticket": _issue_ws_ticket(), "ttl_s": _ws_ticket_ttl()})


@app.route("/api/openclaw-ws-ticket", methods=["GET"])
def openclaw_ws_ticket():
    return jsonify({"ticket": _issue_ws_ticket(path="/ws/openclaw"), "ttl_s": _ws_ticket_ttl()})


# ── Tool origin (#1213): one-shot tickets and the tool cookie ──────────
_TOOL_NAMES = ("openclaw", "llmchat", "imggen")
_TOOL_COOKIE = "llmsys_tools"
_TOOL_TICKET_TTL_S = 60
_TOOL_COOKIE_TTL_S = 8 * 3600


def _tool_key(label: bytes) -> bytes:
    return hmac.new(_manager_secret(), label, hashlib.sha256).digest()


def _sign_tool_claims(claims: dict, label: bytes) -> str:
    """'<urlsafe-b64 json>.<hmac hex>' over the claims, keyed per label."""
    payload = base64.urlsafe_b64encode(
        json.dumps(claims, separators=(",", ":"), sort_keys=True).encode()).decode().rstrip("=")
    sig = hmac.new(_tool_key(label), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_tool_claims(token, label: bytes) -> "dict | None":
    """Claims dict for a well-signed, unexpired token; else None."""
    if not isinstance(token, str) or token.count(".") != 1:
        return None
    payload, sig = token.split(".")
    if not (payload.isascii() and sig.isascii()):
        return None
    expected = hmac.new(_tool_key(label), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return None
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        expiry = int(claims.get("e", 0))
    except (ValueError, TypeError, AttributeError, OverflowError):
        return None
    if not isinstance(claims, dict) or expiry < time.time():
        return None
    return claims


def _issue_tool_ticket(tool: str, user: str, role: str, pw_at: "str | None" = None) -> str:
    """pw_at is the issuing session's password stamp; None when no sign-in admitted the request."""
    claims = {"t": tool, "u": user or "", "r": role or "admin", "p": pw_at,
              "e": int(time.time()) + _TOOL_TICKET_TTL_S, "n": secrets.token_hex(8)}
    return _sign_tool_claims(claims, b"tool-ticket-key")


def _consume_tool_ticket(ticket) -> "dict | None":
    """Verify and spend a tool ticket; a nonce seen before within its TTL is refused."""
    claims = _verify_tool_claims(ticket, b"tool-ticket-key")
    if claims is None or claims.get("t") not in _TOOL_NAMES or "p" not in claims:
        return None
    nonce, expiry, now = str(claims.get("n", "")), int(claims["e"]), int(time.time())
    with _ws_tickets_lock:
        for n, exp in list(_ws_tickets_spent.items()):
            if exp < now:
                _ws_tickets_spent.pop(n, None)
        if not nonce or nonce in _ws_tickets_spent:
            return None
        _ws_tickets_spent[nonce] = expiry
    return claims


def _tool_cookie_name() -> str:
    """`__Secure-`-prefixed tool cookie name on TLS requests, the plain name otherwise."""
    return f"__Secure-{_TOOL_COOKIE}" if flask_request.is_secure else _TOOL_COOKIE


def _tool_cookie_claims() -> "tuple[str, str] | None":
    """(user, role) from a valid tool cookie on the request, else None. A signed-in user's
    cookie ends with their sessions and carries their current role; one issued without a
    sign-in works only while the sign-in mode still admits the request."""
    claims = _verify_tool_claims(flask_request.cookies.get(_tool_cookie_name(), ""), b"tool-cookie-key")
    if claims is None or "p" not in claims:
        return None
    user, role = str(claims.get("u", "")), str(claims.get("r") or "admin")
    if claims["p"] is None:
        role = auth.bypass_admitted_role()
        return (user, role) if role is not None else None
    role, valid = auth.live_role(user, claims["p"], role)
    if valid:
        g.auth_pw_at = claims["p"]
    return (user, role) if valid else None


def _exchange_tool_ticket(ticket):
    """302 to the ticket's tool page root, setting the tool cookie; None when the ticket
    is bad or was presented on another tool's page."""
    claims = _consume_tool_ticket(ticket)
    if claims is None or not (flask_request.path or "/").startswith(f"/proxy/{claims['t']}/"):
        return None
    cookie = _sign_tool_claims({"u": claims["u"], "r": claims["r"], "p": claims["p"],
                                "e": int(time.time()) + _TOOL_COOKIE_TTL_S}, b"tool-cookie-key")
    resp = redirect(f"/proxy/{claims['t']}/", code=302)
    resp.set_cookie(_tool_cookie_name(), cookie, max_age=_TOOL_COOKIE_TTL_S, httponly=True,
                    samesite="Lax", secure=bool(flask_request.is_secure), path="/")
    return resp


@app.route("/api/tool-ticket", methods=["GET"])
def tool_ticket():
    tool = (flask_request.args.get("tool") or "").strip()
    if tool not in _TOOL_NAMES:
        return jsonify({"ok": False, "error": "unknown tool"}), 404
    role = getattr(g, "auth_role", None)
    if role is None:
        return jsonify({"ok": False, "error": "authentication required"}), 401
    plain, tls = _tools_ports()
    https = _request_is_https() or flask_request.args.get("https") == "1"
    port = tls if https else plain
    if port <= 0:
        return jsonify({"ok": False, "error": "tool origin disabled"}), 409
    if role != "admin" and auth._operator_denied(f"/proxy/{tool}/"):
        return jsonify({"ok": False, "error": "operator role: forbidden", "role_denied": True}), 403
    ticket = _issue_tool_ticket(tool, getattr(g, "auth_user", None) or "", role,
                                getattr(g, "auth_pw_at", None))
    url = (f"{'https' if https else 'http'}://{_host_for_url(_request_host_no_port())}:{port}"
           f"/proxy/{tool}/?tool_ticket={ticket}")
    return jsonify({"url": url, "ttl_s": _TOOL_TICKET_TTL_S, "port": port})


_TOOL_PROXY_KEYS = {"openclaw": "openclaw", "llmchat": "llm_chat", "imggen": "image_gen"}


@app.route("/api/tool-health", methods=["GET"])
def tool_health():
    """Whether a tool's server answers; `up` is false with no answer or a 502/503/504."""
    tool = (flask_request.args.get("tool") or "").strip()
    if tool not in _TOOL_NAMES:
        return jsonify({"ok": False, "error": "unknown tool"}), 404
    role = getattr(g, "auth_role", None)
    if role is None:
        return jsonify({"ok": False, "error": "authentication required"}), 401
    if role != "admin" and auth._operator_denied(f"/proxy/{tool}/"):
        return jsonify({"ok": False, "error": "operator role: forbidden", "role_denied": True}), 403
    target = proxies.resolve_proxy_target(_TOOL_PROXY_KEYS[tool])
    status = None
    if target:
        try:
            with requests.get(target.rstrip("/") + "/", timeout=(2, 3), stream=True,
                              allow_redirects=False) as r:
                status = r.status_code
        except requests.exceptions.RequestException:
            status = None
    up = status is not None and status not in (502, 503, 504)
    return jsonify({"ok": True, "up": up, "status": status})


auth.tool_origin.listener_kind = _listener_kind
auth.tool_origin.enabled = _tools_origin_enabled
auth.tool_origin.tools_port = _tools_port_for_request
auth.tool_origin.exchange_ticket = _exchange_tool_ticket
auth.tool_origin.cookie_claims = _tool_cookie_claims


@app.route("/tools-ping", methods=["GET"])
def tools_ping():
    """Reachability probe for the Tools tab; CORS only for origins on this request's host."""
    from urllib.parse import urlsplit
    resp = jsonify({"ok": True})
    resp.headers["Vary"] = "Origin"
    resp.headers["Cache-Control"] = "no-store"
    origin = (flask_request.headers.get("Origin") or "").strip()
    try:
        origin_host = (urlsplit(origin).hostname or "").lower() if origin else ""
    except ValueError:
        origin_host = ""
    if origin_host and origin_host == _request_host_no_port().lower():
        resp.headers["Access-Control-Allow-Origin"] = origin
    return resp


# Largest WebSocket message the bridge relays in either direction.
_WS_BRIDGE_MAX_SIZE = 64 * 1024 * 1024
_WS_CLOSE_EXPECTED = frozenset({1000, 1001, 1005, 1006})


def _log_ws_relay_close(side: str, exc) -> None:
    """One line per relayed close: DEBUG for an expected code, WARNING otherwise."""
    frame = getattr(exc, "rcvd", None)
    code = frame.code if frame is not None else 1006
    reason = (frame.reason if frame is not None else "") or ""
    level = logging.DEBUG if code in _WS_CLOSE_EXPECTED else logging.WARNING
    log.log(level, "WS proxy: %s side closed the relay (code %d%s)",
            side, code, f" {reason}" if reason else "")


async def _run_until_ended(ended, *pipes) -> None:
    """Runs the pipes until all of them finish or `ended` is set, then stops them."""
    import asyncio
    stop = asyncio.create_task(ended.wait())
    relay = asyncio.gather(*pipes, return_exceptions=True)
    try:
        await asyncio.wait({stop, relay}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop.cancel()
        relay.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await relay


def _maybe_start_alarm_ws_proxy() -> None:
    """Standalone websockets server (separate daemon thread, own asyncio loop)
    that bridges browser → alarm-engine WS (/ws/alarm) and browser → OpenClaw
    gateway WS (/ws/openclaw). Needed because Cheroot WSGI can't speak WS, so
    we can't proxy on the main port. Browsers hit a bridge path on this port
    with a ?ticket= from the matching /api/*-ws-ticket route; the proxy
    verifies it, opens the upstream ws/wss (verifying the AE's internal-CA
    cert when AE TLS is on) and pipes frames bidirectionally.

    Enabled in the shipped config ([manager].ws_proxy_port = 5444); set 0 to
    disable, which costs live toasts but leaves the 30 s tab-dot poll intact.
    Serves plain ws; with an operator cert (#523) a second wss listener
    runs on [manager].ws_proxy_tls_port for https dashboards."""
    # getattr() guards upgraded deploys whose local config/unified_config.py
    # predates these fields (file is gitignored; update.sh doesn't re-render).
    ws_port = int(getattr(settings.manager, "ws_proxy_port", 0) or 0)
    if ws_port <= 0:
        log.info("  WS proxy:    disabled (set [manager].ws_proxy_port to enable)")
        _ws_relay_state["status"] = "off"
        return
    if not _alarm_engine_url:
        log.warning("  WS proxy:    no alarm engine URL configured; serving the OpenClaw bridge only")
    _ws_relay_state["status"] = "unknown"  # configured; flips to "connected" once serving
    import threading as _threading

    def _run() -> None:
        import asyncio
        import ssl
        import websockets
        from urllib.parse import urlsplit

        # Upstream AE URL → ws/wss
        ae_ws_url = ""
        ae_ssl: "ssl.SSLContext | None" = None
        if _alarm_engine_url:
            ae_parts = urlsplit(_alarm_engine_url)
            ae_scheme = "wss" if ae_parts.scheme == "https" else "ws"
            ae_port = ae_parts.port or (443 if ae_scheme == "wss" else 80)
            ae_ws_url = f"{ae_scheme}://{ae_parts.hostname}:{ae_port}/ws"
            if ae_scheme == "wss":
                ae_ssl = ssl.create_default_context(cafile=_AE_CA_PATH)

        # Resolved per handshake: an "auto" target follows agent approvals.
        def _openclaw_ws_url() -> str:
            base = proxies.resolve_proxy_target("openclaw") or ""
            if not base:
                return ""
            p = urlsplit(base)
            scheme = "wss" if p.scheme == "https" else "ws"
            return f"{scheme}://{p.hostname}:{p.port or (443 if scheme == 'wss' else 80)}/"

        # Plain ws stays on ws_proxy_port for http-origin dashboards; when the
        # operator cert (#523) exists, a second wss listener serves https pages.
        wss_port = 0
        wss_ssl: "ssl.SSLContext | None" = None
        custom = _custom_manager_tls_files(quiet=True)
        if custom is not None:
            wss_port = int(getattr(settings.manager, "ws_proxy_tls_port", 0) or 0)
            if wss_port > 0:
                wss_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                wss_ssl.load_cert_chain(str(custom[0]), str(custom[1]))
        if wss_port > 0:
            log.info("  WS proxy:    serving ws://0.0.0.0:%d + wss://0.0.0.0:%d (operator cert) → %s",
                     ws_port, wss_port, ae_ws_url or "(no AE)")
        else:
            log.info("  WS proxy:    serving ws://0.0.0.0:%d → %s", ws_port, ae_ws_url or "(no AE)")

        async def _pipe(src, dst, src_side: str, dst_side: str) -> None:
            with best_effort("ws proxy: pipe frames", log=log):
                try:
                    async for msg in src:
                        try:
                            await dst.send(msg)
                        except websockets.ConnectionClosed as e:
                            _log_ws_relay_close(dst_side, e)
                            return
                    log.debug("WS proxy: %s side closed the relay (code %s)", src_side, src.close_code)
                except websockets.ConnectionClosed as e:
                    _log_ws_relay_close(src_side, e)

        async def _handler(client_ws) -> None:
            # websockets v13+ passes the request target (path + query) on
            # client_ws.request.path.
            req = getattr(client_ws, "request", None)
            req_target = getattr(req, "path", "/")
            who = open_connections.owner_of(_ws_ticket_in(req_target))
            denial = await asyncio.to_thread(lambda: ws_handshake_denial(req_target))
            if denial is not None:
                code, reason = denial
                if reason == "unauthorized":
                    peer = (getattr(client_ws, "remote_address", None) or ("?",))[0]
                    log.warning("WS proxy: rejected handshake from %s (bad or missing ticket)", peer)
                await client_ws.close(code=code, reason=reason)
                return
            # /ws/openclaw → the OpenClaw gateway with the browser's Origin;
            # /ws/alarm → the AE with the manager's bearer.
            if _ws_bridge_path(req_target) == "/ws/openclaw":
                up_side = "openclaw"
                up_url, up_ssl, up_headers = _openclaw_ws_url(), None, None
                origin = getattr(req, "headers", {}).get("Origin") or None
                ws_extra = {}
            else:
                up_side = "engine"
                up_url, up_ssl, origin = ae_ws_url, ae_ssl, None
                ws_extra = _ae_ws_tls_extra(up_ssl)
                up_headers = {"Authorization": f"Bearer {_AE_BEARER}"} if _AE_BEARER else None
            if not up_url:
                await client_ws.close(code=1011, reason="upstream unavailable")
                return
            ended = asyncio.Event()
            loop = asyncio.get_running_loop()
            entry = open_connections.add(who, _ws_bridge_path(req_target),
                                         close=lambda: loop.call_soon_threadsafe(ended.set))
            open_connections.opened()
            try:
                async with websockets.connect(up_url, ssl=up_ssl, open_timeout=4, origin=origin,
                                              additional_headers=up_headers,
                                              max_size=_WS_BRIDGE_MAX_SIZE, **ws_extra) as up:
                    await _run_until_ended(ended, _pipe(client_ws, up, "dashboard", up_side),
                                           _pipe(up, client_ws, up_side, "dashboard"))
                    if ended.is_set():
                        with best_effort("ws proxy: close a signed-out client", log=log):
                            await client_ws.close(code=1008, reason="signed out")
            except Exception as e:
                if ws_extra and isinstance(e, ssl.SSLCertVerificationError):
                    log.error("WS proxy: refused the alarm engine — its certificate does not carry the required role %s",
                              _AE_ROLE_NAME)
                log.warning("WS proxy: upstream connect failed: %s", e)
                with best_effort("ws proxy: close client after upstream fail", log=log):
                    await client_ws.close(code=1011, reason="upstream unavailable")
            finally:
                open_connections.remove(entry)

        async def _serve() -> None:
            async with websockets.serve(_handler, "0.0.0.0", ws_port, max_size=_WS_BRIDGE_MAX_SIZE):
                _ws_relay_state["status"] = "connected"
                if wss_port > 0:
                    async with websockets.serve(_handler, "0.0.0.0", wss_port, ssl=wss_ssl,
                                                max_size=_WS_BRIDGE_MAX_SIZE):
                        await asyncio.Future()  # run forever
                await asyncio.Future()  # run forever

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(_serve())
        except Exception:
            _ws_relay_state["status"] = "unknown"
            log.exception("WS proxy: server crashed")

    _threading.Thread(target=_run, name="alarm-ws-proxy", daemon=True).start()


def _fmt_uptime(seconds: float) -> str:
    s = int(max(0, seconds))
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return f"{d}d {h}h {m}m {s}s"
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def _log_shutdown_banner() -> None:
    """Final summary line for the operator — uptime, agent counts, SSE
    subscribers, and any currently-active alerts pulled from the AE.
    Best-effort: each lookup is guarded so a partial-init crash doesn't
    bury the real error under stat-collection tracebacks."""
    uptime = _fmt_uptime(time.time() - _startup_ts)
    agents: list = []
    approved_n = 0
    primary_llama_id = ""
    primary_lms_id = ""
    with best_effort("shutdown banner: agent registry stats"):
        agents = list(((agent_registry.load_agents().get("agents") or {})).values())
        approved_n = sum(1 for a in agents if a.get("status") == "approved")
        pl = agent_registry.primary_agent("llama")
        pm = agent_registry.primary_agent("lms")
        primary_llama_id = (pl or {}).get("agent_id", "")[:8]
        primary_lms_id   = (pm or {}).get("agent_id", "")[:8]

    try:
        sse_n = provider_state.STORE.total_subscriber_count()
    except Exception:
        sse_n = 0

    # Best-effort active-alerts probe. Short timeout — if the AE is
    # shutting down at the same time we don't want to block the manager's
    # own exit waiting on it. Tracks reachability separately so we can
    # distinguish "zero alerts" from "AE didn't answer."
    active_alerts: list = []
    alert_counts: dict = {}
    ae_reachable = False
    if _alarm_engine_url:
        with best_effort("shutdown banner: probe active alerts"):
            base = _alarm_engine_url.rstrip("/")
            r1 = _ae_session.get(
                f"{base}/api/alarm/alerts/?include_closed=false&limit=20",
                timeout=1.5,
            )
            r2 = _ae_session.get(f"{base}/api/alarm/alerts/counters", timeout=1.5)
            if r1.ok and r2.ok:
                ae_reachable = True
                payload = r1.json()
                active_alerts = payload if isinstance(payload, list) else (payload.get("alerts") or [])
                alert_counts = r2.json() or {}

    log.info("=" * 60)
    log.info(f"LLM Systems Manager {__version__} shutting down")
    log.info(f"  Uptime:         {uptime}")
    log.info(f"  Agents:         registered={len(agents)} approved={approved_n}"
             f" primary_llama={primary_llama_id or '—'} primary_lms={primary_lms_id or '—'}")
    log.info(f"  SSE subs:       llama-state={sse_n}")
    if not ae_reachable:
        log.info("  Alerts:         (alarm engine unreachable)")
    else:
        log.info(f"  Alerts:         total={alert_counts.get('total', 0)} "
                 f"by_status={dict(alert_counts.get('by_status', {}))} "
                 f"by_severity={dict(alert_counts.get('by_severity', {}))}")
        if active_alerts:
            log.info(f"  Active alerts ({len(active_alerts)}):")
            for a in active_alerts:
                scope = a.get("source_host") or "—"
                log.info(
                    f"    • [{a.get('severity', '?'):<8}] {a.get('rule_name') or a.get('rule_id') or '?'}"
                    f" — {scope}:{a.get('metric_source')}/{a.get('metric_name')}"
                    f" (value={a.get('current_value')}, threshold={a.get('threshold_value')},"
                    f" status={a.get('status')}, since={a.get('created_at')})"
                )
        else:
            log.info("  Active alerts:  none")
    log.info("=" * 60)


if __name__ == "__main__":
    log.info("=" * 60)
    log.info(f"LLM Systems Manager {__version__} starting")
    log.info(f"  Config:       {CONFIG_PATH or '(none — using built-in defaults)'}")
    log.info(f"  InfluxDB:     http://{settings.influxdb.host}:{settings.influxdb.port} "
             f"(org={settings.influxdb.org})")
    log.info(f"  SQLite:       {DB_PATH} + {AUDIT_DB_PATH.name} + {ENERGY_DB_PATH.name}")
    log.info("  llama.cpp:    via primary llama agent")
    log.info("  LM Studio:    via primary lms agent")
    log.info(f"  Alarm Engine: {_alarm_engine_url}")
    log.info(f"  Poll interval: {settings.manager.fast_poll_interval}s (active) / "
             f"{settings.manager.poll_interval}s (idle)")
    log.info(f"  Listening on: http://{settings.manager.host}:{settings.manager.port}")
    # Heal split installs where the operator approved the only
    # llama/lms-capable agent before the auto-promote-on-approval
    # behaviour existed. If there's exactly one approved capability
    # holder, no primary set, and (pool providers) no pool, promote it.
    # Multi-agent cases are left alone — operator picks via admin tab.
    try:
        with agent_registry.agents_lock:
            _data = agent_registry.load_agents()
            _glob = _data.setdefault("global", {})
            _agents_map = _data.get("agents") or {}
            _dirty = False
            for kind in providers.names():
                if _glob.get(f"default_{kind}_id") or _glob.get(f"primary_{kind}_id"):
                    continue
                _spec = providers.get(kind)
                if _spec and _spec.default_picker == "pool" and _glob.get(f"{kind}_pool"):
                    continue
                _cap = _spec.capability_key if _spec else kind
                _candidates = [a for a in _agents_map.values()
                               if a.get("status") == "approved"
                               and (a.get("capabilities") or {}).get(_cap)]
                if len(_candidates) == 1:
                    # Lockstep default_+primary_ — same as agent_registry's
                    # approve auto-promote, so default_agent_id_for never lags.
                    agent_registry._set_provider_default(
                        _glob, kind, _candidates[0]["agent_id"])
                    _dirty = True
                    log.warning("auto-promoted agent:%s host=%s to primary %s "
                                "(single approved %s-capable agent, no prior primary)",
                                _candidates[0]["agent_id"][:8],
                                _candidates[0].get("hostname"), kind, kind)
            if _dirty:
                agent_registry.save_agents(_data)
    except Exception as _e:
        log.warning("primary backfill failed: %s", _e)

    for kind in providers.names():
        try:
            agent = agent_registry.primary_agent(kind)
        except Exception:
            agent = None
        if agent:
            log.info(f"  Primary {kind}:  agent:{agent['agent_id'][:8]} "
                     f"host={agent.get('hostname')} bind={agent.get('bind_url')}")
        else:
            log.info(f"  Primary {kind}:  (none set — admin tab → Agents → Primary)")
    logging.getLogger("waitress").setLevel(logging.INFO)
    log.info("=" * 60)

    def _wait_for_ae_ready(base: str, deadline_s: float = 120.0) -> tuple[bool, int, float]:
        """Block until the alarm engine reports healthy on /health, or
        until deadline_s elapses. Returns (ready, attempts, elapsed_s)."""
        t_start = time.perf_counter()
        deadline = t_start + deadline_s
        attempt = 0
        while time.perf_counter() < deadline:
            attempt += 1
            with best_effort("wait-for-AE: health probe", log=log):
                r = _ae_session.get(f"{base}/health", timeout=3)
                if r.status_code == 200:
                    d = r.json()
                    comps = d.get("components") or {}
                    if (d.get("status") == "ok"
                            and comps.get("cache") == "active"
                            and "connected" in str(comps.get("influxdb", ""))):
                        return True, attempt, time.perf_counter() - t_start
            time.sleep(2.0)
        return False, attempt, time.perf_counter() - t_start

    def _history_ring_warmup() -> None:
        """Background warm-up of the history ring. Runs off the main
        thread so Flask binds to its port without waiting for this."""
        global _history_rows
        if not _alarm_engine_url:
            log.warning("No alarm-engine URL configured; history ring will not pre-fill")
            return
        _base = _alarm_engine_url.rstrip("/")
        ready, _hp_attempts, _hp_elapsed = _wait_for_ae_ready(_base, deadline_s=120.0)
        if not ready:
            log.critical(
                "History ring warm-up: alarm engine /health never reported "
                "ready after %.1fs (%d probes). The refresher will retry "
                "every %ds; first page load will show no history.",
                _hp_elapsed, _hp_attempts, int(HISTORY_REFRESH_INTERVAL_S),
            )
            return
        log.info(
            "Alarm engine ready in %.1fs (%d probe(s)); starting "
            "history ring fan-out fill",
            _hp_elapsed, _hp_attempts,
        )
        # 10 attempts × rising backoffs ≈ 5 minutes total. Generous
        # because the AE's rollup task or InfluxDB may need extra
        # time after /health flips green.
        _WARM_BACKOFFS = (3.0, 5.0, 7.0, 10.0, 15.0, 20.0, 30.0, 45.0, 60.0, 90.0)
        try:
            _t_fill = time.perf_counter()
            warm_rows: list = []
            final_attempt = 0
            for final_attempt, backoff in enumerate(_WARM_BACKOFFS, start=1):
                warm_rows = _build_history_rows(
                    HISTORY_WINDOW_MINUTES, HISTORY_FETCH_LIMIT,
                )
                if warm_rows:
                    break
                if final_attempt < len(_WARM_BACKOFFS):
                    log.warning(
                        "History ring fill: 0 rows from alarm engine "
                        "(attempt %d/%d, retrying in %.0fs)",
                        final_attempt, len(_WARM_BACKOFFS), backoff,
                    )
                    time.sleep(backoff)
            _fill_elapsed = time.perf_counter() - _t_fill
            if warm_rows:
                with _history_lock:
                    _history_rows = warm_rows
                log.info(
                    "History ring filled: %d rows in %.1fs "
                    "(%d attempt(s); target window=%d min)",
                    len(warm_rows), _fill_elapsed, final_attempt,
                    HISTORY_WINDOW_MINUTES,
                )
            else:
                # Distinguish "AE has zero metrics at all" (expected on a
                # fresh install before any agent has been approved) from
                # "AE has data but our query keys don't match" (a real
                # config drift). One probe of the cache decides.
                ae_has_any_data = False
                with best_effort("history warmup: probe AE metrics", log=log):
                    _probe = _ae_session.get(
                        f"{_base}/api/alarm/metrics", timeout=5,
                    )
                    if _probe.ok:
                        _j = _probe.json() or {}
                        ae_has_any_data = bool(_j.get("metrics") or _j)
                if not ae_has_any_data:
                    log.warning(
                        "History ring empty: alarm engine has no metrics yet "
                        "(no agents have pushed data). The refresher will "
                        "back-fill once the first sample arrives. Approve "
                        "an agent from the Admin tab to start collection."
                    )
                else:
                    log.critical(
                        "History ring CRITICAL: fill failed after %d "
                        "attempts and %.1fs even though alarm engine "
                        "reported ready AND has metric data. Check "
                        "_HISTORY_LEGACY_FIELD_MAP for stale (source, "
                        "metric_name) names (curl %s/api/alarm/metrics).",
                        len(_WARM_BACKOFFS), _fill_elapsed, _base,
                    )
        except Exception as _e:
            log.critical(
                "History ring CRITICAL: warm-up raised %r — "
                "refresher will retry but first paint will be blank",
                _e,
            )

    import threading as _threading_warmup
    _threading_warmup.Thread(
        target=_history_ring_warmup,
        name="history-ring-warmup",
        daemon=True,
    ).start()
    log.info("History ring warm-up dispatched to background thread; Flask binding now")

    # Start the 60-minute history ring-buffer refresher. Daemon thread so it
    # doesn't block shutdown.
    _threading.Thread(
        target=_history_refresher_loop,
        name="history-refresher",
        daemon=True,
    ).start()

    # Model autopilot reconciler (#472): ticks RECONCILER every 30s.
    autopilot.start_thread(ctx)

    # Energy accumulator (#470): 10s STORE snapshots → hourly SQLite rows.
    energy.start_thread(ctx)

    # Gateway token metrics → alarm engine per LMS host (#502): history,
    # thresholds, and alert rules all run against source="gateway".
    gateway_usage.start_pusher(_push_gateway_usage_metrics, _lms_agent_hosts)

    # Pre-warm the gateway model index so the first completion after boot
    # doesn't run the full provider fan-out in its request thread (#627).
    gateway.prewarm_model_index()

    # Discord bot (#471): gateway thread, only when [manager.discord] enables it.
    discord_bot.start_thread(ctx)

    # Per-provider offline-edge sweep — fires the True→False latch transition
    # for any agent whose last_seen exceeds the provider's online_threshold_s.
    # Closes the pre-PR1 gap where LMS offline logs only fired if a browser
    # was polling /api/lmstudio/metrics.
    _threading.Thread(
        target=_offline_sweep_loop,
        name="provider-offline-sweep",
        daemon=True,
    ).start()

    # Settings edits the alarm engine hasn't acked (#667): retry until it does.
    _load_ae_pending()
    _threading.Thread(
        target=_settings_ae_retry_loop,
        name="settings-ae-retry",
        daemon=True,
    ).start()

    # Live SSE-stream + connection health → Manager-tab card + alarm-engine
    # metrics (manager_streams/agent_streams). Reads the live _cheroot_servers
    # list, so worker counts populate as each server binds.
    stream_health.configure(_cheroot_servers, _push_stream_metrics, _HOSTNAME)
    _threading.Thread(
        target=stream_health.loop, name="stream-health", daemon=True,
    ).start()

    # Install / diagnostic reports: pending flush on start, then one heartbeat a day when on.
    telemetry.start_scheduler(lambda: _shutting_down)

    # OpenClaw budget metrics → AE ingest (#216); no-op unless [openclaw]
    # sets monthly_budget_usd or notify_cost_anomalies.
    try:
        openclaw.start_budget_monitor(_push_stream_metrics, _HOSTNAME,
                                      lambda: _shutting_down)
    except Exception as _e:
        log.warning("openclaw budget monitor startup failed: %s", _e)

    # Scheduled automatic backups (#218); no-op when [manager.backup] disables it.
    try:
        _maybe_start_backup_scheduler()
    except Exception as _e:
        log.warning("backup scheduler startup failed: %s", _e)

    # Pinned-baseline re-check watcher (#882); idle until [manager.bench_baselines] enables it.
    try:
        bench_baseline.start_thread(_bench_watcher, lambda: _shutting_down)
    except Exception as _e:
        log.warning("bench baseline watcher startup failed: %s", _e)

    # Tower alert watcher (#924); idle until manager.tower.enabled and diagnose_alarms are on.
    try:
        tower_watch.start_thread(_tower_watcher, lambda: _shutting_down)
    except Exception as _e:
        log.warning("tower watcher startup failed: %s", _e)

    # Job dispatcher (#915): requeues what a restart interrupted, then ticks every registered kind.
    try:
        _jobs_service.recover()
        jobs.start_thread(_jobs_service, lambda: _shutting_down)
    except Exception as _e:
        log.warning("jobs dispatcher startup failed: %s", _e)

    # Forecast (#1031): metric sampler + schedule ticker; both idle until manager.forecast.enabled.
    try:
        forecast_sampler.start_thread(_forecast_sampler, lambda: _shutting_down)
        _start_forecast_ticker()
    except Exception as _e:
        log.warning("forecast startup failed: %s", _e)

    open_connections.start(lambda: _shutting_down)
    try:
        direct_streams.end_earlier()
    except Exception as _e:
        log.warning("ending earlier direct streams failed: %s", _e)

    # Audit log retention purge (#794): at start, then every 24 h.
    _start_audit_purge_thread()

    # Profile / alias store reconcile (#1009): after a short grace, then every 6 h.
    try:
        _store_reconciler.start_thread(lambda: _shutting_down)
    except Exception as _e:
        log.warning("stores reconcile startup failed: %s", _e)

    # optionally serve HTTPS on a second port using the
    # manager's own server cert (signed by the internal CA). Defaults
    # off; flip MANAGER_TLS_PORT to enable. Plain HTTP on 5000 stays
    # up either way
    _maybe_start_manager_tls_server()
    try:
        _maybe_start_tool_origin_servers()
    except Exception as _e:
        log.warning("tool-origin listener startup failed: %s", _e)
    # Standalone WS proxy thread for /ws/alarm — no-op unless ws_proxy_port set.
    try:
        _maybe_start_alarm_ws_proxy()
    except Exception as _e:
        log.warning("WS proxy startup failed: %s", _e)
    # Standalone aiohttp SSE daemon for /api/llama-state/stream (#110) — no-op
    # unless [manager].stream_proxy_port is set and aiohttp is installed.
    try:
        sse_daemon.start(
            port=int(getattr(settings.manager, "stream_proxy_port", 5445) or 0),
            lifetime_s=float(getattr(settings.manager, "stream_proxy_lifetime_s", 600.0) or 600.0),
            keepalive_s=float(getattr(settings.manager, "stream_keepalive_s", 8.0) or 8.0),
            secret=agent_registry.handoff_key(),
            snapshot_fn=_build_llama_state_payload,
            is_shutting_down=lambda: _shutting_down,
            admit=open_connections.admit,
            track=open_connections.track,
        )
    except Exception as _e:
        log.warning("SSE daemon startup failed: %s", _e)
    # Issue the alarm-engine TLS cert (no-op unless [alarm_engine].tls_enabled).
    # Co-located AE reads data/ae-tls.* directly; split installs copy them over.
    try:
        _ensure_ae_server_cert()
    except Exception as _e:
        log.warning("alarm-engine cert issuance failed: %s", _e)
    if bool(settings.alarm_engine.tls_enabled):
        threading.Thread(target=_ae_role_watcher, daemon=True, name="ae-role-watcher").start()

    # Warn when alarm_engine_url is a non-self hostname (split install): agents
    # must resolve it — the co-located rewrite only helps when the AE is here.
    with best_effort("startup: split-install hostname warning", log=log):
        from urllib.parse import urlparse as _urlparse
        import ipaddress as _ipaddr
        _ae_h = (_urlparse(_alarm_engine_url or "").hostname or "").lower()
        if _ae_h and _ae_h not in _SELF_HOSTS:
            try:
                _ipaddr.ip_address(_ae_h)
            except ValueError:
                log.warning(
                    "alarm_engine_url host %r is a hostname on a split install — every "
                    "agent must resolve it (DNS or /etc/hosts). Prefer an IP in "
                    "[alarm_engine].alarm_engine_url so agents need no resolution "
                    "(the AE TLS cert SAN auto-covers the IP).", _ae_h)

    _http_srv = _new_cheroot_server((settings.manager.host, settings.manager.port))
    log.info("  Manager HTTP: listening on http://%s:%d (%d worker threads, listen backlog %d)",
             settings.manager.host, settings.manager.port,
             int(getattr(settings.manager, "http_threads", 64) or 64), _listen_backlog())

    # systemd stop sends SIGTERM. Without a handler Python raises
    # SystemExit straight through cheroot's accept loop and the shutdown
    # banner never gets a chance to run. Catch the signal, print the
    # banner first (so it's always in the journal), drain SSE clients
    # so cheroot.stop() can join its worker threads, then arm a hard
    # backstop — cheroot's graceful stop waits indefinitely on any
    # still-open response stream (typically a browser EventSource with
    # no client-side close trigger), which used to time systemd out
    # at 90 s and escalate to SIGKILL.
    def _graceful_stop(signum, _frame):
        global _shutting_down
        if _shutting_down:
            return
        _shutting_down = True
        log.info("received signal %d, shutting down", signum)
        try:
            _log_shutdown_banner()
        except Exception as e:
            log.warning("shutdown banner failed: %s", e)
        # Flush the agent registry once so the final in-memory last_heartbeat
        # lands on disk — the per-beat write is throttled, so post-restart
        # liveness would otherwise read stale.
        try:
            agent_registry.save_agents(agent_registry.load_agents())
        except Exception as e:
            log.warning("registry flush on shutdown failed: %s", e)
        with best_effort("graceful stop: write refused-request summary", log=log):
            _AUDIT_REFUSED.flush(force=True)
        # Wake every SSE generator so its queue.get() returns and the
        # `while not _shutting_down` guard exits the loop.
        with best_effort("graceful stop: wake SSE subscribers", log=log):
            provider_state.STORE.wake_all(None)
        # Stop the SSE daemon (its subscribers were already woken by wake_all).
        with best_effort("graceful stop: stop sse daemon", log=log):
            sse_daemon.stop()
        # Hard backstop: if cheroot.stop() can't drain within 3 s
        # (typically because of long-lived SSE / log-tail streams that
        # don't honor _shutting_down), exit the process so systemd
        # doesn't have to escalate. The registry was flushed above; the
        # OS cleanup on exit covers the rest (no other on-disk state).
        def _force_exit():
            log.info("forced exit after stop timeout")
            os._exit(0)
        threading.Timer(3.0, _force_exit).start()
        try:
            _http_srv.stop()
        except Exception as e:
            log.warning("HTTP server stop failed: %s", e)
    try:
        signal.signal(signal.SIGTERM, _graceful_stop)
    except (ValueError, AttributeError):
        pass

    try:
        _cheroot_serve_with_keepalive(_http_srv)
    except KeyboardInterrupt:
        # Ctrl+C also funnels through the same handler for a single
        # consistent shutdown path.
        _graceful_stop(signal.SIGINT, None)
