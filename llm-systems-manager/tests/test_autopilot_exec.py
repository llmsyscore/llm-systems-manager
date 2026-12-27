"""#472: executor behavior matrix + audit + routing side-effects."""
from __future__ import annotations
import shlex
import sqlite3
from types import SimpleNamespace
import autopilot as ap
from autopilot_planner import Action

def _deps():
    log = {"proxy": [], "pin": [], "pool": [], "audit": [], "svc": [], "clear_if": []}
    return log, {
        "proxy": lambda p, m, path, j=None: (log["proxy"].append((p, path)), (True, {}))[1],
        "set_pin": lambda p, mdl, aid: log["pin"].append((p, mdl, aid)),
        "clear_pin_if": lambda p, mdl, aid: log["clear_if"].append((p, mdl, aid)),
        "pool_update": lambda p, aid, inp: log["pool"].append((p, aid, inp)),
        "audit": lambda a, t, o, d=None: log["audit"].append((a, o)),
        "vllm_svc": lambda aid, mdl: (log["svc"].append((aid, mdl)), True)[1]}

def _act(kind="load", provider="llama", auto=False, replicas=1):
    a = Action(kind=kind, provider=provider, model="m1", agent_id="a" * 32,
               reason="r", auto=auto, entry_key="m1/" + provider)
    return a, {"m1/" + provider: {"min_replicas": replicas,
                                  "max_replicas": replicas}}

def test_llama_load_proxies_and_pins():
    log, deps = _deps()
    a, entries = _act()
    assert ap.make_executor(deps, entries)(a) is True
    assert ("llama", "/llama/load") in log["proxy"]
    assert log["pin"] == [("llama", "m1", "a" * 32)]
    assert ("autopilot:load", "ok") in log["audit"]

def test_multireplica_load_updates_pool_not_pin():
    log, deps = _deps()
    a, entries = _act(kind="scale_up", replicas=2)
    entries["m1/llama"] = {"min_replicas": 1, "max_replicas": 3}
    ap.make_executor(deps, entries)(a)
    assert log["pool"] == [("llama", "a" * 32, True)] and log["pin"] == []

def test_vllm_auto_refused():
    log, deps = _deps()
    a, entries = _act(provider="vllm", auto=True)
    assert ap.make_executor(deps, entries)(a) is False
    assert log["svc"] == [] and ("autopilot:load", "refused") in log["audit"]

def test_vllm_applied_proposal_uses_svc():
    log, deps = _deps()
    a, entries = _act(provider="vllm", auto=False)
    assert ap.make_executor(deps, entries)(a) is True
    assert log["svc"] == [("a" * 32, "m1")]

def test_download_always_refused():
    log, deps = _deps()
    a, entries = _act(kind="download")
    assert ap.make_executor(deps, entries)(a) is False
    assert ("autopilot:download", "refused") in log["audit"]

def test_scale_down_unloads_and_leaves_pool():
    log, deps = _deps()
    a, entries = _act(kind="scale_down", replicas=2)
    entries["m1/llama"] = {"min_replicas": 1, "max_replicas": 3}
    ap.make_executor(deps, entries)(a)
    assert ("llama", "/llama/unload") in log["proxy"]
    assert log["pool"] == [("llama", "a" * 32, False)]

def test_failed_proxy_audits_fail():
    log, deps = _deps()
    deps["proxy"] = lambda *a, **k: (False, {})
    act, entries = _act()
    assert ap.make_executor(deps, entries)(act) is False
    assert ("autopilot:load", "fail") in log["audit"]

# --- Post-review fixes: vllm positional rewrite + audit-on-exception ---

def test_vllm_binary_rewrite_replaces_positional_leaves_flags():
    cur = {"binary": "vllm serve /path/old",
          "args": [{"flag": "--flag", "value": "x", "bool": False}]}
    out = ap._vllm_rewrite_model(cur, "/path/new")
    assert out["binary"] == "vllm serve /path/new"
    assert out["args"] == cur["args"]

def test_vllm_binary_rewrite_none_when_head_too_short():
    assert ap._vllm_rewrite_model({"binary": "vllm"}, "/path/new") is None

def _row(flag, value=None):
    return {"flag": flag, "value": value, "bool": value is None}

def test_rewrite_model_vllm_serve():
    cur = {"binary": "/v/bin/vllm serve org/old", "args": [_row("--port", "8000"), _row("b=/y")]}
    assert ap._vllm_rewrite_model(cur, "org/new") == {"binary": "/v/bin/vllm serve org/new", "args": cur["args"]}

