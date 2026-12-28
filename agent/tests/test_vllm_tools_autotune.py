"""#894 PR 2: vLLM autotune routes on llama's shared autotune state; the backend edits ExecStart,
restarts, reads the journal, waits for /v1/models and sticks through the shim; rollback unless applied."""
from __future__ import annotations

import re
import threading
from pathlib import Path

import pytest

from tests._vllm_tools_load import load

TOOLS_PY = Path(__file__).resolve().parents[1] / "providers" / "vllm_tools.py"
UNIT = "[Service]\nExecStart=/opt/vllm/venv/bin/vllm serve org/model-8b --host 127.0.0.1 --port 8000 --max-model-len 8192 --max-num-seqs 4\n"
UNIT_NO_LEN = "[Service]\nExecStart=/opt/vllm/venv/bin/vllm serve org/model-8b --host 127.0.0.1 --port 8000 --max-num-seqs 4\n"


@pytest.fixture(scope="module")
def mods():
    llama, vllm, tools, restore = load()
    yield llama, vllm, tools
    restore()


class _Cfg:
    VLLM_ENABLED = True; VLLM_API_URL = "http://localhost:8000"; VLLM_SYSTEMD_UNIT = "vllm.service"
    VLLM_BENCH_BIN = ""; AGENT_INSTALL_DIR = ""; SPEED_BENCH_PYTHON = ""; MANAGER_URL = "http://mgr:5000"


class _Sess:
    """GET fakes for /v1/models, /version, /metrics."""
    class _R:
        def __init__(self, ok, payload=None, text=""):
            self.ok, self._p, self.text = ok, payload, text
        def json(self):
            return self._p

    def get(self, url, timeout=None):
        if url.endswith("/v1/models"):
            return self._R(True, {"data": [{"id": "org/model-8b", "max_model_len": 8192}]})
        if url.endswith("/version"):
            return self._R(True, {"version": "0.30.0"})
        if url.endswith("/metrics"):
            return self._R(True, text="vllm:num_requests_running{model=\"m\"} 0\n")
        return self._R(False)


class _Ctx:
    def __init__(self, tmp):
        self.config = _Cfg(); self.config.AGENT_INSTALL_DIR = str(tmp); self.state = {"token": "tok", "agent_id": "a1"}
        self.posts = []
        outer = self

        class _Post:
            def post(self, url, json=None, timeout=None, headers=None):
                outer.posts.append({"url": url, "json": json})
        self.post_session = _Post()
    def check_bearer(self, a): return None
    def check_stream_auth(self, *a): return None


_DISK = {"text": UNIT}


@pytest.fixture
def ctx(mods, monkeypatch, tmp_path):
    llama, vllm, tools = mods
    c = _Ctx(tmp_path)
    for m in (llama, vllm): m.set_context(c)
    monkeypatch.setattr(llama, "_bench_active", False)
    monkeypatch.setattr(llama, "_autotune_active", False)
    monkeypatch.setattr(llama, "_autotune_quality", False)
    monkeypatch.setattr(llama, "_autotune_proc", None); monkeypatch.setattr(llama, "_autotune_pgid", None)
    monkeypatch.setattr(llama, "_autotune_aux_proc", None); monkeypatch.setattr(llama, "_autotune_aux_pgid", None)
    llama._autotune_cancel_event.clear()
    monkeypatch.setattr(vllm, "_get_session", _Sess)
    monkeypatch.setitem(_DISK, "text", UNIT)
    monkeypatch.setattr(vllm.Path, "read_text", lambda self, *a, **k: _DISK["text"])
    monkeypatch.setattr(vllm, "_SVCCONFIG_WRAPPER", str(tmp_path / "no-helper"))
    monkeypatch.setattr(vllm._shared, "wrapper_baked_unit_path", lambda w: "/etc/systemd/system/vllm.service")
    monkeypatch.setattr(vllm, "_unit_info", lambda unit: {"unit_path": "/etc/systemd/system/vllm.service", "drop_ins": [],
                                                          "load_state": "loaded", "unit_user": "me"})
    monkeypatch.setattr(llama, "_bench_live_runtime", lambda: {"python": "/p", "script": "/s", "script_status": "ok", "source": "x", "commit": "c"})
    monkeypatch.setattr(llama, "_ram_total_mb", lambda: 8192)
    monkeypatch.setattr(tools, "_unit_active", lambda: True)
    return c


def _fn_src(name: str) -> str:
    m = re.search(rf"^def {name}\(.*?(?=^def |^class |^# ──|^_ROUTES)", TOOLS_PY.read_text(), re.M | re.S)
    assert m, name
    return m.group(0)


# ── preflight / state ──

def test_preflight_reports_served_model_and_serve_flags(mods, ctx):
    tools = mods[2]
    p = tools.vllm_autotune_preflight()
    assert p["ok"] and p["provider"] == "vllm" and p["busy"] is False and p["unit_active"] is True
    assert p["server"]["up"] and p["models"] == [{"key": "org/model-8b", "loaded": True, "type": "llm"}]
    assert p["config"] == {"max_model_len": 8192, "max_num_seqs": 4}
    assert p["runtime"]["ok"] is True and p["drafts_for"] == {} and p["ram_total_mb"] == 8192


def test_tools_state_reports_the_shared_autotune_flag(mods, ctx, monkeypatch):
    llama, _vllm, tools = mods
    monkeypatch.setattr(llama, "_autotune_active", True)
    st = tools.vllm_tools_state()
    assert st == {"ok": True, "bench_active": False, "autotune_active": True, "quality_active": False}
    assert tools._busy() is True and tools.vllm_autotune_preflight()["busy"] is True


# ── run gating ──

def test_run_validates_and_refuses(mods, ctx, monkeypatch):
    llama, vllm, tools = mods
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        tools.vllm_autotune_run({"model_ids": [], "objective": "fit"})
    assert ei.value.status_code == 400
    assert "does not serve org/other" in tools.vllm_autotune_run({"model_ids": ["org/other"]})["error"]
    monkeypatch.setattr(vllm.Path, "read_text", lambda self, *a, **k: "[Service]\nnope\n")
    assert "ExecStart" in tools.vllm_autotune_run({"model_ids": ["org/model-8b"]})["error"]
    monkeypatch.setattr(vllm.Path, "read_text", lambda self, *a, **k: UNIT)
    monkeypatch.setattr(llama, "_bench_active", True)
    assert "in progress" in tools.vllm_autotune_run({"model_ids": ["org/model-8b"]})["error"]
    monkeypatch.setattr(llama, "_bench_active", False)
    monkeypatch.setattr(tools, "_served_ids", lambda: [])
    assert "not running" in tools.vllm_autotune_run({"model_ids": ["org/model-8b"]})["error"]
    assert "not running" in tools.vllm_autotune_run({"probe_len": 4096})["error"]


