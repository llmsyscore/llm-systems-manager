"""#1421: /api/vllm/settings/save proxies to the primary vLLM agent."""
from __future__ import annotations

import time

import autopilot
import energy
import manager_mod
import proxies
import pytest


def _client(role):
    c = manager_mod.app.test_client()
    with c.session_transaction() as s:
        s["auth_ok"] = True
        s["role"] = role
    return c


def _fake(monkeypatch, status=200, body=None):
    calls = []

    def fake(kind, method, path, **kw):
        calls.append((kind, method, path, kw.get("json")))
        return manager_mod.jsonify(body if body is not None else {"ok": True}), status

    monkeypatch.setattr(proxies, "proxy_to_primary", fake)
    return calls


def test_settings_save_proxies_to_primary_vllm(monkeypatch):
    calls = _fake(monkeypatch)
    r = _client("admin").post("/api/vllm/settings/save", json={"ignored": 1})
    assert r.status_code == 200
    assert calls == [("vllm", "POST", "/vllm/settings/save", {})]


def test_settings_save_passes_agent_409_through(monkeypatch):
    _fake(monkeypatch, 409, {"reason": "not-detected", "detail": "There are no detected settings to save."})
    r = _client("admin").post("/api/vllm/settings/save", json={})
    assert r.status_code == 409 and r.get_json()["reason"] == "not-detected"


def test_settings_save_requires_admin(monkeypatch):
    calls = _fake(monkeypatch)
    r = _client("operator").post("/api/vllm/settings/save", json={})
    assert r.status_code == 403
    assert r.get_json() == {"ok": False, "error": "admin role required", "role_denied": True}
    assert calls == []


def test_settings_save_is_audited():
    hit = manager_mod._audit_match("POST", "/api/vllm/settings/save")
    assert hit and hit[0] == "vllm.settings-save" and hit[2] == "config.server"
    assert manager_mod._AUDIT_LABELS["vllm.settings-save"] == "Saved the detected vLLM settings"


def _provider_sample(state, **settings):
    v = {"state": state, "model": None, "models": [], "port": 8001}
    if settings:
        v["settings"] = settings
    return {"vllm": v}


def test_aggregate_rows_name_the_server_state():
    from providers.vllm import _fleet_aggregate
    now = time.time()
    agg = _fleet_aggregate({
        "a": {"last_seen": now, "sample": _provider_sample("starting", controllable=True)},
        "b": {"last_seen": now, "sample": _provider_sample("stopped", controllable=False)},
        "c": {"last_seen": now, "sample": _provider_sample("down")},
        "d": {"last_seen": now - 600, "sample": _provider_sample("starting", controllable=True)}})
    assert [(r["state"], r["controllable"], r["server_on"]) for r in agg["agents"]] == [
        ("starting", True, False), ("stopped", False, False), ("down", None, False), (None, None, False)]
    box = _fleet_aggregate({
        "a": {"last_seen": now, "sample": _provider_sample("down", controllable=False, container=True)},
        "b": {"last_seen": now - 600, "sample": _provider_sample("down", container=True)}})
    assert [r["container"] for r in box["agents"]] == [True, None]
    assert agg["server_on_count"] == 0 and agg["active_models"] == []
    bad = _fleet_aggregate({
        "a": {"last_seen": now, "sample": _provider_sample("starting", start_failing=True)},
        "b": {"last_seen": now, "sample": _provider_sample("starting")},
        "c": {"last_seen": now - 600, "sample": _provider_sample("starting", start_failing=True)}})
    assert [r["start_failing"] for r in bad["agents"]] == [True, False, None]


@pytest.mark.parametrize("path", ["start", "stop", "restart", "svcconfig"])
def test_vllm_control_waits_longer_than_the_agent(monkeypatch, path):
    seen = {}

    def proxy(kind, method, target, **kw):
        seen.update(kw, target=target)
        return manager_mod.jsonify({"ok": True})
    monkeypatch.setattr(manager_mod.proxies, "proxy_to_primary", proxy)
    c = manager_mod.app.test_client()
    with c.session_transaction() as s:
        s["auth_ok"] = True
        s["role"] = "admin"
    assert c.post(f"/api/vllm/server/{path}", json={}).status_code == 200
    assert seen["target"] == f"/vllm/server/{path}" and seen["timeout"] > 195


@pytest.mark.parametrize("state", ["starting", "stopped"])
def test_a_server_that_is_not_running_has_no_loaded_model(state):
    sample = _provider_sample(state, controllable=True, model="org/m")
    sample["vllm"]["model"] = "org/m"
    assert autopilot._vllm_loaded(sample) == [] and autopilot._vllm_answered(sample) is False
    assert energy.extract_models(sample) == {}


def test_a_server_that_wants_an_api_key_has_not_answered():
    assert autopilot._vllm_answered(_provider_sample("running", needs_key=True)) is False
    assert autopilot._vllm_answered(_provider_sample("running", needs_key=False)) is True
    assert autopilot._vllm_answered(_provider_sample("running")) is True
