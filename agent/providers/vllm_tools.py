"""vLLM benchmark + autotune routes (#894): vllm bench serve, the live speed-bench and the serve-flag tuner, on llama.py's shared bench/autotune state so one tool runs per host at a time."""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from _best_effort import best_effort  # type: ignore[import-not-found]  # sibling at agent root
from fastapi import Header, HTTPException, Query
from fastapi.responses import StreamingResponse

from . import _shared
from . import llama as _ll
from . import llama_autotune as _at
from . import llama_bench_live as _bl
from . import lms_timings_shim as _shim
from . import vllm as _v
from . import lms_tools as _lt
from . import vllm_autotune as _vat
from . import run_conditions

log = logging.getLogger("llm-systems-agent.providers.vllm_tools")


def _ctx():
    return _v._require_ctx()


def _unit() -> str:
    return _v.with_suffix((_ctx().config.VLLM_SYSTEMD_UNIT or "").strip())


def _read_exec() -> dict:
    return _v.read_exec(_unit())


def _url() -> str:
    return (_ctx().config.VLLM_API_URL or "").rstrip("/")


# ── Benchmark (vllm bench serve) (#357) ────────────────────────────────

def _bench_resolve_bin() -> "tuple[Optional[str], Optional[str]]":
    """(vllm binary path, None) or (None, error). Order: VLLM_BENCH_BIN
    override → svcconfig ExecStart head binary → PATH lookup."""
    cfg = _ctx().config
    override = (getattr(cfg, "VLLM_BENCH_BIN", "") or "").strip()
    if override:
        if Path(override).exists() or shutil.which(override):
            return override, None
        return None, f"VLLM_BENCH_BIN not found: {override}"
    try:
        tokens = _read_exec()["tokens"]
        if tokens:
            cand = tokens[0]
            # Interpreter heads (python -m vllm ...) can't run "bench serve".
            if Path(cand).name == "vllm" and Path(cand).exists():
                return cand, None
    except Exception:
        log.debug("bench bin: svcconfig head unavailable", exc_info=True)
    w = shutil.which("vllm")
    if w:
        return w, None
    return None, ("vllm binary not found — set VLLM_BENCH_BIN in the agent "
                  "config or pip install vllm[bench] on this host")


def _bench_build_cmd(binpath: str, api_url: str, model: str,
                     switches: list, result_dir: str) -> list:
    cmd = [binpath, "bench", "serve",
           "--base-url", api_url, "--model", model,
           "--disable-tqdm",
           "--save-result", "--result-dir", result_dir,
           "--result-filename", "result.json"]
    for s in switches:
        flag = str(s.get("flag") or "").strip()
        if not flag:
            continue
        cmd.append(flag)
        value = s.get("value")
        if value not in (None, ""):
            cmd.append(str(value))
    return cmd