def test_run_starts_the_thread_with_execstart_and_the_validated_request(mods, ctx, monkeypatch):
    llama, _vllm, tools = mods
    seen = {}

    def fake_run_all(req, head, args):
        seen.update(req=req, head=head, args=args)
        with llama._autotune_lock:
            llama._autotune_active = False
    monkeypatch.setattr(tools, "_autotune_run_all", fake_run_all)
    out = tools.vllm_autotune_run({"model_ids": ["org/model-8b"], "objective": "serve"})
    assert out["ok"] and out["run_id"] == llama._autotune_run_id
    for _ in range(50):
        if seen: break
        threading.Event().wait(0.02)
    assert seen["head"] == ["/opt/vllm/venv/bin/vllm", "serve", "org/model-8b"]
    assert [a["flag"] for a in seen["args"]] == ["--host", "--port", "--max-model-len", "--max-num-seqs"]
    assert seen["req"]["objective"] == "serve" and seen["req"]["dims"]["seqs"]["candidates"] == [8, 16, 32]


def test_run_accepts_legacy_body(mods, ctx, monkeypatch):
    llama, _vllm, tools = mods
    seen = {}

    def fake_run_all(req, head, args):
        seen.update(req=req)
        with llama._autotune_lock:
            llama._autotune_active = False
    monkeypatch.setattr(tools, "_autotune_run_all", fake_run_all)
    assert tools.vllm_autotune_run({"probe_len": 2048, "concurrency": 2, "kv_fraction": 0.5, "report_only": True})["ok"]
    for _ in range(50):
        if seen: break
        threading.Event().wait(0.02)
    req = seen["req"]
    assert req["model_ids"] == ["org/model-8b"] and req["objective"] == "fit" and req["apply"] is False
    assert req["dims"]["context"] == {"on": True, "probe_len": 2048, "concurrency": 2.0, "kv_fraction": 0.5}
    assert not any(req["dims"][k]["on"] for k in ("seqs", "kvdtype", "spec", "prefix"))


def test_run_clears_a_stale_cancel_under_the_lock(mods, ctx, monkeypatch):
    llama, _vllm, tools = mods
    seen = {}

    def fake_run_all(req, head, args):
        seen["cancel"] = llama._autotune_cancel_event.is_set()
        with llama._autotune_lock:
            llama._autotune_active = False
    monkeypatch.setattr(tools, "_autotune_run_all", fake_run_all)
    llama._autotune_cancel_event.set()
    assert tools.vllm_autotune_run({"model_ids": ["org/model-8b"]})["ok"]
    tools._autotune_thread.join(2)
    assert seen == {"cancel": False}


def test_shutdown_waits_for_the_autotune_thread(mods, ctx, monkeypatch):
    llama, _vllm, tools = mods
    release = threading.Event()

    def fake_run_all(req, head, args):
        release.wait(5)
        with llama._autotune_lock:
            llama._autotune_active = False
    monkeypatch.setattr(tools, "_autotune_run_all", fake_run_all)
    assert tools.vllm_autotune_run({"model_ids": ["org/model-8b"]})["ok"]
    assert tools._autotune_thread.is_alive()
    release.set()
    tools.shutdown_children()
    assert not tools._autotune_thread.is_alive() and llama._autotune_active is False


def test_run_opens_the_replay_under_the_lock_before_the_thread():
    src = _fn_src("vllm_autotune_run")
    assert src.index("start_run(") < src.index("threading.Thread(")
    assert "_ll._autotune_lock" in src and "_at_job" not in TOOLS_PY.read_text()


def test_stream_and_cancel_use_the_shared_state(mods, ctx, monkeypatch):
    llama, _vllm, tools = mods
    seen = {}
    monkeypatch.setattr(tools._shared, "bench_replay_sse", lambda replay, cond, active, last: seen.update(replay=replay, cond=cond) or "sse")
    assert tools.vllm_autotune_stream(None, None, None) == "sse"
    assert seen["replay"] is llama._autotune_replay and seen["cond"] is llama._autotune_cond
    monkeypatch.setattr(llama, "_autotune_cancel_impl", lambda strays: {"ok": True, "strays": strays})
    assert tools.vllm_autotune_cancel() == {"ok": True, "strays": []}


# ── backend ──

_ARGS = [{"flag": "--host", "value": "127.0.0.1", "bool": False}, {"flag": "--max-model-len", "value": "8192", "bool": False}]


def _backend(tools, head_model="org/model-8b", args=None, **kw):
    head = ["/opt/vllm/venv/bin/vllm", "serve", head_model]
    args = _ARGS if args is None else args
    _DISK["text"] = "[Service]\nExecStart=" + tools._v._render_exec(tools._shared.build_svcconfig_tokens(head, args)) + "\n"
    return tools._VllmBackend("org/model-8b", "run1", "vllm.service", head, args, "http://127.0.0.1:1", 600, **kw)


def test_backend_current_reads_execstart(mods, ctx, monkeypatch):
    vllm, tools = mods[1], mods[2]
    be = _backend(tools)
    assert be.current() == {"loaded": True, "served": "org/model-8b", "config": {"max_model_len": 8192}, "max_ctx": None}
    assert be.drafts() == []
    assert _backend(tools, head_model="/srv/models/model-8b").current()["served"] == "org/model-8b"
    _head, no_len = vllm._parse_vllm_execstart(UNIT_NO_LEN)
    assert _backend(tools, args=no_len).current()["max_ctx"] == 8192
    _head, with_len = vllm._parse_vllm_execstart(UNIT)
    assert _backend(tools, args=with_len).current()["max_ctx"] is None
    monkeypatch.setattr(tools, "_served_ids", lambda: [])
    assert _backend(tools, head_model="/srv/models/model-8b").current()["served"] == "/srv/models/model-8b"


def test_backend_load_writes_args_restarts_and_sticks(mods, ctx, monkeypatch):
    llama, vllm, tools = mods
    writes, sticks = [], []
    monkeypatch.setattr(vllm, "_svcconfig_write", lambda head, args, restart=False, **kw: (writes.append((head, args, restart)) or {"ok": True}))
    monkeypatch.setattr(tools, "_at_restart_and_watch", lambda unit, timeout_s, step: {"outcome": "kv", "kv_tokens": 230528, "max_conc": 3.5})
    monkeypatch.setattr(tools, "_at_wait_ready", lambda timeout_s=60.0: {"id": "org/model-8b", "max_model_len": 4096})
    monkeypatch.setattr(tools._lt, "stick_run", lambda url, mid, rid, n, measure, label=None: (sticks.append((url, mid, rid, n, measure)) or {"ok": True, "decode_tps": 23.4, "seconds": 20.0}))
    be = _backend(tools)
    res = be.load({"max_model_len": 4096, "kv_cache_dtype": "fp8", "enable_prefix_caching": False}, {"concurrency": 2, "limit": 4})
    assert res["ok"] and res["ctx"] == 4096 and res["kv_tokens"] == 230528 and res["stick"]["decode_tps"] == 23.4
    assert isinstance(res["load_s"], float)
    head, args, restart = writes[0]
    assert head == ["/opt/vllm/venv/bin/vllm", "serve", "org/model-8b"] and restart is False
    assert {"flag": "--max-model-len", "value": "4096", "bool": False} in args
    assert {"flag": "--kv-cache-dtype", "value": "fp8", "bool": False} in args
    assert {"flag": "--no-enable-prefix-caching", "value": None, "bool": True} in args
    assert sticks == [("http://127.0.0.1:1", "org/model-8b", "run1", n, {"concurrency": 2, "limit": 4}) for n in (1, 2)]
    assert len(res["stick"]["passes"]) == 2
    lines = [r["event"]["text"] for r in llama._autotune_replay.records_after_seq(0) if r["event"].get("type") == "line"]
    assert any("[autotune] restart with" in t and "--kv-cache-dtype fp8" in t for t in lines)