def test_rewrite_model_python_module():
    for launcher in ("/v/bin/python -m vllm", "/v/bin/python /v/bin/vllm"):
        cur = {"binary": launcher + " serve org/old", "args": [_row("--port", "1")]}
        assert ap._vllm_rewrite_model(cur, "org/new") == {"binary": launcher + " serve org/new", "args": cur["args"]}

def test_rewrite_model_flag():
    for binary in ("/v/bin/python -m vllm.entrypoints.openai.api_server", "/v/bin/vllm serve", "/v/bin/python -m vllm serve"):
        for old, new in ((_row("--model", "org/old"), _row("--model", "org/new")),
                         (_row("--model=org/old"), _row("--model=org/new"))):
            cur = {"binary": binary, "args": [_row("--port", "1"), old, _row("--x")], "editable": True}
            assert ap._vllm_rewrite_model(cur, "org/new") == {
                "binary": binary, "args": [_row("--port", "1"), new, _row("--x")]}
            assert cur["args"][1] == old

def test_rewrite_model_unknown_shape_returns_none():
    port, model = _row("--port", "1"), _row("--model", "org/old")
    for binary, args in (("/v/bin/python", [_row("-m", "vllm"), port]),
                         ("/v/bin/python", [_row("-m", "vllm"), model]),
                         ("/v/bin/vllm serve", [port, _row("org/old")]),
                         ("/v/bin/vllm serve", [model, model]),
                         ("/v/bin/vllm serve", [_row("--model")]),
                         ("/v/bin/vllm serve a b", [port]),
                         ("/v/bin/vllm chat org/old", [port]),
                         ("", [])):
        assert ap._vllm_rewrite_model({"binary": binary, "args": args, "editable": True}, "org/new") is None

def test_rewrite_model_with_attached_values():
    seqs, port = _row("--max-num-seqs=4"), _row("--port", "1")
    cur = {"binary": "/v/bin/vllm serve", "args": [seqs, _row("org/old"), port], "editable": True}
    assert ap._vllm_rewrite_model(cur, "org/new") is None
    cur = {"binary": "/v/bin/vllm serve", "args": [seqs, _row("--model=org/old"), port], "editable": True}
    assert ap._vllm_rewrite_model(cur, "org/new")["args"] == [seqs, _row("--model=org/new"), port]

def test_rewrite_model_flag_needs_an_agent_that_keeps_every_token():
    cur = {"binary": "/v/bin/vllm serve", "args": [_row("--model", "org/old")]}
    assert ap._vllm_rewrite_model(cur, "org/new") is None

def test_rewrite_model_keeps_spaces_in_the_launcher():
    out = ap._vllm_rewrite_model({"binary": "'/my env/vllm' serve org/old", "args": []}, "/srv/my models/m")
    assert shlex.split(out["binary"]) == ["/my env/vllm", "serve", "/srv/my models/m"]

def test_vllm_svc_does_not_post_when_not_editable(monkeypatch):
    calls = []
    def call(_aid, method, path, body=None, timeout=None):
        calls.append(method)
        return SimpleNamespace(ok=True), {"ok": True, "binary": "/v/bin/vllm serve org/old", "args": [],
                                          "editable": False, "reason": "Edit the service file by hand."}
    monkeypatch.setattr(ap, "_prod_agent_call", call)
    assert ap._prod_vllm_svc("a" * 32, "org/new") is False and calls == ["GET"]

def _raise(*a, **k):
    raise RuntimeError("boom")

def test_exception_during_routing_audits_error():
    log, deps = _deps()
    deps["set_pin"] = _raise
    act, entries = _act()
    assert ap.make_executor(deps, entries)(act) is False
    assert ("autopilot:load", "error") in log["audit"]

# --- Post-review fix: _prod_audit prunes past its own row cap ---