def _bench_tls_switches(binpath: str, api_url: str, switches: list) -> list:
    """--insecure for https on this computer's own address, when this vLLM's bench help lists the flag."""
    if not _v.tls_args(api_url) or any(str(s.get("flag") or "").strip() == "--insecure" for s in switches):
        return []
    for ask in ("--help", "--help=all"):
        try:
            r = subprocess.run([binpath, "bench", "serve", ask], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as e:
            log.debug("vllm bench help: %s", e)
            continue
        if re.search(r"--insecure(?![\w-])", f"{r.stdout}\n{r.stderr}"):
            return [{"flag": "--insecure"}]
    return []


def _bench_leaves_server(tokens: list) -> bool:
    """True when the added bench arguments may send requests somewhere else than the vLLM address."""
    flag = ""
    for tok in tokens:
        name, eq, value = tok.partition("=")
        name = name.replace("_", "-")
        if len(name) > 2 and "--base-url".startswith(name):
            return True
        if flag and not tok.startswith("/"):
            return True
        flag = name if len(name) > 2 and "--endpoint".startswith(name) else ""
        if flag and eq:
            if not value.startswith("/"):
                return True
            flag = ""
    return False


def _bench_env(cmd: list, url: str) -> dict:
    """Popen arguments with the API key in the child's environment; {} without a key for this run."""
    key = _v.request_headers(url).get("Authorization", "").partition(" ")[2]
    if not key or _bench_leaves_server(cmd[cmd.index("--result-filename") + 2:]):
        return {}
    env = {**os.environ, "OPENAI_API_KEY": key}
    return {"env": _bl.direct_env(env, urlsplit(url).hostname or "") if _v._is_here(url) else env}


def _shown_switches(switches: list) -> list:
    """Bench switches with secret values hidden."""
    out = []
    for s in (s for s in switches if isinstance(s, dict)):
        value = s.get("value")
        if run_conditions.secret_flag(str(s.get("flag") or "").strip()) and value not in (None, ""):
            value = "***"
        elif isinstance(value, str):
            value = _v.hide_secrets(value)
        out.append({k: _v.hide_secrets(v) if k == "flag" and isinstance(v, str) else value if k == "value" else v
                    for k, v in s.items()})
    return out


def _bench_extract_extra(data: dict) -> dict:
    """Scalar fields only — drops per-request arrays from the result JSON."""
    return {k: _v.hide_secrets(v) if isinstance(v, str) else v for k, v in data.items()
            if isinstance(v, (int, float, str, bool))}


def _bench_summary(extra: dict) -> dict:
    """Ledger throughput fields from a vllm bench serve result (#780)."""
    return {"gen_tps": extra.get("output_throughput"),
            "pg_tps": extra.get("total_token_throughput"),
            "bench_tool": "vllm-bench-serve"}


def _bench_model_done(model, ok, rc, cancelled, error, extra, switches=None, conditions=None) -> None:
    summary, error = _bench_summary(extra or {}), _v.hide_secrets(error) if error else error
    _ll._bench_put({"type": "model_done", "ok": ok, "rc": rc, "cancelled": cancelled, "error": error,
                    "model_id": model, "run_id": _ll._bench_replay.run_id, **summary,
                    "conditions": conditions})
    _shared.post_tool_run(_ctx(), "benchmark", "vllm", _ll._bench_replay.run_id, model, ok,
                          {**summary, "switches": _shared.switch_map(_shown_switches(switches or []))},
                          conditions=conditions)


def _killpg(proc) -> None:
    """SIGKILL the bench process group, tolerating an already-gone group."""
    try:
        os.killpg(_ll._bench_pgid or proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        # Group already gone.
        pass
    except Exception as e:
        log.warning("vllm bench: killpg failed: %s", e)


def _bench_run_one(binpath: str, model: str, switches: list) -> None:
    """Job thread: run vllm bench serve, stream lines, parse the result JSON."""
    ok, rc, error, extra = False, None, None, {}
    cond = conditions = None
    tmpdir = tempfile.mkdtemp(prefix="vllm-bench-")
    try:
        url = _url()
        cmd = _bench_build_cmd(binpath, url, model, switches + _bench_tls_switches(binpath, url, switches), tmpdir)
        _ll._bench_put({"type": "model_start", "model": model, "cmd": _shown_cmd(cmd)})
        with best_effort("vllm bench: conditions start", log=log):
            cond = run_conditions.start(conditions_facts(model), *run_conditions.samples())
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
                                **_bench_env(cmd, url))
        try: _ll._bench_pgid = os.getpgid(proc.pid)
        except Exception: _ll._bench_pgid = proc.pid
        _ll._bench_proc = proc
        assert proc.stdout is not None
        if _ll._bench_cancel_event.is_set():
            _killpg(proc)
        else:
            for raw in iter(proc.stdout.readline, ""):
                if _ll._bench_cancel_event.is_set():
                    break
                line = _v.hide_secrets(_shared.ANSI_RE.sub("", raw).rstrip())
                if line:
                    _ll._bench_put({"type": "line", "text": line})
            if _ll._bench_cancel_event.is_set():
                _killpg(proc)
        try:
            rc = proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            try: rc = proc.wait(timeout=10)
            except subprocess.TimeoutExpired: error = "benchmark process did not exit after kill"
        with best_effort("vllm bench: conditions finish", log=log):
            conditions = run_conditions.finish(cond, *run_conditions.samples()) if cond else None
        cancelled = _ll._bench_cancel_event.is_set()
        if rc == 0 and not cancelled and error is None:
            try:
                extra = _bench_extract_extra(json.loads(Path(tmpdir, "result.json").read_text()))
                _ll._bench_put({"type": "result", "model_id": model, "extra": extra,
                                "switches": _shown_switches(switches),
                                "run_id": _ll._bench_replay.run_id})
                ok = True
            except Exception as e:
                error = f"benchmark finished but result.json unreadable: {e}"
        elif not cancelled and error is None:
            error = f"vllm bench serve exited rc={rc}"
        _bench_model_done(model, ok, rc, cancelled, error, extra, switches, conditions=conditions)
    except Exception as e:
        _bench_model_done(model, False, rc, _ll._bench_cancel_event.is_set(), str(e), {}, switches,
                          conditions=conditions)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
        _ll._bench_put({"type": "done", "ok": ok, "cancelled": _ll._bench_cancel_event.is_set()})
        _ll._bench_proc = None; _ll._bench_pgid = None
        with _ll._bench_lock:
            _ll._bench_active = False


_bench_kind: Optional[str] = None   # "live" | "offline" while _bench_active


def _busy() -> bool:
    return bool(_ll._bench_active or _ll._autotune_active)


def _busy_kind() -> Optional[str]:
    """Which run holds the slot: autotune, live, offline, or None."""
    if _ll._autotune_active:
        return "autotune"
    return _bench_kind if _ll._bench_active else None


def _claim(kind: str = "live") -> Optional[dict]:
    """Take the shared bench slot and open a new replay run; the refusal dict when busy."""
    global _bench_kind
    with _ll._bench_lock:
        if _busy():
            return {"ok": False, "error": "Another benchmark or autotune is in progress"}
        _ll._bench_active = True
        _bench_kind = kind
        with _ll._bench_cond:
            _ll._bench_replay.start_run(uuid.uuid4().hex[:12])
    _ll._bench_cancel_event.clear()
    return None


def _open_shim(url: str) -> "_shim.Shim":
    """The timings shim in front of vLLM, with vLLM's key and certificate rule for its calls."""
    headers = _v.request_headers(url)
    keyed: "dict[str, Any]" = {"headers": lambda: _v.request_headers(url)} if headers else {}
    sh = _shim.Shim(url, native=False, label="vLLM", **keyed)
    sh.extra = {**_shared.key_args(headers, _v._is_here(url)), **_v.tls_args(url)}
    if keyed:
        sh.on_error = _v.note_error
        sh.session.hooks["response"].append(lambda r, *_a, **_k: _v.note_answer(r.status_code, r.request.headers))
    if _v.tls_args(url):
        sh.session.verify = False
    return sh


def _not_serving(why: str) -> dict:
    """The refusal when /v1/models lists nothing: what to do about the API key, else why."""
    return {"ok": False, "error": (_v.key_note() or _v.NEEDS_KEY) if _v._needs_key else why}


def _served_ids() -> list:
    try:
        r = _v.api_request("get", "/v1/models", 3)
        if r.ok:
            return [m.get("id") for m in ((r.json() or {}).get("data") or []) if isinstance(m, dict) and m.get("id")]
    except Exception:
        log.debug("vllm /v1/models unreachable", exc_info=True)
    return []


def vllm_bench_run(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _ctx().check_bearer(authorization); _v._vllm_check_enabled()
    switches = body.get("switches", [])
    if not isinstance(switches, list):
        raise HTTPException(status_code=400, detail="switches must be a list")
    served = _served_ids()
    if not served:
        return _not_serving("vLLM server is not running — start it before benchmarking")
    model = (body.get("model") or "").strip() or served[0]
    binpath, err = _bench_resolve_bin()
    if not binpath:
        return {"ok": False, "error": err}
    refused = _claim("offline")
    if refused:
        return refused
    threading.Thread(target=_bench_run_one, args=(binpath, model, switches), daemon=True).start()
    return {"ok": True, "run_id": _ll._bench_replay.run_id}


def vllm_bench_stream(authorization: Optional[str] = Header(default=None), token: Optional[str] = Query(default=None),
                      last_event_id: Optional[str] = Header(default=None, alias="Last-Event-ID")) -> StreamingResponse:
    _ctx().check_stream_auth(authorization, token, "/vllm/bench/stream"); _v._vllm_check_enabled()
    return _shared.bench_replay_sse(_ll._bench_replay, _ll._bench_cond, lambda: _ll._bench_active, last_event_id)


def vllm_bench_cancel(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _ctx().check_bearer(authorization); _v._vllm_check_enabled()
    return _ll._bench_cancel_impl([])


def vllm_tools_state(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    """Whether a bench/autotune job is running, for the manager Tools view."""
    _ctx().check_bearer(authorization)
    return {"ok": True, "bench_active": bool(_ll._bench_active),
            "autotune_active": bool(_ll._autotune_active), "quality_active": False}


# ── live benchmark (speed-bench) ───────────────────────────────────────

DEFAULT_MAX_NUM_SEQS = 256


def _unit_args() -> list:
    """Arg rows of the unit's start command; [] when it can't be read."""
    return _v.split_exec(_read_exec()["tokens"])[1]


def _arg_value(args: list, flag: str) -> Optional[str]:
    return next((str(a.get("value")) for a in args if a.get("flag") == flag and a.get("value") is not None), None)


def _max_num_seqs(args: list) -> int:
    v = _arg_value(args, "--max-num-seqs")
    try:
        return max(1, int(v)) if v else DEFAULT_MAX_NUM_SEQS
    except ValueError:
        return DEFAULT_MAX_NUM_SEQS


def _spec_of(args: list) -> Optional[dict]:
    raw = _arg_value(args, "--speculative-config") or _arg_value(args, "-sc")
    if not raw:
        return None
    try:
        cfg = json.loads(raw)
    except ValueError:
        return {"method": "custom", "n": None}
    if not isinstance(cfg, dict):
        return None
    n = cfg.get("num_speculative_tokens")
    return {"method": str(cfg.get("method") or ("draft_model" if cfg.get("model") else "unknown")),
            "n": int(n) if isinstance(n, (int, float)) else None}


def _requests_running() -> int:
    with best_effort("vllm tools: metrics", log=log):
        m = _v.api_request("get", "/metrics", 3)
        if m.ok:
            n = _v._fam_sum(_v._parse_prom_families(m.text), "vllm:num_requests_running")
            return int(n) if n is not None else 0
    return 0


def _build() -> str:
    with best_effort("vllm tools: version", log=log):
        r = _v.api_request("get", "/version", 3)
        if r.ok:
            return str((r.json() or {}).get("version") or "")[:64]
    return ""


def _shown_cmd(tokens: list) -> str:
    """argv as one command line with secrets hidden."""
    return _v.hide_secrets(shlex.join(run_conditions.redact_args(tokens)))


def _unit_cmdline() -> Optional[str]:
    """The unit's start command with secrets hidden; None when it can't be read."""
    tokens = _read_exec()["tokens"]
    return _shown_cmd(tokens) if tokens else None


def _snapshot_dir(model_id: str) -> Optional[Path]:
    """Local model dir, else the HF cache snapshot (refs/main, else the first) for the repo id."""
    local = Path(model_id)
    if local.is_absolute() and local.is_dir():
        return local
    repo = _ll._hf_cache_root() / ("models--" + model_id.replace("/", "--"))
    snaps = repo / "snapshots"
    try:
        ref = (repo / "refs" / "main").read_text().strip()
    except OSError:
        ref = ""
    if ref and (snaps / ref).is_dir():
        return snaps / ref
    try:
        found = sorted(d for d in snaps.iterdir() if d.is_dir())
    except OSError:
        return None
    return found[0] if found else None


def _max_model_len() -> Optional[int]:
    v = _first_model_row().get("max_model_len")
    return int(v) if isinstance(v, (int, float)) else None


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def conditions_facts(model_id: str) -> dict:
    """Run-conditions facts for the served vLLM model; None for anything unknown."""
    snap = _ll._guard("vllm snapshot", lambda: _snapshot_dir(model_id))
    cfg = _read_json(snap / "config.json") if snap else {}
    qcfg = cfg.get("quantization_config") if isinstance(cfg.get("quantization_config"), dict) else {}
    gen = _read_json(snap / "generation_config.json") if snap else {}
    args = _ll._guard("vllm unit args", _unit_args, []) or []
    build = _ll._guard("vllm build", _build)
    ctx_len = _ll._guard("vllm max_model_len", _max_model_len) or _arg_value(args, "--max-model-len")
    label, driver = _ll._guard("gpu", _ll._gpu_label, (None, None))
    return {"gpu_label": label, "driver": driver, "backend": "vLLM",
            "backend_build": f"vllm {build}" if build else None,
            "server_cmd": _ll._guard("vllm cmdline", _unit_cmdline),
            "model_id": model_id, "model_path": str(snap) if snap else None,
            "quantization": (_arg_value(args, "--quantization") or qcfg.get("quant_method")
                             or cfg.get("torch_dtype") or None),
            "context": int(ctx_len) if str(ctx_len or "").isdigit() else None,
            "sampling": {k: gen[k] for k in _ll._SAMPLING_KEYS if k in gen} or None}


def _bench_server() -> dict:
    """Running-server snapshot in the live bench's shape: served ids, slots from --max-num-seqs, spec, build."""
    out: dict = {"up": False, "url": _url(), "provider": "vllm", "models": [], "loaded_id": None,
                 "slots_idle": 0, "slots_total": 0, "spec": None, "build": ""}
    ids = _served_ids()
    if not ids:
        return out
    out["up"] = True
    out["models"] = [{"id": i, "status": "loaded"} for i in ids]
    out["loaded_id"] = ids[0]
    args = _unit_args()
    out["slots_total"] = _max_num_seqs(args)
    out["slots_idle"] = max(0, out["slots_total"] - _requests_running())
    out["spec"] = _spec_of(args)
    out["build"] = _build()
    return out


def vllm_bench_live_preflight(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _ctx().check_bearer(authorization); _v._vllm_check_enabled()
    cfg = _ctx().config
    return {"ok": True, "provider": "vllm", "server": _bench_server(), "runtime": _ll._bench_live_runtime(),
            "datasets": _bl.read_marker(cfg.AGENT_INSTALL_DIR), "benches": list(_bl.BENCHES),
            "busy": _busy(), "busy_kind": _busy_kind()}


def vllm_run_conditions(model: str = Query(...), authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _ctx().check_bearer(authorization); _v._vllm_check_enabled()
    if model not in _served_ids():
        raise HTTPException(404, "unknown model")
    return run_conditions.start(conditions_facts(model), *run_conditions.samples())


def vllm_bench_live_setup(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _ctx().check_bearer(authorization); _v._vllm_check_enabled()
    benches = [b for b in (body.get("prefetch") or []) if b in _bl.BENCHES]
    refused = _claim()
    if refused:
        return refused
    threading.Thread(target=_ll._bench_live_setup_job, args=(benches,), daemon=True).start()
    return {"ok": True, "run_id": _ll._bench_replay.run_id}


def vllm_bench_live_run(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _ctx().check_bearer(authorization); _v._vllm_check_enabled()
    try:
        req = _bl.validate_run_request(body or {})
    except (ValueError, TypeError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    if (body or {}).get("builds"):
        raise HTTPException(status_code=400, detail="builds needs the llama provider")
    if _busy():
        return {"ok": False, "error": "Another benchmark or autotune is in progress"}
    server = _bench_server()
    if not server["up"]:
        return _not_serving("vLLM server is not running")
    if not any(m.get("id") == req["model_id"] for m in server["models"]):
        return {"ok": False, "error": f"vLLM does not serve {req['model_id']}"}
    rt = _ll._bench_live_runtime()
    if not rt["python"] or not rt["script"]:
        return {"ok": False, "error": "speed-bench runtime not installed", "runtime": rt}
    refused = _claim()
    if refused:
        return refused
    threading.Thread(target=_bench_run_shimmed, args=(req, server, rt["python"], rt["script"]), daemon=True).start()
    return {"ok": True, "run_id": _ll._bench_replay.run_id}


def _bench_run_shimmed(req: dict, server: dict, python: str, script: str) -> None:
    """The live run behind the timings shim in streaming mode: vLLM reports no prefill/decode timings."""
    started = False
    try:
        with _open_shim(server["url"]) as sh:
            srv = dict(server, url=sh.url, lms_url=server["url"], timings="shim")
            _ll._bench_put({"type": "line", "model_id": req["model_id"],
                            "text": "[vllm] timings: OpenAI streaming marks (first token / last token)"})
            started = True
            _ll._bench_live_run_all(req, srv, python, script, provider="vllm")
    except Exception as e:
        if started:
            raise
        _bench_start_failed(req["model_id"], e)


def _bench_start_failed(model_id: str, e: Exception) -> None:
    """Close the run and free the bench slot when the shim fails before the run starts."""
    _ll._bench_put({"type": "line", "model_id": model_id, "text": f"error: {e}"})
    _ll._bench_put({"type": "done", "ok": False, "cancelled": False, "count": 0})
    _ll._bench_proc = None; _ll._bench_pgid = None
    with _ll._bench_lock:
        _ll._bench_active = False


# ── autotune (#894) ────────────────────────────────────────────────────

_AT_KV_SIZE_RE = re.compile(r"(?:GPU|CPU) KV cache size:\s*([\d,]+)\s*tokens")
_AT_MAX_CONC_RE = re.compile(r"Maximum concurrency for\s*([\d,]+)\s*tokens per request:\s*([\d.]+)x")
_AT_EST_MAX_RE = re.compile(r"estimated maximum model length is\s*([\d,]+)")
_AT_KV_CAP_OLD_RE = re.compile(r"maximum number of tokens that can be stored in KV cache \(([\d,]+)\)")
_AT_DERIVED_MAX_RE = re.compile(r"derived max_model_len \((\d[\d,]*)\)")
_AT_FATAL_RE = re.compile(r"EngineCore failed|Engine core initialization failed|ValueError|"
                          r"RuntimeError|OutOfMemoryError|CUDA out of memory")
_AT_ERR_MSG_RE = re.compile(r"\b[A-Za-z]+Error: \S")
# Grace wait for the max-concurrency line after the KV-size line arrives; lines read after a fatal match.
_AT_CONC_GRACE_S = 8.0
_AT_FATAL_TAIL_LINES = 20
READY_WAIT_S = 60.0
RESTART_TIMEOUT_S = _v.RESTART_TIMEOUT_S
_autotune_thread: Optional[threading.Thread] = None


def _at_num(s: str) -> int:
    return int(s.replace(",", ""))


def _at_watch_journal(unit: str, timeout_s: float, step: str,
                      started: Optional[threading.Event] = None, holder: Optional[dict] = None) -> dict:
    """Follow the unit journal until a KV-capacity answer, engine failure, cancel or timeout;
    emits line + loading_progress events on the shared autotune stream while waiting."""
    res: dict[str, Any] = {"outcome": "timeout"}
    tail = 0
    proc = subprocess.Popen(["journalctl", "-u", unit, "-n", "0", "-f", "-o", "cat"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, start_new_session=True)
    _ll._autotune_track_aux(proc)
    if holder is not None:
        holder["proc"] = proc
    if started is not None:
        started.set()

    def _kill_local():
        try:
            proc.kill()
        except Exception:
            log.debug("journal watcher kill failed", exc_info=True)

    killer = threading.Timer(timeout_s, _kill_local)
    killer.daemon = True
    killer.start()
    hb_stop = threading.Event()

    def _hb():
        start = time.monotonic()
        ticks = 0
        while not hb_stop.wait(2.0):
            ticks += 1
            _ll._autotune_put({"type": "loading_progress", "step": step,
                               "elapsed_s": round(time.monotonic() - start, 1), "timeout_s": timeout_s})
            if time.monotonic() - start > 15 and ticks % 5 == 0:
                try:
                    r = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=5)
                    if (r.stdout or "").strip() == "failed":
                        res["unit_state"] = "failed"
                        _kill_local()
                        return
                except Exception:
                    log.debug("is-active poll failed", exc_info=True)

    hb_thread = threading.Thread(target=_hb, daemon=True)
    hb_thread.start()
    try:
        assert proc.stdout is not None
        for raw in iter(proc.stdout.readline, ""):
            if _ll._autotune_cancel_event.is_set():
                res["outcome"] = "cancelled"
                break
            line = _shared.ANSI_RE.sub("", raw).rstrip()
            if not line:
                continue
            shown = _v.hide_secrets(line)
            _ll._autotune_put({"type": "line", "text": shown})
            m = _AT_MAX_CONC_RE.search(line)
            if m:
                res["max_conc"] = float(m.group(2))
            m = _AT_KV_SIZE_RE.search(line)
            if m and res["outcome"] != "kv":
                res.update(outcome="kv", kv_tokens=_at_num(m.group(1)))
                # Quiet journals block readline; a short timer forces EOF.
                killer.cancel()
                killer = threading.Timer(_AT_CONC_GRACE_S, _kill_local)
                killer.daemon = True
                killer.start()
            m = _AT_EST_MAX_RE.search(line) or _AT_KV_CAP_OLD_RE.search(line)
            if m and res["outcome"] != "kv":
                res.update(outcome="est_max", est_max_len=_at_num(m.group(1)))
                break
            if res["outcome"] == "fatal":
                # A traceback's message line follows its "raise" line; keep the message.
                if _AT_ERR_MSG_RE.search(line):
                    res["fatal_line"] = shown[:300]
                    m = _AT_DERIVED_MAX_RE.search(line)
                    if m:
                        res["derived_max"] = _at_num(m.group(1))
                    break
                tail -= 1
                if tail <= 0:
                    break
                continue
            if res["outcome"] != "kv" and _AT_FATAL_RE.search(line):
                res.update(outcome="fatal", fatal_line=shown[:300])
                m = _AT_DERIVED_MAX_RE.search(line)
                if m:
                    res["derived_max"] = _at_num(m.group(1))
                if _AT_ERR_MSG_RE.search(line):
                    break
                tail = _AT_FATAL_TAIL_LINES
                killer.cancel()
                killer = threading.Timer(_AT_CONC_GRACE_S, _kill_local)
                killer.daemon = True
                killer.start()
                continue
            if res["outcome"] == "kv" and res.get("max_conc") is not None:
                break
        if _ll._autotune_cancel_event.is_set():
            res["outcome"] = "cancelled"
        elif res["outcome"] == "timeout" and res.get("unit_state"):
            res.update(outcome="fatal", fatal_line=f"unit {unit} is {res['unit_state']} after restart")
    finally:
        hb_stop.set()
        killer.cancel()
        _kill_local()
        hb_thread.join(timeout=6)
        _ll._autotune_untrack_aux()
    return res


def _at_wait_ready(timeout_s: float = READY_WAIT_S) -> Optional[dict]:
    """Poll /v1/models until it lists a model; that row, or None on timeout / cancel."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline and not _ll._autotune_cancel_event.is_set():
        try:
            r = _v.api_request("get", "/v1/models", 3)
            if r.ok:
                data = (r.json() or {}).get("data") or []
                if data:
                    return data[0]
        except Exception:
            log.debug("vllm readiness poll failed", exc_info=True)
        time.sleep(2)
    return None


def _at_restart_and_watch(unit: str, timeout_s: float, step: str) -> dict:
    """Start the journal watcher in a thread, then restart the unit."""
    holder: dict[str, Any] = {}
    started = threading.Event()
    t = threading.Thread(target=lambda: holder.update(_at_watch_journal(unit, timeout_s, step, started=started, holder=holder)),
                         daemon=True)
    t.start()
    started.wait(timeout=5)
    r = _v._vllm_systemctl("restart", timeout=RESTART_TIMEOUT_S)
    if not r["ok"]:
        proc = holder.get("proc")
        if proc is not None:
            with best_effort("vllm autotune: stop journal watcher", log=log):
                proc.kill()
        t.join(timeout=10)
        return {"outcome": "fatal", "fatal_line": f"systemctl restart failed: {r.get('error')}"}
    t.join(timeout=timeout_s + 15)
    out = {k: v for k, v in holder.items() if k != "proc"}
    return out or {"outcome": "timeout"}


def _head_model(head_tokens: list) -> Optional[str]:
    """The served model: the token after `serve` in the command head."""
    return next(iter(head_tokens[head_tokens.index("serve") + 1:]), None) if "serve" in head_tokens else None


def _first_model_row() -> dict:
    """The first /v1/models row, or {} when the server is unreachable."""
    with best_effort("vllm /v1/models row", log=log):
        r = _v.api_request("get", "/v1/models", 3)
        if r.ok:
            data = (r.json() or {}).get("data") or []
            if data and isinstance(data[0], dict):
                return data[0]
    return {}


def _shown_args(args: list) -> str:
    """Arg rows as text with secrets hidden."""
    return _v.hide_secrets(" ".join(run_conditions.redact_args(_shared.build_svcconfig_tokens([], args))))


_EDITED_ERR = "The vLLM service was changed during the run. The change was kept and auto-tune stopped."
_RESTART_HINT = " Restart the vLLM server to use it."


def _edited(unit: str, known: tuple) -> bool:
    """True when the unit's start command can be read and is none of the known token lists."""
    cur = _v.read_exec(unit)
    return bool(cur["ok"]) and cur["tokens"] not in known


class _VllmBackend:
    """Real backend for vllm_autotune._Run: ExecStart edit → restart → journal KV read → /v1/models → speed-bench stick."""

    def __init__(self, model_id: str, run_id: str, unit: str, head_tokens: list, orig_args: list,
                 bench_url: str, load_timeout_s: float):
        self.model_id, self.run_id, self.unit = model_id, run_id, unit
        self.head_tokens, self.orig_args = list(head_tokens), [dict(a) for a in orig_args]
        self.bench_url, self.load_timeout_s = bench_url, float(load_timeout_s)
        self._n = 0
        self.dirty = False
        self.orig = _shared.build_svcconfig_tokens(self.head_tokens, self.orig_args)
        self.wrote: "Optional[list]" = None
        self.left: "Optional[list]" = None
        self.edited = ""
        self.service: Any = None
        self.restore_due = False

    def drafts(self) -> list:
        return []

    def current(self) -> dict:
        served = _served_ids()
        config = _vat.config_from_args(self.orig_args)
        max_ctx = None
        if "max_model_len" not in config:
            v = _first_model_row().get("max_model_len")
            max_ctx = int(v) if isinstance(v, int) and v > 0 else None
        served_id = self.model_id if self.model_id in served else (served[0] if served else _head_model(self.head_tokens))
        return {"loaded": True, "served": served_id,
                "config": config, "max_ctx": max_ctx}

    def load(self, config: dict, measure: Optional[dict]) -> dict:
        t0 = time.monotonic()
        if _ll._autotune_cancel_event.is_set():
            return {"ok": False, "error": "cancelled"}
        try:
            args = _vat.args_with_config(self.orig_args, config)
        except ValueError as e:
            return {"ok": False, "rejected": True, "error": str(e)}
        command = _edited(self.unit, (self.orig, self.wrote, self.left))
        if command or _v.service_changed(self.service, self.unit):
            # True when the original start command is put back at the end, with a restart.
            restarts = not command and (self.dirty or self.restore_due)
            self.edited = _EDITED_ERR + ("" if restarts else _RESTART_HINT)
            raise RuntimeError(self.edited)
        _ll._autotune_put({"type": "line", "model_id": self.model_id,
                           "text": "[autotune] restart with " + _shown_args(args)})
        before = _v.read_exec(self.unit)["tokens"]
        r = _v._svcconfig_write(self.head_tokens, args)
        tokens = _shared.build_svcconfig_tokens(self.head_tokens, args)
        if tokens and (r.get("ok") or _v.agent_dropin_is(self.unit, tokens)):
            self.wrote, self.left = tokens, None
            self.dirty = tokens != self.orig
        if not r.get("ok"):
            after = _v.read_exec(self.unit)
            self.left = after["tokens"] if after["ok"] else tokens
            self.dirty = self.dirty or not after["ok"] or after["tokens"] != before
            return {"ok": False, "error": _v.hide_secrets(str(r.get("error") or "svcconfig write failed"))[:300]}
        watch = _at_restart_and_watch(self.unit, self.load_timeout_s, "load")
        if watch["outcome"] == "cancelled":
            return {"ok": False, "error": "cancelled"}
        if watch["outcome"] == "est_max":
            return {"ok": False, "rejected": True, "est_max_len": watch["est_max_len"],
                    "error": f"engine estimates the maximum model length at {watch['est_max_len']:,}"}
        if watch["outcome"] != "kv":
            err = watch.get("fatal_line") or f"no KV-capacity answer in the journal ({watch['outcome']})"
            out = {"ok": False, "rejected": True, "error": str(err)[:300]}
            if watch.get("derived_max"):
                out["derived_max"] = watch["derived_max"]
            return out
        row = _at_wait_ready(READY_WAIT_S)
        if row is None:
            if _ll._autotune_cancel_event.is_set():
                return {"ok": False, "error": "cancelled"}
            return {"ok": False, "rejected": True, "error": "the server did not answer /v1/models after the restart"}
        out = {"ok": True, "error": None, "config": dict(config),
               "ctx": row.get("max_model_len") or config.get("max_model_len"),
               "kv_tokens": watch.get("kv_tokens"), "max_conc": watch.get("max_conc"),
               "load_s": round(time.monotonic() - t0, 1), "stick": None}
        if measure:
            out["stick"] = _at.repeat_stick(lambda: self._stick_once(measure))
        return out

    def _stick_once(self, measure: dict) -> dict:
        self._n += 1
        return _lt.stick_run(self.bench_url, self.model_id, self.run_id, self._n, measure)


def _restore(head_tokens: list, orig_args: list, added: "Optional[list]" = None) -> None:
    """Puts the original start command back and restarts the unit; a drop-in the run added is removed
    while it still holds the added tokens."""
    _ll._autotune_put({"type": "line", "text": "[autotune] restoring the original server flags"})
    unit = _unit()
    if added and _v.agent_dropin_is(unit, added) and _v.remove_agent_dropin(unit):
        r = _v._vllm_systemctl("restart", timeout=RESTART_TIMEOUT_S)
    else:
        r = _v._svcconfig_write(head_tokens, orig_args, restart=True, restart_timeout=RESTART_TIMEOUT_S)
    if not r.get("ok"):
        _ll._autotune_put({"type": "rollback_failed", "error": r.get("error") or "rollback restart failed"})


def _autotune_run_all(req: dict, head_tokens: list, orig_args: list) -> None:
    run_id = _ll._autotune_run_id
    unit = _unit()
    applied = False
    dirty = False
    had_none = False
    wrote = left = None
    edited = ""
    try:
        had_none, service = _v.no_agent_dropin(unit), _v.service_snapshot(unit)
        with _open_shim(_url()) as sh:
            rt = _ll._bench_live_runtime()
            env = {"run_id": run_id, "runtime": bool(rt["python"] and rt["script"]), "provider": "vllm"}
            try:
                for mid in req["model_ids"]:
                    if _ll._autotune_cancel_event.is_set():
                        break
                    backend = _VllmBackend(mid, run_id, unit, head_tokens, orig_args, sh.url, req["load_timeout_s"])
                    backend.wrote, backend.left, backend.service = wrote, left, service
                    backend.restore_due = dirty
                    cond = None
                    with best_effort("vllm autotune: conditions start", log=log):
                        cond = run_conditions.start(conditions_facts(mid), *run_conditions.samples())
                    for _k in ("conditions", "finish_conditions"):
                        env.pop(_k, None)
                    if isinstance(cond, dict):
                        env["conditions"] = cond
                        env["finish_conditions"] = lambda c=cond: run_conditions.finish(c, *run_conditions.samples())
                    try:
                        done = _vat.run_model(mid, req, backend, _ll._autotune_put, _ll._autotune_cancel_event.is_set, env)
                    finally:
                        dirty = dirty or backend.dirty
                        wrote, left, edited = backend.wrote, backend.left, backend.edited
                    applied = applied or bool(done.get("applied"))
                    _shared.post_tool_run(_ctx(), "autotune", "vllm", run_id, mid, done["ok"], _vat.ledger_summary(done),
                                          conditions=done.get("conditions"))
                    if edited:
                        break
            finally:
                # Restore even after a cancel: the cancel flag only stops measuring, not the rollback.
                was_cancel = _ll._autotune_cancel_event.is_set()
                _ll._autotune_cancel_event.clear()
                known = (_shared.build_svcconfig_tokens(head_tokens, orig_args), wrote, left)
                if applied and wrote and _edited(unit, (wrote,)):
                    _ll._autotune_put({"type": "line", "text": "[autotune] the start command was changed after the tuned "
                                                               "settings were applied and was kept"})
                elif not applied and (dirty or (had_none and wrote)) and _edited(unit, known):
                    _ll._autotune_put({"type": "line", "text": "[autotune] the start command was changed during the run and "
                                                               "was kept, so the original was not restored. "
                                                               "Restart the vLLM server to use it."})
                elif not applied and dirty:
                    with best_effort("vllm autotune: restore ExecStart", log=log):
                        _restore(head_tokens, orig_args, wrote if had_none else None)
                elif not applied and had_none and wrote:
                    with best_effort("vllm autotune: remove the added drop-in", log=log):
                        if _v.agent_dropin_is(unit, wrote) and not _v.remove_agent_dropin(unit):
                            _restore(head_tokens, orig_args)
                if was_cancel:
                    _ll._autotune_cancel_event.set()
        cancelled = _ll._autotune_cancel_event.is_set()
        _ll._autotune_put({"type": "done", "ok": not cancelled and not edited, "cancelled": cancelled,
                           "count": len(req["model_ids"]), **({"error": edited} if edited else {})})
    except Exception as e:
        log.error("vllm autotune run error: %s", e, exc_info=True)
        _ll._autotune_put({"type": "done", "ok": False, "error": str(e)})
    finally:
        with best_effort("vllm autotune: drop run scratch dir", log=log):
            shutil.rmtree(_bl.bench_dir(_ctx().config.AGENT_INSTALL_DIR) / "runs" / f"at-{run_id}", ignore_errors=True)
        _ll._autotune_untrack_aux()
        with _ll._autotune_lock:
            _ll._autotune_active = False
            _ll._autotune_quality = False


def _unit_active() -> bool:
    unit = _unit()
    if not unit:
        return False
    try:
        r = subprocess.run(["systemctl", "is-active", unit],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return (r.stdout or "").strip() == "active"


def vllm_autotune_preflight(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    """What the tuner can do on this host: server state, the served model with its serve flags, the bench runtime."""
    _ctx().check_bearer(authorization); _v._vllm_check_enabled()
    rt = _ll._bench_live_runtime()
    server = _bench_server()
    return {"ok": True, "provider": "vllm", "busy": _busy(), "autotune_active": bool(_ll._autotune_active),
            "quality_active": False, "unit_active": _unit_active(), "server": server,
            "models": [{"key": m["id"], "loaded": True, "type": "llm"} for m in server["models"]],
            "config": _vat.config_from_args(_unit_args()), "drafts_for": {},
            "runtime": {"ok": bool(rt["python"] and rt["script"]), **rt},
            "ram_total_mb": _ll._ram_total_mb(), "free_mb": None, "vram_total_mb": None}


def vllm_autotune_run(body: dict, authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _ctx().check_bearer(authorization); _v._vllm_check_enabled()
    body = body or {}
    served = _served_ids()
    if _vat.is_legacy(body):
        if not served:
            return _not_serving("vLLM server is not running — start it before auto-tune")
        body = _vat.legacy_body(body, served[0])
    try:
        req = _vat.validate_request(body)
    except (ValueError, TypeError, AttributeError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not served:
        return _not_serving("vLLM server is not running — start it before auto-tune")
    missing = [m for m in req["model_ids"] if m not in served]
    if missing:
        return {"ok": False, "error": f"vLLM does not serve {missing[0]}"}
    cur = _read_exec()
    refused = _v.edit_refusal(cur)
    if refused:
        return {"ok": False, "error": refused}
    head_tokens, args = _v.split_exec(cur["tokens"])
    with _ll._autotune_lock:
        if _ll._autotune_active or _ll._bench_active:
            return {"ok": False, "error": "Another benchmark or auto-tune is in progress"}
        _ll._autotune_cancel_event.clear()
        _ll._autotune_active = True
        _ll._autotune_quality = False
        _ll._autotune_run_id = uuid.uuid4().hex[:12]
        with _ll._autotune_cond:
            _ll._autotune_replay.start_run(_ll._autotune_run_id)
    global _autotune_thread
    _autotune_thread = threading.Thread(target=_autotune_run_all, args=(req, head_tokens, args), daemon=True)
    _autotune_thread.start()
    return {"ok": True, "run_id": _ll._autotune_run_id}


def shutdown_children() -> None:
    """Wait for a running vLLM autotune to finish its ExecStart rollback."""
    t = _autotune_thread
    if t is not None and t.is_alive():
        t.join(timeout=45)


def vllm_autotune_stream(authorization: Optional[str] = Header(default=None), token: Optional[str] = Query(default=None),
                         last_event_id: Optional[str] = Header(default=None, alias="Last-Event-ID")) -> StreamingResponse:
    _ctx().check_stream_auth(authorization, token, "/vllm/autotune/stream"); _v._vllm_check_enabled()
    return _shared.bench_replay_sse(_ll._autotune_replay, _ll._autotune_cond, lambda: _ll._autotune_active, last_event_id)


def vllm_autotune_cancel(authorization: Optional[str] = Header(default=None)) -> dict[str, Any]:
    _ctx().check_bearer(authorization); _v._vllm_check_enabled()
    return _ll._autotune_cancel_impl([])


_ROUTES: tuple = (
    ("GET",  "/vllm/bench/live/preflight", vllm_bench_live_preflight),
    ("GET",  "/vllm/run-conditions",       vllm_run_conditions),
    ("POST", "/vllm/bench/live/setup",     vllm_bench_live_setup),
    ("POST", "/vllm/bench/live/run",       vllm_bench_live_run),
    ("POST", "/vllm/bench/run",    vllm_bench_run),
    ("GET",  "/vllm/bench/stream", vllm_bench_stream),
    ("POST", "/vllm/bench/cancel", vllm_bench_cancel),
    ("GET",  "/vllm/autotune/preflight", vllm_autotune_preflight),
    ("POST", "/vllm/autotune/run",       vllm_autotune_run),
    ("GET",  "/vllm/autotune/stream",    vllm_autotune_stream),
    ("POST", "/vllm/autotune/cancel",    vllm_autotune_cancel),
    ("GET",  "/vllm/tools/state",  vllm_tools_state),
)


def set_context(ctx) -> None:
    """State lives in vllm.py and llama.py; kept for providers.configure_all symmetry."""
    return None


def register_routes(app) -> None:
    for method, path, handler in _ROUTES:
        app.add_api_route(path, handler, methods=[method])
