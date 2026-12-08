"""#1505: a host on hold is left out of Autopilot and the gateway until the hold ends."""
from __future__ import annotations

import copy
import time
import types

import pytest

import agent_registry
import autopilot as ap
import autopilot_planner as pl
import gateway
import manager_mod

L1 = {"agent_id": "e" * 32, "hostname": "mac", "status": "approved", "capabilities": {"lms": True}}
L2 = {"agent_id": "f" * 32, "hostname": "box", "status": "approved", "capabilities": {"lms": True}}


def _admin_client():
    c = manager_mod.app.test_client()
    with c.session_transaction() as s:
        s["auth_ok"] = True
        s["role"] = "admin"
    return c


@pytest.fixture
def store(monkeypatch):
    data = {"agents": {a["agent_id"]: copy.deepcopy(a) for a in (L1, L2)}, "global": {}}
    monkeypatch.setattr(agent_registry, "load_agents", lambda: data)
    monkeypatch.setattr(agent_registry, "save_agents", lambda d: None)
    return data


# ── hold_until ──────────────────────────────────────────────────────────────

def test_hold_until_active_expired_and_unset():
    assert agent_registry.hold_until({"hold_until": 200.0}, now=100.0) == 200.0
    assert agent_registry.hold_until({"hold_until": 50.0}, now=100.0) is None
    assert agent_registry.hold_until({}, now=100.0) is None
    assert agent_registry.hold_until(None) is None
    assert agent_registry.hold_until({"hold_until": True}, now=0.0) is None
    assert agent_registry.hold_until({"hold_until": "9999999999"}, now=0.0) is None


# ── routes ──────────────────────────────────────────────────────────────────

def test_hold_route_registered_and_audited():
    rules = {str(r) for r in manager_mod.app.url_map.iter_rules()}
    assert "/api/agents/<agent_id>/hold" in rules
    m = manager_mod._audit_match
    assert m("POST", "/api/agents/abc/hold")[:2] == ("agent.hold", "abc")
    assert m("DELETE", "/api/agents/abc/hold")[:2] == ("agent.hold-clear", "abc")


def test_hold_sets_and_clears(store):
    aid = L1["agent_id"]
    c = _admin_client()
    t0 = time.time()
    r = c.post(f"/api/agents/{aid}/hold", json={"minutes": 30, "reason": "mactest run 1"})
    assert r.status_code == 200
    body = r.get_json()
    assert body["hold_reason"] == "mactest run 1"
    assert t0 + 1790 <= body["hold_until"] <= time.time() + 1810
    assert store["agents"][aid]["hold_until"] == body["hold_until"]
    listed = {a["agent_id"]: a for a in c.get("/api/agents").get_json()["agents"]}
    assert listed[aid]["hold_reason"] == "mactest run 1"
    r = c.delete(f"/api/agents/{aid}/hold")
    assert r.status_code == 200 and r.get_json() == {"ok": True, "cleared": True}
    assert "hold_until" not in store["agents"][aid] and "hold_reason" not in store["agents"][aid]
    again = c.delete(f"/api/agents/{aid}/hold")
    assert again.get_json()["cleared"] is False


@pytest.mark.parametrize("minutes", [0, 241, "30", True, None, -5])
def test_hold_rejects_bad_minutes(store, minutes):
    r = _admin_client().post(f"/api/agents/{L1['agent_id']}/hold", json={"minutes": minutes})
    assert r.status_code == 400
    assert "hold_until" not in store["agents"][L1["agent_id"]]


def test_hold_unknown_agent_is_404(store):
    c = _admin_client()
    assert c.post("/api/agents/nope/hold", json={"minutes": 5}).status_code == 404
    gone = c.delete("/api/agents/nope/hold")
    assert gone.status_code == 404


def test_hold_needs_admin(store):
    c = manager_mod.app.test_client()
    with c.session_transaction() as s:
        s["auth_ok"] = True
        s["role"] = "operator"
    assert c.post(f"/api/agents/{L1['agent_id']}/hold", json={"minutes": 5}).status_code == 403
    assert "hold_until" not in store["agents"][L1["agent_id"]]


# ── autopilot ───────────────────────────────────────────────────────────────

def _deps(agents):
    return {"agents": lambda: {"agents": agents, "global": {}},
            "liveness": lambda a: "live",
            "provider_snapshot": lambda p, a: {"sample": {"ps": [], "system": {"ram": {"available_bytes": 8 * 2**30}}},
                                               "last_seen": time.time()},
            "saturation": lambda p, a: {}, "model_sizes": lambda: {"lms:m": 1000},
            "model_gpu_layers": lambda: {}}