def test_prod_audit_prunes_past_cap(monkeypatch, tmp_path):
    db_path = tmp_path / "audit.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("""
        CREATE TABLE audit_log (
            id INTEGER PRIMARY KEY, ts TEXT NOT NULL, actor TEXT, role TEXT,
            ip TEXT, method TEXT, path TEXT, action TEXT, target TEXT,
            status INTEGER, outcome TEXT, auth TEXT, detail TEXT, event TEXT)
    """)
    conn.commit()
    conn.close()
    monkeypatch.setattr(ap, "_AUDIT_DB_PATH", db_path)
    monkeypatch.setattr(ap, "_AUDIT_MAX_ROWS", 50)
    monkeypatch.setattr(ap, "_AUDIT_PRUNE_EVERY", 10)
    for _ in range(120):
        ap._prod_audit("autopilot:load", "m1", "ok", {"model": "m1", "reason": "test"})
    check = sqlite3.connect(str(db_path))
    row = check.execute("SELECT auth, event, detail FROM audit_log WHERE id=120").fetchone()
    assert row[0] == "internal" and row[1] == "autopilot.executor" and '"model": "m1"' in row[2]
    count = check.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
    assert count <= 50 + ap._AUDIT_PRUNE_EVERY
    assert check.execute("SELECT MAX(id) FROM audit_log").fetchone()[0] == 120
    check.close()

# ── #500: vllm scale_down unsupported + stale-pin cleanup on load ───────

def test_vllm_scale_down_unsupported():
    log, deps = _deps()
    a, entries = _act(kind="scale_down", provider="vllm", replicas=2)
    assert ap.make_executor(deps, entries)(a) is False
    assert log["proxy"] == [] and log["svc"] == []
    assert ("autopilot:scale_down", "unsupported") in log["audit"]

def test_llama_load_clears_stale_host_pins():
    log, deps = _deps()
    cleared = []
    deps["clear_host_pins"] = lambda p, aid, keep: cleared.append((p, aid, keep))
    a, entries = _act()
    assert ap.make_executor(deps, entries)(a) is True
    assert cleared == [("llama", "a" * 32, "m1")]

def test_lms_load_does_not_clear_host_pins():
    log, deps = _deps()
    cleared = []
    deps["clear_host_pins"] = lambda p, aid, keep: cleared.append((p, aid, keep))
    a, entries = _act(provider="lms")
    ap.make_executor(deps, entries)(a)
    assert cleared == []

def test_failed_load_does_not_clear_host_pins():
    log, deps = _deps()
    cleared = []
    deps["proxy"] = lambda *a, **k: (False, {})
    deps["clear_host_pins"] = lambda p, aid, keep: cleared.append((p, aid, keep))
    a, entries = _act()
    assert ap.make_executor(deps, entries)(a) is False
    assert cleared == []

def test_prod_clear_host_pins_removes_only_stale(monkeypatch):
    import agent_registry
    store = {"agents": {}, "global": {"llama_model_pins": {
        "m1": "a" * 32, "m2": "a" * 32, "m3": "b" * 32}}}
    saved = []
    monkeypatch.setattr(agent_registry, "load_agents", lambda: store)
    monkeypatch.setattr(agent_registry, "save_agents", lambda d: saved.append(d))
    ap._prod_clear_host_pins("llama", "a" * 32, "m1")
    assert saved[-1]["global"]["llama_model_pins"] == {
        "m1": "a" * 32, "m3": "b" * 32}

def test_prod_clear_host_pins_no_write_when_nothing_stale(monkeypatch):
    import agent_registry
    store = {"agents": {}, "global": {"llama_model_pins": {"m1": "a" * 32}}}
    saved = []
    monkeypatch.setattr(agent_registry, "load_agents", lambda: store)
    monkeypatch.setattr(agent_registry, "save_agents", lambda d: saved.append(d))
    ap._prod_clear_host_pins("llama", "a" * 32, "m1")
    assert saved == []

# ── #715: single-replica unload clears the pin only via clear_pin_if ──────

def test_scale_down_single_replica_uses_conditional_pin_clear():
    log, deps = _deps()
    a, entries = _act(kind="scale_down")
    assert ap.make_executor(deps, entries)(a) is True
    assert ("llama", "/llama/unload") in log["proxy"]
    assert log["clear_if"] == [("llama", "m1", "a" * 32)] and log["pin"] == []

def test_unknown_provider_unload_is_unsupported():
    log, deps = _deps()
    a, entries = _act(kind="scale_down", provider="nope")
    assert ap.make_executor(deps, entries)(a) is False
    assert ("autopilot:scale_down", "unsupported") in log["audit"]

# ── an HTTP-200 body with ok:false is a failed call ───────────────────────

def test_load_with_ok_false_body_is_a_failure():
    log, deps = _deps()
    deps["proxy"] = lambda *a, **k: (True, {"ok": False, "error": "model limit reached"})
    act, entries = _act()
    assert ap.make_executor(deps, entries)(act) is False
    assert ("autopilot:load", "fail") in log["audit"] and log["pin"] == []

def test_unload_with_ok_false_body_is_a_failure():
    log, deps = _deps()
    deps["proxy"] = lambda *a, **k: (True, {"ok": False})
    act, entries = _act(kind="scale_down")
    assert ap.make_executor(deps, entries)(act) is False
    assert log["clear_if"] == [] and ("autopilot:scale_down", "fail") in log["audit"]