def test_backend_load_reports_rejected_on_fatal_journal(mods, ctx, monkeypatch):
    _llama, vllm, tools = mods
    monkeypatch.setattr(vllm, "_svcconfig_write", lambda head, args, restart=False, **kw: {"ok": True})
    monkeypatch.setattr(tools, "_at_restart_and_watch", lambda unit, timeout_s, step: {"outcome": "fatal", "fatal_line": "ValueError: fp8 is not supported on CPU"})
    res = _backend(tools).load({"kv_cache_dtype": "fp8"}, None)
    assert res == {"ok": False, "rejected": True, "error": "ValueError: fp8 is not supported on CPU"}
    monkeypatch.setattr(tools, "_at_restart_and_watch", lambda unit, timeout_s, step: {"outcome": "timeout"})
    assert "no KV-capacity answer" in _backend(tools).load({}, None)["error"]
    monkeypatch.setattr(tools, "_at_restart_and_watch", lambda unit, timeout_s, step: {"outcome": "est_max", "est_max_len": 56736})
    res = _backend(tools).load({}, None)
    assert res["rejected"] and "56,736" in res["error"]
    monkeypatch.setattr(tools, "_at_restart_and_watch", lambda unit, timeout_s, step: {"outcome": "kv", "kv_tokens": 1})
    monkeypatch.setattr(tools, "_at_wait_ready", lambda timeout_s=60.0: None)
    res = _backend(tools).load({}, None)
    assert res["rejected"] and "/v1/models" in res["error"]
    monkeypatch.setattr(vllm, "_svcconfig_write", lambda head, args, restart=False, **kw: {"ok": False, "error": "sudo refused"})
    assert _backend(tools).load({}, None) == {"ok": False, "error": "sudo refused"}


def test_backend_load_cancelled(mods, ctx, monkeypatch):
    llama, vllm, tools = mods
    writes = []
    monkeypatch.setattr(vllm, "_svcconfig_write", lambda head, args, restart=False, **kw: (writes.append(1) or {"ok": True}))
    llama._autotune_cancel_event.set()
    assert _backend(tools).load({}, None) == {"ok": False, "error": "cancelled"} and writes == []
    llama._autotune_cancel_event.clear()
    monkeypatch.setattr(tools, "_at_restart_and_watch", lambda unit, timeout_s, step: {"outcome": "cancelled"})
    assert _backend(tools).load({}, None) == {"ok": False, "error": "cancelled"}


# ── run_all: rollback / applied / ledger ──

class _FakeShim:
    def __init__(self, upstream, native=None, label=""):
        self.url, self.stopped = "http://127.0.0.1:1", False
    def __enter__(self): return self
    def __exit__(self, *a): self.stopped = True


def _wire_run_all(mods, monkeypatch, done_doc):
    llama, vllm, tools = mods
    writes = []
    monkeypatch.setattr(tools._shim, "Shim", _FakeShim)
    monkeypatch.setattr(vllm, "_svcconfig_write", lambda head, args, restart=False, **kw: (writes.append((args, restart)) or {"ok": True}))
    monkeypatch.setattr(tools, "_at_restart_and_watch", lambda unit, timeout_s, step: {"outcome": "kv", "kv_tokens": 1})
    monkeypatch.setattr(tools, "_at_wait_ready", lambda timeout_s=60.0: {"id": "org/model-8b"})

    def fake_run_model(mid, req, backend, put, cancelled, env):
        put({"type": "line", "text": "tuning"})
        if done_doc.get("_load") is not None:
            backend.load(done_doc["_load"], None)
        if done_doc.get("_cancel"):
            llama._autotune_cancel_event.set()
        doc = dict(done_doc, model_id=mid, run_id=env["run_id"]); doc.pop("_cancel", None); doc.pop("_load", None)
        if callable(env.get("finish_conditions")):
            doc["conditions"] = env["finish_conditions"]()
        put(doc)
        return doc
    monkeypatch.setattr(tools._vat, "run_model", fake_run_model)
    monkeypatch.setattr(tools, "conditions_facts", lambda mid: {"model_id": mid, "backend": "vllm"})
    monkeypatch.setattr(tools.run_conditions, "samples", lambda: ({"temperature_c": 50.0}, None))
    llama._autotune_cancel_event.clear()
    with llama._autotune_lock:
        llama._autotune_active = True
        llama._autotune_run_id = "rid1"
        with llama._autotune_cond:
            llama._autotune_replay.start_run("rid1")
    req = tools._vat.validate_request({"model_ids": ["org/model-8b"]})
    head, orig = vllm.split_exec(vllm.read_exec("vllm.service")["tokens"])
    tools._autotune_run_all(req, head, orig)
    events = [r["event"] for r in llama._autotune_replay.records_after_seq(0)]
    return writes, events, orig


def test_run_all_restores_execstart_on_cancel(mods, ctx, monkeypatch):
    llama = mods[0]
    writes, events, orig = _wire_run_all(mods, monkeypatch, {"type": "model_done", "ok": False, "cancelled": True, "applied": False, "changes": [], "stages": [],
                                                              "_cancel": True, "_load": {"max_model_len": 4096}})
    assert len(writes) == 2 and writes[0][1] is False and writes[-1] == (orig, True)
    assert events[-1] == {"type": "done", "ok": False, "cancelled": True, "count": 1}
    assert llama._autotune_active is False and llama._autotune_cancel_event.is_set()
    assert any(e.get("type") == "line" and "restoring" in e.get("text", "") for e in events)


def test_run_all_keeps_an_applied_set_and_posts_the_ledger_row(mods, ctx, monkeypatch):
    writes, events, _orig = _wire_run_all(mods, monkeypatch, {"type": "model_done", "ok": True, "cancelled": False, "applied": True, "apply": True,
                                                              "changes": [{"key": "max_model_len", "recommended": "230400"}], "stages": [],
                                                              "after": {"ctx": 230400, "decode_tps": 20.0}, "kv_tokens": 230528, "verify": {"ok": True}})
    assert writes == []
    assert events[-1] == {"type": "done", "ok": True, "cancelled": False, "count": 1}
    body = ctx.posts[0]["json"]
    assert body["tool"] == "autotune" and body["provider"] == "vllm" and body["run_id"] == "rid1" and body["model_id"] == "org/model-8b"
    assert body["conditions"]["captured_end"] and body["conditions"]["model"]["id"] == "org/model-8b"
    assert body["applied"] is True and body["kv_tokens"] == 230528 and body["max_model_len"] == 230400 and body["switches"] == {"max_model_len": "230400"}