def test_build_observed_leaves_held_host_out():
    agents = {L1["agent_id"]: {**L1, "hold_until": time.time() + 600, "hold_reason": "mactest"},
              L2["agent_id"]: dict(L2)}
    obs = ap.build_observed(_deps(agents))
    assert list(obs["agents"]) == [L2["agent_id"]]
    assert obs["held"][L1["agent_id"]]["reason"] == "mactest"


def test_build_observed_expired_hold_is_back():
    agents = {L1["agent_id"]: {**L1, "hold_until": time.time() - 1}}
    obs = ap.build_observed(_deps(agents))
    assert list(obs["agents"]) == [L1["agent_id"]] and obs["held"] == {}


def test_planner_makes_no_action_for_the_only_host_on_hold():
    agents = {L1["agent_id"]: {**L1, "hold_until": time.time() + 600}}
    obs = ap.build_observed(_deps(agents))
    desired = {"enabled": True, "entries": [
        {"model": "m", "provider": "lms", "placement": "auto", "failover": "auto", "priority": 1,
         "min_replicas": 1, "max_replicas": 1, "rank_by": "speed"}]}
    assert pl.plan(desired, obs, {}, now=time.time()) == []
    free = ap.build_observed(_deps({L1["agent_id"]: dict(L1)}))
    assert [(a.kind, a.agent_id) for a in pl.plan(desired, free, {}, now=time.time())] \
        == [("load", L1["agent_id"])]


# ── gateway ─────────────────────────────────────────────────────────────────

def test_gateway_skips_held_host(monkeypatch):
    held = {**L1, "hold_until": time.time() + 600}
    agents = {held["agent_id"]: held, L2["agent_id"]: L2}
    monkeypatch.setattr(gateway, "_cooldown", {})
    monkeypatch.setattr(gateway, "_gw_cfg", lambda: types.SimpleNamespace(cooldown_s=30.0))
    monkeypatch.setattr(gateway.proxies, "_resolve_target",
                        lambda pk, m, a, allow_pool=True: (held, None))
    monkeypatch.setattr(gateway.agent_registry, "load_agents",
                        lambda: {"global": {"lms_pool": list(agents)}})
    monkeypatch.setattr(gateway.agent_registry, "default_agent_id_for", lambda p: None)
    monkeypatch.setattr(gateway.agent_registry, "resolve_agent_by_id",
                        lambda aid, capability=None: agents.get(aid))
    monkeypatch.setattr(gateway.agent_registry, "agent_liveness", lambda a: "live")
    monkeypatch.setattr(gateway, "_serving_agent_ids", lambda p, m: set(agents))
    monkeypatch.setattr(gateway.gateway_usage, "inflight", lambda aid=None: 0)
    monkeypatch.setattr(gateway.provider_state.STORE, "get", lambda p, aid: None)
    ids = [a["agent_id"] for a in gateway._candidates("m", None, provider="lms")]
    assert ids == [L2["agent_id"]]


# ── review follow-ups ───────────────────────────────────────────────────────

def test_hold_rejects_non_text_reason(store):
    r = _admin_client().post(f"/api/agents/{L1['agent_id']}/hold", json={"minutes": 5, "reason": ["x"]})
    assert r.status_code == 400
    assert "hold_until" not in store["agents"][L1["agent_id"]]


def test_clear_needs_admin(store):
    store["agents"][L1["agent_id"]].update(hold_until=time.time() + 600, hold_reason="r")
    c = manager_mod.app.test_client()
    with c.session_transaction() as s:
        s["auth_ok"] = True
        s["role"] = "operator"
    denied = c.delete(f"/api/agents/{L1['agent_id']}/hold")
    assert denied.status_code == 403
    assert store["agents"][L1["agent_id"]]["hold_reason"] == "r"


def test_clear_without_hold_writes_nothing(monkeypatch, store):
    saved = []
    monkeypatch.setattr(agent_registry, "save_agents", lambda d: saved.append(d))
    r = _admin_client().delete(f"/api/agents/{L1['agent_id']}/hold")
    assert r.get_json() == {"ok": True, "cleared": False} and saved == []


def test_agents_list_shows_active_hold_and_hides_ended_one(store):
    end = time.time() + 600
    store["agents"][L1["agent_id"]].update(hold_until=end, hold_reason="run")
    store["agents"][L2["agent_id"]].update(hold_until=time.time() - 5, hold_reason="old")
    listed = {a["agent_id"]: a for a in _admin_client().get("/api/agents").get_json()["agents"]}
    assert listed[L1["agent_id"]]["hold_until"] == end
    assert listed[L1["agent_id"]]["hold_reason"] == "run"
    assert "hold_until" not in listed[L2["agent_id"]] and "hold_reason" not in listed[L2["agent_id"]]


