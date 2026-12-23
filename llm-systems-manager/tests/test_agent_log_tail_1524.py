"""#1524: the agent log-tail proxy answers cleanly when the agent's reply is not JSON."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import manager_mod


def _tail(monkeypatch, reply):
    monkeypatch.setattr(manager_mod, "_require_admin", lambda: None)
    monkeypatch.setattr(manager_mod.agent_registry, "load_agents", lambda: {
        "agents": {"a1": {"agent_id": "a1", "bind_url": "https://x:8082", "token": "t"}}})
    monkeypatch.setattr(manager_mod.agent_registry, "agent_request", lambda *a, **k: (reply, [], None))
    with manager_mod.app.test_request_context("/api/agents/a1/log/tail"):
        resp, status = manager_mod.agents_log_tail("a1")
    return resp.get_json(), status


def _not_json():
    raise ValueError("Expecting value")


@pytest.mark.parametrize("ok, code, reader, body, status", [
    (True, 200, lambda: {"ok": True, "lines": ["a"]}, {"ok": True, "lines": ["a"]}, 200),
    (True, 200, _not_json, {"ok": False, "error": "upstream returned a non-JSON body"}, 502),
    (False, 500, _not_json, {"ok": False, "error": "upstream agent error"}, 500),
])
def test_log_tail_reply(monkeypatch, ok, code, reader, body, status):
    assert _tail(monkeypatch, SimpleNamespace(ok=ok, status_code=code, json=reader)) == (body, status)