def test_run_all_restores_after_a_normal_run(mods, ctx, monkeypatch):
    writes, events, orig = _wire_run_all(mods, monkeypatch, {"type": "model_done", "ok": True, "cancelled": False, "applied": False, "changes": [], "stages": [],
                                                              "_load": {"max_model_len": 4096}})
    assert len(writes) == 2 and writes[-1] == (orig, True) and events[-1]["ok"] is True


def test_run_all_skips_the_restore_when_the_unit_holds_the_original_flags(mods, ctx, monkeypatch):
    writes, events, orig = _wire_run_all(mods, monkeypatch, {"type": "model_done", "ok": True, "cancelled": False, "applied": False, "changes": [], "stages": [],
                                                              "_load": {"max_model_len": 8192}})
    assert writes == [(orig, False)] and events[-1]["ok"] is True
    assert not any(e.get("type") == "line" and "restoring" in e.get("text", "") for e in events)


def test_restore_and_restart_use_the_long_restart_timeout(mods, ctx, monkeypatch):
    llama, vllm, tools = mods
    seen = {}
    monkeypatch.setattr(vllm, "_svcconfig_write", lambda head, args, restart=False, **kw: (seen.update(restart=restart, **kw) or {"ok": True}))
    tools._restore(["/opt/vllm/venv/bin/vllm", "serve", "org/model-8b"], [])
    assert seen == {"restart": True, "restart_timeout": tools.RESTART_TIMEOUT_S} and tools.RESTART_TIMEOUT_S >= 180
    calls = []
    monkeypatch.setattr(vllm, "_vllm_systemctl", lambda action, timeout=30: (calls.append((action, timeout)) or {"ok": False, "error": "x"}))
    monkeypatch.setattr(tools, "_at_watch_journal", lambda *a, **k: {"outcome": "timeout"})
    tools._at_restart_and_watch("vllm.service", 5, "load")
    assert calls == [("restart", tools.RESTART_TIMEOUT_S)]


# ── #1143: estimate carried to the engine; typed rollback compare ──

def test_backend_load_carries_the_estimated_maximum(mods, ctx, monkeypatch):
    _llama, vllm, tools = mods
    monkeypatch.setattr(vllm, "_svcconfig_write", lambda head, args, restart=False, **kw: {"ok": True})
    monkeypatch.setattr(tools, "_at_restart_and_watch", lambda unit, timeout_s, step: {"outcome": "est_max", "est_max_len": 56736})
    res = _backend(tools).load({}, None)
    assert res["rejected"] and res["est_max_len"] == 56736


def test_backend_load_is_clean_when_only_the_spelling_differs(mods, ctx, monkeypatch):
    _llama, vllm, tools = mods
    monkeypatch.setattr(vllm, "_svcconfig_write", lambda head, args, restart=False, **kw: {"ok": True})
    monkeypatch.setattr(tools, "_at_restart_and_watch", lambda unit, timeout_s, step: {"outcome": "kv", "kv_tokens": 1})
    monkeypatch.setattr(tools, "_at_wait_ready", lambda timeout_s=60.0: {"id": "org/model-8b"})
    be = _backend(tools, args=[{"flag": "--max-model-len", "value": "8k", "bool": False}])
    be.load({"max_model_len": 8192}, None)
    assert be.dirty is False
    be.load({"max_model_len": 4096}, None)
    assert be.dirty is True


# ── #1421: the whole start command is kept and restored ──

PY_UNIT = "[Service]\nExecStart=/opt/v/bin/python -m vllm serve --max-num-seqs 4 org/model-8b --lora-modules a=/x b=/y\n"


def test_run_refuses_a_start_command_it_cannot_edit(mods, ctx, monkeypatch):
    llama, vllm, tools = mods
    monkeypatch.setattr(vllm.Path, "read_text", lambda self, *a, **k: "[Service]\nExecStart=-/opt/v/bin/vllm serve org/model-8b\n")
    monkeypatch.setattr(tools, "_autotune_run_all", lambda *a: pytest.fail("must not start"))
    out = tools.vllm_autotune_run({"model_ids": ["org/model-8b"]})
    assert out["ok"] is False and out["error"].endswith("Edit the service file by hand.")
    assert llama._autotune_active is False


def test_load_keeps_every_token_and_restore_writes_the_original(mods, ctx, monkeypatch):
    _llama, vllm, tools = mods
    monkeypatch.setattr(vllm.Path, "read_text", lambda self, *a, **k: PY_UNIT)
    written = []
    monkeypatch.setattr(vllm._shared, "svcconfig_apply", lambda w, path, tokens, **kw: written.append(tokens) or {"ok": True})
    monkeypatch.setattr(tools, "_at_restart_and_watch", lambda unit, timeout_s, step: {"outcome": "cancelled"})
    tokens = vllm.read_exec("vllm.service")["tokens"]
    head, args = vllm.split_exec(tokens)
    be = tools._VllmBackend("org/model-8b", "run1", "vllm.service", head, args, "http://127.0.0.1:1", 600)
    be.load({"max_num_seqs": 8}, None)
    assert written[0] == ["/opt/v/bin/python", "-m", "vllm", "serve", "--max-num-seqs", "8", "org/model-8b",
                          "--lora-modules", "a=/x", "b=/y"]
    tools._restore(head, args)
    assert written[1] == tokens == PY_UNIT.split("ExecStart=")[1].split()


def test_head_model_is_the_positional_after_serve(mods):
    tools = mods[2]
    assert tools._head_model(["/v/vllm", "serve", "org/m"]) == "org/m"
    assert tools._head_model(["/v/python", "-m", "vllm", "serve", "org/m"]) == "org/m"
    assert tools._head_model(["/v/python", "-m", "vllm.entrypoints.openai.api_server"]) is None


def test_unit_cmdline_shows_every_token(mods, ctx, monkeypatch):
    _llama, vllm, tools = mods
    monkeypatch.setattr(vllm.Path, "read_text", lambda self, *a, **k: PY_UNIT)
    assert tools._unit_cmdline() == PY_UNIT.split("ExecStart=")[1].strip()
    assert tools._arg_value(tools._unit_args(), "--max-num-seqs") == "4"


def test_dirty_compares_the_exact_tokens(mods, ctx, monkeypatch):
    _llama, vllm, tools = mods
    monkeypatch.setattr(vllm, "_svcconfig_write", lambda head, args, restart=False, **kw: {"ok": True})
    monkeypatch.setattr(tools, "_at_restart_and_watch", lambda unit, timeout_s, step: {"outcome": "timeout"})
    a, b = {"flag": "--host", "value": "h", "bool": False}, {"flag": "--max-num-seqs", "value": "4", "bool": False}
    be = _backend(tools, args=[a, b])
    be.load({"max_num_seqs": 4}, None)
    assert be.dirty is False
    monkeypatch.setattr(tools._vat, "args_with_config", lambda args, config: [b, a])
    be.load({}, None)
    assert be.dirty is True