_ENTRY = {"model": "m", "provider": "lms", "placement": "auto", "failover": "auto", "priority": 1,
          "min_replicas": 1, "max_replicas": 1, "rank_by": "speed"}


def test_second_capable_host_takes_a_model_the_held_host_did_not_have():
    agents = {L1["agent_id"]: {**L1, "hold_until": time.time() + 600}, L2["agent_id"]: dict(L2)}
    obs = ap.build_observed(_deps(agents))
    acts = pl.plan({"enabled": True, "entries": [_ENTRY]}, obs, {}, now=time.time())
    assert [(a.kind, a.agent_id) for a in acts] == [("load", L2["agent_id"])]


def test_entry_pinned_to_a_held_host_is_blocked_by_the_hold():
    agents = {L1["agent_id"]: {**L1, "hold_until": time.time() + 600, "hold_reason": "mactest 7"},
              L2["agent_id"]: dict(L2)}
    obs = ap.build_observed(_deps(agents))
    desired = {"enabled": True, "entries": [{**_ENTRY, "placement": L1["agent_id"]}]}
    assert pl.plan(desired, obs, {}, now=time.time()) == []
    st = pl.entry_status(desired, obs, {}, now=time.time())["m/lms"]
    assert st["blocked"] == "1 capable host(s) on hold: mactest 7"


def test_entry_status_names_the_hold_not_a_missing_agent():
    agents = {L1["agent_id"]: {**L1, "hold_until": time.time() + 600, "hold_reason": ""}}
    obs = ap.build_observed(_deps(agents))
    st = pl.entry_status({"enabled": True, "entries": [_ENTRY]}, obs, {}, now=time.time())["m/lms"]
    assert st["blocked"] == "1 capable host(s) on hold"


def _reconciler(agents, is_held=None):
    calls = []
    state = {"enabled": True, "entries": [_ENTRY]}
    r = ap.Reconciler(get_state=lambda: state, build_observed=lambda: ap.build_observed(_deps(agents)),
                      executor=lambda a: (calls.append(a), True)[1], is_held=is_held)
    return r, calls


def test_tick_keeps_the_held_hosts_ledger_rows_and_reloads_after_the_hold():
    aid = L1["agent_id"]
    agents = {aid: {**L1, "hold_until": time.time() + 600}}
    r, calls = _reconciler(agents)
    now = time.time()
    r.ledger["last_action_ts"][aid] = now - 10
    r.ledger["placed_at"]["m/lms"] = {aid: now - 1000}
    r.tick(now=now)
    assert calls == []
    assert r.ledger["last_action_ts"][aid] == now - 10
    assert r.ledger["placed_at"]["m/lms"] == {aid: now - 1000}
    agents[aid].pop("hold_until")
    r.ledger["last_action_ts"].pop(aid)
    r.tick(now=now + 30)
    assert [(a.kind, a.agent_id) for a in calls] == [("load", aid)]


def test_run_skips_any_action_on_a_host_held_after_the_plan():
    aid = L1["agent_id"]
    r, calls = _reconciler({aid: dict(L1)}, is_held=lambda a: a == aid)
    r.tick(now=time.time())
    assert calls == []
    assert "m/lms" not in r.ledger["backoff_until"]
    unload = pl.Action(kind="unload", provider="lms", model="m", agent_id=aid, reason="r",
                       auto=True, entry_key="m/lms")
    assert r._run(unload, time.time()) is False and calls == []


def _gw(monkeypatch, agents, primary):
    monkeypatch.setattr(gateway, "_cooldown", {})
    monkeypatch.setattr(gateway, "_gw_cfg", lambda: types.SimpleNamespace(cooldown_s=30.0))
    monkeypatch.setattr(gateway.proxies, "_resolve_target",
                        lambda pk, m, a, allow_pool=True: (primary, None))
    monkeypatch.setattr(gateway.agent_registry, "load_agents",
                        lambda: {"agents": agents, "global": {"lms_pool": list(agents)}})
    monkeypatch.setattr(gateway.agent_registry, "default_agent_id_for", lambda p: None)
    monkeypatch.setattr(gateway.agent_registry, "resolve_agent_by_id",
                        lambda aid, capability=None: agents.get(aid))
    monkeypatch.setattr(gateway.agent_registry, "agent_liveness", lambda a: "live")
    monkeypatch.setattr(gateway, "_serving_agent_ids", lambda p, m: set(agents))
    monkeypatch.setattr(gateway.gateway_usage, "inflight", lambda aid=None: 0)
    monkeypatch.setattr(gateway.provider_state.STORE, "get", lambda p, aid: None)