def test_load_refuses_a_removal_that_moves_a_bare_row(mods, ctx, monkeypatch):
    _llama, vllm, tools = mods
    monkeypatch.setattr(vllm, "_svcconfig_write", lambda *a, **k: pytest.fail("must not write"))
    _head, args = vllm.split_exec("vllm serve --lora-modules a=/x --max-num-seqs 4 org/m".split())
    res = _backend(tools, args=args).load({"max_num_seqs": None}, None)
    assert res["ok"] is False and res["rejected"] is True and "org/m" in res["error"]


@pytest.mark.parametrize("load,ours,outcome", [
    ({"max_model_len": 4096}, True, "removed+restart"), ({"max_model_len": 8192}, True, "removed"),
    ({"max_model_len": 4096}, False, "rewritten"), ({"max_model_len": 8192}, False, "kept"), (None, True, "kept")])
def test_run_all_removes_only_the_dropin_it_wrote(mods, ctx, monkeypatch, load, ours, outcome):
    _llama, vllm, tools = mods
    removed, restarts, checked = [], [], []
    monkeypatch.setattr(vllm, "no_agent_dropin", lambda unit: True)
    monkeypatch.setattr(vllm, "agent_dropin_is", lambda unit, tokens: checked.append(tokens) or ours, raising=False)
    monkeypatch.setattr(vllm, "remove_agent_dropin", lambda unit: removed.append(unit) or True)
    monkeypatch.setattr(vllm, "_vllm_systemctl", lambda action, timeout=30: restarts.append((action, timeout)) or {"ok": True})
    writes, _events, orig = _wire_run_all(mods, monkeypatch, {"type": "model_done", "ok": True, "cancelled": False, "applied": False,
                                                              "changes": [], "stages": [], "_load": load})
    assert removed == (["vllm.service"] if outcome.startswith("removed") else [])
    assert restarts == ([("restart", tools.RESTART_TIMEOUT_S)] if outcome == "removed+restart" else [])
    assert (writes[-1:] == [(orig, True)]) is (outcome == "rewritten")
    assert checked == ([UNIT.replace("8192", str(load["max_model_len"])).split("ExecStart=")[1].split()] if load else [])


def test_a_failed_write_that_reached_the_dropin_is_still_restored(mods, ctx, monkeypatch):
    _llama, vllm, tools = mods
    monkeypatch.setattr(vllm, "_svcconfig_write", lambda *a, **k: {"ok": False, "error": "daemon-reload failed"})
    for reached in (True, False):
        monkeypatch.setattr(vllm, "agent_dropin_is", lambda unit, tokens: reached, raising=False)
        be = _backend(tools)
        assert be.load({"max_model_len": 4096}, None)["ok"] is False
        assert be.dirty is reached and bool(be.wrote) is reached


def test_run_all_keeps_the_dropin_of_an_applied_set(mods, ctx, monkeypatch):
    monkeypatch.setattr(mods[1], "no_agent_dropin", lambda unit: True, raising=False)
    monkeypatch.setattr(mods[1], "remove_agent_dropin", lambda unit: pytest.fail("must stay"), raising=False)
    _wire_run_all(mods, monkeypatch, {"type": "model_done", "ok": True, "cancelled": False, "applied": True, "changes": [],
                                      "stages": [], "_load": {"max_model_len": 4096}})


def test_restore_writes_the_original_when_the_dropin_stays(mods, ctx, monkeypatch):
    _llama, vllm, tools = mods
    writes = []
    monkeypatch.setattr(vllm, "agent_dropin_is", lambda unit, tokens: True, raising=False)
    monkeypatch.setattr(vllm, "remove_agent_dropin", lambda unit: False)
    monkeypatch.setattr(vllm, "_svcconfig_write", lambda head, args, restart=False, **kw: writes.append((head, args, restart)) or {"ok": True})
    tools._restore(["/v/vllm", "serve", "m"], [], ["/v/vllm", "serve", "m", "--x"])
    assert writes == [(["/v/vllm", "serve", "m"], [], True)]


def test_load_refuses_a_spelling_that_would_win(mods, ctx, monkeypatch):
    _llama, vllm, tools = mods
    monkeypatch.setattr(vllm, "_svcconfig_write", lambda *a, **k: pytest.fail("must not write"))
    _head, args = vllm.split_exec("vllm serve org/m --max-model-l 8192".split())
    res = _backend(tools, args=args).load({"max_model_len": 4096}, None)
    assert res["ok"] is False and res["rejected"] is True and "--max-model-l" in res["error"]


@pytest.mark.parametrize("after,dirty", [
    (UNIT, False), (UNIT.replace("8192", "4096"), True), (UNIT.replace("/opt", "-/opt").replace("8192", "4096"), True),
    ("[Service]\n", True), (None, True)])
def test_a_failed_write_is_dirty_when_the_start_command_changed(mods, ctx, monkeypatch, after, dirty):
    _llama, vllm, tools = mods
    now = {"text": UNIT}

    def read(self, *a, **k):
        if now["text"] is None:
            raise PermissionError("no")
        return now["text"]

    def write(*a, **k):
        now["text"] = after
        return {"ok": False, "error": "daemon-reload failed"}
    monkeypatch.setattr(vllm.Path, "read_text", read)
    monkeypatch.setattr(vllm, "_svcconfig_write", write)
    be = _backend(tools, args=vllm.split_exec(vllm.read_exec("vllm.service")["tokens"])[1])
    assert be.load({"max_model_len": 4096}, None) == {"ok": False, "error": "daemon-reload failed"}
    assert be.dirty is dirty


def test_an_unchanged_failed_write_keeps_an_earlier_dirty_mark(mods, ctx, monkeypatch):
    _llama, vllm, tools = mods
    monkeypatch.setattr(vllm, "_svcconfig_write", lambda *a, **k: {"ok": False, "error": "refused"})
    be = _backend(tools)
    be.dirty = True
    be.load({"max_model_len": 4096}, None)
    assert be.dirty is True


def test_run_all_restores_after_a_failed_write_that_changed_the_file(mods, ctx, monkeypatch):
    _llama, vllm, tools = mods
    restored, now = [], {"text": UNIT}
    monkeypatch.setattr(tools, "_restore", lambda head, args, added=None: restored.append((args, added)))
    monkeypatch.setattr(vllm.Path, "read_text", lambda self, *a, **k: now["text"])
    real_load = tools._VllmBackend.load

    def load(self, config, measure):
        def write(*a, **k):
            now["text"] = UNIT.replace("8192", "4096")
            return {"ok": False, "error": "daemon-reload failed"}
        monkeypatch.setattr(vllm, "_svcconfig_write", write)
        return real_load(self, config, measure)
    monkeypatch.setattr(tools._VllmBackend, "load", load)
    _writes, _events, orig = _wire_run_all(mods, monkeypatch, {"type": "model_done", "ok": False, "cancelled": False, "applied": False,
                                                               "changes": [], "stages": [], "_load": {"max_model_len": 4096}})
    assert restored == [(orig, None)]


@pytest.mark.parametrize("restore_ok", [True, False])
def test_run_all_writes_the_original_when_removing_the_dropin_fails(mods, ctx, monkeypatch, tmp_path, restore_ok):
    _llama, vllm, tools = mods
    dropin = tmp_path / "etc" / "vllm.service.d" / "50-llm-systems-agent.conf"
    backup = dropin.with_name(dropin.name + ".llmsys-bak")
    dropin.parent.mkdir(parents=True)
    monkeypatch.setattr(vllm, "_UNIT_ETC", str(tmp_path / "etc"))
    monkeypatch.setattr(vllm, "_unit_info", lambda unit: {"unit_path": "/usr/lib/systemd/system/vllm.service", "load_state": "loaded"})

    def read(self, *a, **k):
        if tmp_path not in self.parents:
            return UNIT
        with open(self) as f:
            return f.read()
    monkeypatch.setattr(vllm.Path, "read_text", read)
    calls = []

    def write(head, args, restart=False, **kw):
        calls.append((args, restart))
        if restart and not restore_ok:
            return {"ok": False, "error": "daemon-reload failed"}
        if dropin.exists():
            dropin.replace(backup)
        dropin.write_text(vllm._dropin_text(vllm._shared.build_svcconfig_tokens(head, args)))
        return {"ok": True}

    def op(wrapper, name, unit, **kw):
        calls.append(name)
        backup.replace(dropin)
        return {"ok": False, "error": "daemon-reload failed"}
    monkeypatch.setattr(vllm._shared, "svcconfig_op", op)
    real_load = tools._VllmBackend.load

    def load(self, config, measure):
        monkeypatch.setattr(vllm, "_svcconfig_write", write)
        real_load(self, {"max_model_len": 4096}, measure)
        return real_load(self, config, measure)
    monkeypatch.setattr(tools._VllmBackend, "load", load)
    _w, events, orig = _wire_run_all(mods, monkeypatch, {"type": "model_done", "ok": True, "cancelled": False, "applied": False,
                                                         "changes": [], "stages": [], "_load": {"max_model_len": 8192}})
    assert [c if c == "restore" else c[1] for c in calls] == [False, False, "restore", True] and calls[-1] == (orig, True)
    assert ("8192" in dropin.read_text()) is restore_ok
    assert [e["error"] for e in events if e.get("type") == "rollback_failed"] == ([] if restore_ok else ["daemon-reload failed"])


# ── an edit saved during the run is kept ──

class _Disk:
    """A service on disk, in /etc or as a vendor unit with a drop-in, and the root helper that edits it."""

    def __init__(self, vllm, monkeypatch, root, vendor):
        self.vllm, self.vendor, self.fail, self.calls = vllm, vendor, False, []
        self.unit = root / ("lib" if vendor else "etc") / "vllm.service"
        self.dropin = root / "etc" / "vllm.service.d" / "50-llm-systems-agent.conf"
        self.unit.parent.mkdir()
        self.unit.write_text(UNIT)
        self.dropin.parent.mkdir(parents=True)

        def read(path, *a, **k):
            if root not in path.parents:
                return ""
            with open(path) as f:
                return f.read()
        monkeypatch.setattr(vllm.Path, "read_text", read)
        monkeypatch.setattr(vllm, "_UNIT_ETC", str(root / "etc"))
        monkeypatch.setattr(vllm, "_unit_info", lambda unit: {
            "unit_path": str(self.unit), "drop_ins": [str(self.dropin)] if self.dropin.exists() else [], "load_state": "loaded"})
        monkeypatch.setattr(vllm._shared, "svcconfig_op", self.op)
        monkeypatch.setattr(vllm, "_vllm_systemctl", lambda action, timeout=30: self.calls.append(action) or {"ok": True})

    def save(self, tokens):
        if self.vendor:
            self.dropin.write_text(self.vllm._dropin_text(tokens))
        else:
            self.unit.write_text("[Service]\nExecStart=" + self.vllm._render_exec(tokens) + "\n")

    def write(self, head, args, restart=False, **kw):
        self.calls.append("write+restart" if restart else "write")
        self.save(self.vllm._shared.build_svcconfig_tokens(head, args))
        return {"ok": False, "error": "daemon-reload failed"} if self.fail and not restart else {"ok": True}

    def op(self, wrapper, name, unit, **kw):
        self.calls.append(name)
        self.dropin.unlink()
        return {"ok": True}

    def tokens(self):
        return self.vllm.read_exec("vllm.service")["tokens"]


ORIG = UNIT.split("ExecStart=")[1].split()
EDIT = [*ORIG, "--seed", "7"]


@pytest.fixture(params=[False, True], ids=["etc", "vendor"])
def disk(request, mods, ctx, monkeypatch, tmp_path):
    return _Disk(mods[1], monkeypatch, tmp_path, request.param)


def _run_steps(mods, monkeypatch, disk, step, models=1, req=None, real_engine=False, applied=False):
    """Runs auto-tune with step(backend) as each model's work; returns the run's events."""
    llama, vllm, tools = mods
    engine = tools._vat.run_model
    _wire_run_all(mods, monkeypatch, {"type": "model_done", "ok": True, "cancelled": False, "applied": False, "changes": [], "stages": []})
    disk.calls.clear()
    monkeypatch.setattr(vllm, "_svcconfig_write", disk.write)

    def run_model(mid, req, backend, put, cancelled, env):
        try:
            ok, why = step(backend) is not False, None
        except RuntimeError as e:
            ok, why = False, str(e)
        doc = {"type": "model_done", "model_id": mid, "ok": ok, "applied": applied, "changes": [], "stages": [], "stop_reason": why}
        put(doc)
        return doc
    monkeypatch.setattr(tools._vat, "run_model", engine if real_engine else run_model)
    with llama._autotune_cond:
        llama._autotune_replay.start_run("rid1")
    req = tools._vat.validate_request(req or {"model_ids": ["org/model-8b"] * models})
    req["model_ids"] = ["org/model-8b"] * models
    head, args = vllm.split_exec(ORIG)
    tools._autotune_run_all(req, head, args)
    return [r["event"] for r in llama._autotune_replay.records_after_seq(0)]


RESTART_HINT = "Restart the vLLM server to use it."


def _kept_lines(events):
    return [e["text"] for e in events if e.get("type") == "line" and "changed during the run" in e.get("text", "")]