def test_gateway_all_held_is_a_retryable_503(monkeypatch):
    held = {**L1, "hold_until": time.time() + 600}
    _gw(monkeypatch, {held["agent_id"]: held}, held)
    assert gateway._candidates("m", None, provider="lms") == []
    err = gateway._no_backend("lms", [], "m")
    assert (err.status, str(err)) == (503, "every lms backend is on hold")
    assert [a["agent_id"] for a in gateway._candidates(None, None, "lms", advance_rr=False,
                                                         include_held=True)] == [held["agent_id"]]


def test_gateway_nothing_registered_stays_404(monkeypatch):
    _gw(monkeypatch, {}, None)
    assert gateway._no_backend("lms", []).status == 404


def test_held_host_keeps_its_place_so_nothing_loads_elsewhere():
    agents = {L1["agent_id"]: {**L1, "hold_until": time.time() + 600, "hold_loaded": {"lms": ["m"]}},
              L2["agent_id"]: dict(L2)}
    obs = ap.build_observed(_deps(agents))
    desired = {"enabled": True, "entries": [_ENTRY]}
    assert pl.plan(desired, obs, {}, now=time.time()) == []
    st = pl.entry_status(desired, obs, {}, now=time.time())["m/lms"]
    assert (st["placed"], st["held"], st["blocked"]) == (1, 1, None)


def test_new_hold_remembers_loaded_models_and_an_extension_keeps_them(monkeypatch, store):
    aid = L1["agent_id"]
    loaded = {"lms": ["m"]}
    monkeypatch.setattr(ap, "loaded_now", lambda a, caps: dict(loaded) if a == aid else {})
    c = _admin_client()
    c.post(f"/api/agents/{aid}/hold", json={"minutes": 30})
    assert store["agents"][aid]["hold_loaded"] == {"lms": ["m"]}
    loaded["lms"] = []   # devtools unloaded it
    c.post(f"/api/agents/{aid}/hold", json={"minutes": 60})
    assert store["agents"][aid]["hold_loaded"] == {"lms": ["m"]}
    c.delete(f"/api/agents/{aid}/hold")
    assert "hold_loaded" not in store["agents"][aid]


def test_gateway_held_host_outside_routing_still_404s(monkeypatch):
    held = {**L1, "status": "approved", "hold_until": time.time() + 600}
    _gw(monkeypatch, {held["agent_id"]: held}, None)
    monkeypatch.setattr(gateway.agent_registry, "load_agents",
                        lambda: {"agents": {held["agent_id"]: held}, "global": {}})
    assert gateway._no_backend("lms", [], "m").status == 404


def test_gateway_held_model_is_not_sent_to_a_host_that_lacks_it(monkeypatch):
    held = {**L1, "hold_until": time.time() + 600, "hold_loaded": {"lms": ["m"]}}
    agents = {held["agent_id"]: held, L2["agent_id"]: L2}
    _gw(monkeypatch, agents, held)
    monkeypatch.setattr(gateway, "_serving_agent_ids", lambda p, m: {held["agent_id"]})
    assert gateway._candidates("m", None, provider="lms") == []
    assert gateway._no_backend("lms", [], "m").status == 503
    assert [a["agent_id"] for a in gateway._candidates("other", None, provider="lms")] == [L2["agent_id"]]
    monkeypatch.setattr(gateway, "_serving_agent_ids", lambda p, m: set(agents))
    assert [a["agent_id"] for a in gateway._candidates("m", None, provider="lms")] == [L2["agent_id"]]


def test_completion_route_answers_503_when_holds_empty_the_list(monkeypatch):
    from flask import Flask
    app = Flask(__name__)
    gateway.register_routes(app, types.SimpleNamespace())
    monkeypatch.setattr(gateway, "_candidates",
                        lambda m, a, p="llama", **kw: [dict(L1)] if kw.get("include_held") else [])
    r = app.test_client().post("/api/gateway/v1/chat/completions", json={"model": "x"})
    assert r.status_code == 503
    assert "on hold" in r.get_json()["error"]["message"]


def test_hold_audit_row_records_minutes_and_reason(monkeypatch, store):
    import json
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE audit_log (id INTEGER PRIMARY KEY, ts TEXT NOT NULL, actor TEXT, role TEXT, "
                 "ip TEXT, method TEXT, path TEXT, action TEXT, target TEXT, status INTEGER, outcome TEXT, "
                 "auth TEXT, detail TEXT, event TEXT)")
    monkeypatch.setattr(manager_mod, "get_audit_db", lambda: conn)
    _admin_client().post(f"/api/agents/{L1['agent_id']}/hold", json={"minutes": 30, "reason": "mactest 9"})
    row = conn.execute("SELECT action, detail FROM audit_log").fetchone()
    d = json.loads(row["detail"])
    assert row["action"] == "agent.hold" and d["minutes"] == 30 and d["reason"] == "mactest 9"