@pytest.mark.parametrize("last", [4096, 8192])
def test_an_edit_after_the_last_write_is_kept(mods, ctx, monkeypatch, disk, last):
    def step(backend):
        backend.load({"max_model_len": last}, None)
        disk.save(EDIT)
    events = _run_steps(mods, monkeypatch, disk, step)
    assert disk.tokens() == EDIT and disk.calls == ["write"]
    if last == 4096 or disk.vendor:
        assert len(_kept_lines(events)) == 1 and "not restored" in _kept_lines(events)[0]
        assert _kept_lines(events)[0].endswith(RESTART_HINT)
    assert not any(e.get("type") == "rollback_failed" for e in events)
    assert not any("restoring" in e.get("text", "") for e in events)
    assert events[-1]["type"] == "done" and events[-1]["ok"] is True


def test_an_edit_between_two_candidates_ends_the_run(mods, ctx, monkeypatch, disk):
    seen = []

    def step(backend):
        seen.append(backend)
        backend.load({"max_model_len": 4096}, None)
        disk.save(EDIT)
        backend.load({"max_model_len": 2048}, None)
    events = _run_steps(mods, monkeypatch, disk, step, models=2)
    assert disk.tokens() == EDIT and disk.calls == ["write"] and len(seen) == 1
    assert events[-1]["ok"] is False and "changed during the run" in events[-1]["error"]
    assert events[-1]["error"].endswith(RESTART_HINT) and _kept_lines(events)[0].endswith(RESTART_HINT)
    assert len(_kept_lines(events)) == 1 and not any(e.get("type") == "rollback_failed" for e in events)


def test_an_edit_before_the_first_write_ends_the_run(mods, ctx, monkeypatch, disk):
    def step(backend):
        disk.save(EDIT)
        backend.load({"max_model_len": 2048}, None)
    events = _run_steps(mods, monkeypatch, disk, step)
    assert disk.tokens() == EDIT and disk.calls == [] and "changed during the run" in events[-1]["error"]


@pytest.mark.parametrize("mode", ["tune", "verify"])
def test_the_real_engine_stops_at_an_edit(mods, ctx, monkeypatch, disk, mode):
    tools = mods[2]
    tries = []

    def watch(unit, timeout_s, step):
        tries.append(disk.tokens())
        if mode == "tune":
            disk.save(EDIT)
        return {"outcome": "kv", "kv_tokens": 230528}
    req = {"model_ids": ["org/model-8b"], "mode": mode, "apply": True}
    if mode == "verify":
        monkeypatch.setattr(tools._VllmBackend, "current", lambda self: disk.save(EDIT) or {"config": {}})
    monkeypatch.setattr(tools._lt, "stick_run", lambda *a, **k: {"ok": True, "decode_tps": 20.0, "seconds": 1.0})
    # _wire_run_all installs its own watcher; this one replaces it for the real engine.
    real_open = tools._open_shim
    monkeypatch.setattr(tools, "_open_shim", lambda url: monkeypatch.setattr(tools, "_at_restart_and_watch", watch) or real_open(url))
    if mode == "verify":
        monkeypatch.setattr(tools, "_served_ids", lambda: ["org/model-8b"])
    events = _run_steps(mods, monkeypatch, disk, None, req=req, real_engine=True)
    assert disk.tokens() == EDIT and len(tries) == (1 if mode == "tune" else 0)
    assert disk.calls == ["write"] * len(tries)
    assert events[-1]["type"] == "done" and events[-1]["ok"] is False and "changed during the run" in events[-1]["error"]


def test_without_an_edit_the_original_comes_back(mods, ctx, monkeypatch, disk):
    def step(backend):
        backend.load({"max_model_len": 4096}, None)
        backend.load({"max_model_len": 2048}, None)
    events = _run_steps(mods, monkeypatch, disk, step, models=2)
    assert disk.tokens() == ORIG and _kept_lines(events) == [] and events[-1]["ok"] is True
    assert disk.calls == ["write"] * 4 + (["restore", "restart"] if disk.vendor else ["write+restart"])
    assert disk.dropin.exists() is False


def test_what_a_failed_write_left_is_still_restored(mods, ctx, monkeypatch, disk):
    def step(backend):
        backend.load({"max_model_len": 4096}, None)
        disk.fail = True
        assert backend.load({"max_model_len": 2048}, None)["error"] == "daemon-reload failed"
        disk.fail = False
    events = _run_steps(mods, monkeypatch, disk, step, models=2)
    assert disk.tokens() == ORIG and _kept_lines(events) == [] and events[-1]["ok"] is True


def test_an_unreadable_command_is_restored(mods, ctx, monkeypatch, disk):
    def step(backend):
        backend.load({"max_model_len": 4096}, None)
        (disk.dropin if disk.vendor else disk.unit).write_text('[Service]\nExecStart=/x "\n')
    events = _run_steps(mods, monkeypatch, disk, step)
    assert disk.tokens() == ORIG and _kept_lines(events) == [] and disk.calls[-1] == "write+restart"


def test_a_crash_in_the_engine_still_restores(mods, ctx, monkeypatch, disk):
    def step(backend):
        backend.load({"max_model_len": 4096}, None)
        raise KeyError("boom")
    events = _run_steps(mods, monkeypatch, disk, step)
    assert disk.tokens() == ORIG and events[-1]["ok"] is False


def test_a_failed_write_that_could_not_be_read_back_is_restored(mods, ctx, monkeypatch, disk):
    vllm = mods[1]
    real_read, broken = vllm.read_exec, []
    monkeypatch.setattr(vllm, "read_exec", lambda unit: {"ok": False, "tokens": []} if broken and broken.pop() else real_read(unit))
    monkeypatch.setattr(vllm, "agent_dropin_is", lambda unit, tokens: False)
    real_write = _Disk.write.__get__(disk)

    def write(head, args, restart=False, **kw):
        broken.append(not restart)
        disk.fail = True
        return real_write(head, args, restart)
    monkeypatch.setattr(disk, "write", write)
    events = _run_steps(mods, monkeypatch, disk, lambda backend: backend.load({"max_model_len": 4096}, None))
    assert disk.tokens() == ORIG and _kept_lines(events) == []


@pytest.mark.parametrize("after,reported", [("edit", True), ("original", True), ("same", False), ("unreadable", False)])
def test_an_edit_after_an_applied_set_is_reported(mods, ctx, monkeypatch, disk, after, reported):
    def step(backend):
        backend.load({"max_model_len": 4096}, None)
        if after == "unreadable":
            (disk.dropin if disk.vendor else disk.unit).write_text('[Service]\nExecStart=/x "\n')
        elif after != "same":
            disk.save(EDIT if after == "edit" else ORIG)
    events = _run_steps(mods, monkeypatch, disk, step, applied=True)
    lines = [e["text"] for e in events if "after the tuned settings were applied" in e.get("text", "")]
    assert len(lines) == reported and all("was kept" in t for t in lines)
    assert disk.calls == ["write"] and _kept_lines(events) == []
    assert [e["applied"] for e in events if e.get("type") == "model_done"] == [True] and events[-1]["ok"] is True


# ── other edits of the service during the run ──

def _read(path, *_a, **_k):
    with open(path) as f:
        return f.read()


class _Files:
    """The unit file, a drop-in, the agent's drop-in and an EnvironmentFile, as systemd reports them."""

    def __init__(self, vllm, monkeypatch, root):
        self.unit, self.other, self.own, self.env = (root / n for n in ("vllm.service", "10-x.conf", "50-llm-systems-agent.conf", "env"))
        self.unit.write_text(f"[Service]\nEnvironmentFile=-{self.env}\nExecStart=/opt/v/bin/vllm serve org/m\nLimitNOFILE=1\n")
        self.other.write_text("[Service]\nNice=1\n")
        self.env.write_text("HF_TOKEN=secret-1\n")
        self.info = {"unit_path": str(self.unit), "drop_ins": [str(self.other)], "load_state": "loaded",
                     "environment": {"HF_TOKEN": "secret-1"}}
        monkeypatch.setattr(vllm.Path, "read_text", _read)
        monkeypatch.setattr(vllm, "_agent_dropin", lambda unit: str(self.own))
        monkeypatch.setattr(vllm, "_unit_info", lambda unit: dict(self.info))


def _unread(path):
    path.unlink()


SERVICE_EDITS = {
    "nothing": (lambda f: None, False),
    "start command": (lambda f: f.unit.write_text(f.unit.read_text().replace("org/m", "org/n --seed 7")), False),
    "comment": (lambda f: f.unit.write_text("# note\n" + f.unit.read_text()), False),
    "agent drop-in": (lambda f: (f.own.write_text("[Service]\nExecStart=\n"), f.info["drop_ins"].append(str(f.own))), False),
    "unit setting": (lambda f: f.unit.write_text(f.unit.read_text().replace("LimitNOFILE=1", "LimitNOFILE=2")), True),
    "drop-in setting": (lambda f: f.other.write_text("[Service]\nNice=2\n"), True),
    "drop-in removed": (lambda f: f.info.update(drop_ins=[]), True),
    "drop-in added": (lambda f: (f.own.with_name("20-y.conf").write_text("[Service]\nNice=3\n"),
                                 f.info["drop_ins"].append(str(f.own.with_name("20-y.conf")))), True),
    "environment": (lambda f: f.info.update(environment={"HF_TOKEN": "secret-2"}), True),
    "unreadable unit": (lambda f: _unread(f.unit), False),
    "environment file gone": (lambda f: (f.env.unlink(), f.info.update(environment={})), True),
    "systemctl failure": (lambda f: f.info.update(unit_path="", drop_ins=[], environment={}, load_state=""), False),
}


@pytest.mark.parametrize("edit", SERVICE_EDITS)
def test_which_edits_count_as_a_changed_service(mods, ctx, monkeypatch, tmp_path, edit):
    vllm = mods[1]
    files = _Files(vllm, monkeypatch, tmp_path)
    before = vllm.service_snapshot("vllm.service")
    assert "secret-1" not in repr(before)
    change, counts = SERVICE_EDITS[edit]
    change(files)
    assert vllm.service_changed(before, "vllm.service") is counts


@pytest.mark.parametrize("at_start,now,counts", [
    ("missing", "there", True), ("there", "missing", True), ("missing", "missing", False), ("there", "there", False),
    ("unreadable", "there", False), ("there", "unreadable", False), ("unreadable", "missing", False), ("missing", "unreadable", False)])
def test_an_environment_file_that_appears_or_goes(mods, ctx, monkeypatch, tmp_path, at_start, now, counts):
    vllm = mods[1]
    files = _Files(vllm, monkeypatch, tmp_path)
    readable = [True]
    monkeypatch.setattr(vllm.os, "access", lambda *_a, **_k: readable[0])

    def put(state):
        files.env.unlink(missing_ok=True)
        if state != "missing":
            files.env.write_text("A=1\n")
        readable[0] = state != "unreadable"
        files.info["environment"] = {"A": "1"} if state == "there" else {}
    put(at_start)
    before = vllm.service_snapshot("vllm.service")
    put(now)
    assert vllm.service_changed(before, "vllm.service") is counts


def test_a_new_empty_environment_file_counts(mods, ctx, monkeypatch, tmp_path):
    vllm = mods[1]
    files = _Files(vllm, monkeypatch, tmp_path)
    files.env.unlink()
    before = vllm.service_snapshot("vllm.service")
    files.env.write_text("")
    assert vllm.service_changed(before, "vllm.service") is True


def test_an_unreadable_start_never_counts_as_a_change(mods, ctx, monkeypatch, tmp_path):
    vllm = mods[1]
    files = _Files(vllm, monkeypatch, tmp_path)
    text = files.unit.read_text()
    files.unit.unlink()
    before = vllm.service_snapshot("vllm.service")
    files.unit.write_text(text)
    assert vllm.service_changed(before, "vllm.service") is False
    files.info["unit_path"] = ""
    assert vllm.service_snapshot("vllm.service") is None and vllm.service_changed(None, "vllm.service") is False


def test_another_edit_ends_the_run_and_the_start_command_comes_back(mods, ctx, monkeypatch, disk):
    vllm = mods[1]
    info, extra = vllm._unit_info, {"environment": {"HF_TOKEN": "secret-1"}}
    monkeypatch.setattr(vllm, "_unit_info", lambda unit: {**info(unit), **extra})
    seen = []

    def step(backend):
        seen.append(backend)
        backend.load({"max_model_len": 4096}, None)
        extra["environment"] = {"HF_TOKEN": "secret-2"}
        backend.load({"max_model_len": 2048}, None)
    events = _run_steps(mods, monkeypatch, disk, step, models=2)
    assert len(seen) == 1 and disk.tokens() == ORIG and disk.calls[-1] in ("restart", "write+restart")
    assert events[-1]["ok"] is False
    assert events[-1]["error"] == "The vLLM service was changed during the run. The change was kept and auto-tune stopped."
    assert [e["stop_reason"] for e in events if e.get("type") == "model_done"] == [events[-1]["error"]]
    assert "secret" not in repr(events) and _kept_lines(events) == []
    assert any("restoring" in e.get("text", "") for e in events)


@pytest.mark.parametrize("models", [1, 2], ids=["before the first write", "after an earlier model"])
def test_the_restart_hint_shows_only_when_no_restart_follows(mods, ctx, monkeypatch, disk, models):
    vllm = mods[1]
    info, extra, seen = vllm._unit_info, {"environment": {}}, []
    monkeypatch.setattr(vllm, "_unit_info", lambda unit: {**info(unit), **extra})

    def step(backend):
        seen.append(backend)
        if len(seen) < models:
            backend.load({"max_model_len": 4096}, None)
            return
        extra["environment"] = {"A": "1"}
        backend.load({"max_model_len": 2048}, None)
    events = _run_steps(mods, monkeypatch, disk, step, models=models)
    restarted = any("restart" in c for c in disk.calls)
    assert restarted is (models == 2) and events[-1]["error"].endswith(RESTART_HINT) is not restarted
