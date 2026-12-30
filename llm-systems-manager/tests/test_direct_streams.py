"""Direct browser-to-agent streams end with their user's access (#1561)."""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import agent_registry
import direct_streams as ds
import manager_mod as M
import open_connections as oc
from . import test_open_connections as shared

PW, sign_in, users, wait_until = shared.PW, shared.sign_in, shared.users, shared.wait_until
A, B = "a" * 32, "b" * 32
LOG = "/api/llm/server/log/stream-info"


@pytest.fixture
def agents(users, monkeypatch):
    """Two live agents; returns the (agent_id, body) of every /streams/end they were sent."""
    now = datetime.now(timezone.utc).isoformat()
    fleet = {aid: {"agent_id": aid, "hostname": aid[:3], "token": "t", "status": "approved", "last_heartbeat": now}
             for aid in (A, B)}
    sent = []

    def agent_request(method, agent, path, json=None, **_kw):
        assert (method, path) == ("POST", "/streams/end")
        sent.append((agent["agent_id"], json))
        return SimpleNamespace(status_code=200, json=lambda: {"ok": True, "ended": 1}), [], None

    monkeypatch.setattr(ds, "_links", OrderedDict())
    for name in ("_latest", "_ended", "_boots"):
        monkeypatch.setattr(ds, name, {})
    monkeypatch.setattr(ds._queue, "retry_s", 0.01)
    monkeypatch.setattr(agent_registry, "_issued", set())
    monkeypatch.setattr(agent_registry, "agent_request", agent_request)
    monkeypatch.setattr(agent_registry, "load_agents", lambda: {"agents": fleet})
    monkeypatch.setattr(agent_registry, "plain_http_refusal", lambda _a: None)
    monkeypatch.setattr(agent_registry, "browser_reachable_bind_url", lambda _a: "https://agent")
    monkeypatch.setattr(M, "_request_agent", lambda _kind: fleet[A])
    yield SimpleNamespace(fleet=fleet, sent=sent)
    assert wait_until(ds._queue.idle)


def link(client, route=LOG):
    """Asks for a direct stream; returns the id the agent knows it by."""
    r = client.get(route)
    assert r.status_code == 200
    return ds.link_id(r.get_json()["url"].split("?token=")[1])


@pytest.mark.parametrize("route", [LOG, "/api/llm/download/stream-info", "/api/llm/build/stream-info",
                                   "/api/llm/autotune/stream-info"])
@pytest.mark.parametrize("change", [
    lambda s: s.set_password("ann", "x"), lambda s: s.set_disabled("ann", True), lambda s: s.delete("ann"),
], ids=["reset", "disable", "delete"])
def test_only_that_users_direct_streams_end(users, agents, change, route):
    anns, bens = link(sign_in("ann"), route), link(sign_in("ben"), route)
    change(users)
    assert oc.check() == 1
    assert wait_until(ds._queue.idle)
    [(agent_id, body)] = agents.sent
    assert agent_id == A and list(body["links"]) == [anns] and "keep" not in body
    assert bens in ds._links and anns not in ds._links


def test_an_own_password_change_keeps_this_browsers_streams(users, agents):
    here, there = sign_in("ann"), sign_in("ann")
    kept, ended = link(here), link(there)
    here.post("/api/account/password", json={"current_password": PW, "new_password": "another-horse-2"})
    assert oc.check() == 1
    assert wait_until(ds._queue.idle)
    assert list(agents.sent[0][1]["links"]) == [ended] and kept in ds._links


def test_two_sign_ins_never_share_a_link(agents):
    assert len({link(sign_in(name)) for name in ("ann", "ann", "ben")}) == 3


def test_asking_again_gives_the_same_link_and_no_longer_life(agents):
    ann = sign_in("ann")
    first = ann.get(LOG).get_json()["url"]
    assert {ann.get(LOG).get_json()["url"] for _ in range(100)} == {first}
    assert len(ds._links) == len(oc._entries) == 1 == len(agent_registry._issued)


def test_a_link_moved_to_a_later_second_is_given_again_too(agents, monkeypatch):
    now = ds.time.time()
    monkeypatch.setattr(ds.time, "time", lambda: now)
    clients = [sign_in("ann") for _ in range(5)]
    first = [link(c) for c in clients]
    assert len(set(first)) == 5 and [link(c) for c in clients] == first


def test_a_disabled_agent_is_asked_once(users, agents, monkeypatch):
    agents.fleet[A]["status"] = "disabled"
    ds.end_earlier()
    assert wait_until(ds._queue.idle)
    assert sorted(aid for aid, _b in agents.sent) == [A, B]
    asked = []
    monkeypatch.setattr(agent_registry, "agent_request", lambda *a, **_k: asked.append(a) or (None, [], "down"))
    ds._end("x", A, 0)
    assert wait_until(ds._queue.idle) and len(asked) == 1


def test_a_link_with_little_time_left_is_not_given_again(agents, monkeypatch):
    ann = sign_in("ann")
    first, now = link(ann), ds.time.time()
    monkeypatch.setattr(ds.time, "time", lambda: now + 100)
    assert link(ann) != first


def test_a_flood_of_sign_ins_cannot_stretch_the_expiry(monkeypatch):
    monkeypatch.setattr(agent_registry, "stream_links", None)
    monkeypatch.setattr(agent_registry, "_issued", set())
    monkeypatch.setattr(agent_registry.time, "time", lambda: 1000.0)
    ends = [int(agent_registry.issue_stream_token(A, "/x", 300).split(".")[0]) for _ in range(60)]
    assert ends == list(range(1300, 1360))
    with pytest.raises(RuntimeError):
        agent_registry.issue_stream_token(A, "/x", 300)


def test_an_ended_link_is_not_given_again_after_access_returns(users, agents):
    ann = sign_in("ann")
    first = link(ann)
    users.set_disabled("ann", True)
    assert oc.check() == 1
    users.set_disabled("ann", False)
    assert link(ann) != first


def test_a_restarted_agent_is_told_again_what_to_refuse(users, agents):
    anns, bens = link(sign_in("ann")), link(sign_in("ben"))
    ds.agent_seen(A, "boot1")
    users.set_disabled("ann", True)
    oc.check()
    assert wait_until(ds._queue.idle)
    ds.agent_seen(A, "boot1")
    ds.agent_seen(B, "other")
    ds.agent_seen(A, None)
    assert wait_until(ds._queue.idle) and len(agents.sent) == 1
    ds.agent_seen(A, "boot2")
    assert wait_until(ds._queue.idle) and len(agents.sent) == 2
    assert list(agents.sent[1][1]["links"]) == [anns] and bens in ds._links


def test_an_older_agent_is_asked_once(users, agents, monkeypatch):
    asked = []
    monkeypatch.setattr(agent_registry, "agent_request",
                        lambda *a, **_k: asked.append(a) or (SimpleNamespace(status_code=404), [], None))
    link(sign_in("ann"))
    users.set_disabled("ann", True)
    oc.check()
    assert wait_until(ds._queue.idle) and len(asked) == 1 and not ds._links


def test_an_unreachable_agent_is_asked_again(users, agents, monkeypatch):
    works, asked = agent_registry.agent_request, []

    def flaky(*a, **kw):
        asked.append(a)
        return works(*a, **kw) if len(asked) > 2 else (None, [], "down")
    monkeypatch.setattr(agent_registry, "agent_request", flaky)
    link(sign_in("ann"))
    users.set_disabled("ann", True)
    oc.check()
    assert wait_until(ds._queue.idle) and len(asked) == 3 and len(agents.sent) == 1


def test_an_agent_without_heartbeats_is_not_dialled(users, agents, monkeypatch):
    monkeypatch.setattr(ds._queue, "give_up_s", 0.05)
    agents.fleet[A]["last_heartbeat"] = "2020-01-01T00:00:00+00:00"
    link(sign_in("ann"))
    users.set_disabled("ann", True)
    assert oc.check() == 1
    assert wait_until(ds._queue.idle) and not agents.sent


def test_a_start_ends_every_stream_opened_before_it(users, agents, monkeypatch):
    new = link(sign_in("ann"))
    monkeypatch.setattr(ds, "_STARTED", ds.time.monotonic() - 50)
    agents.fleet["c" * 32] = {"agent_id": "c" * 32, "status": "pending", "token": "t"}
    ds.end_earlier()
    assert wait_until(ds._queue.idle)
    assert sorted(aid for aid, _body in agents.sent) == [A, B]
    assert all(b["links"] == {} and 50 <= b["older_than_s"] < 60 for _aid, b in agents.sent)
    assert new in ds._links


def test_past_the_cap_the_oldest_link_is_ended_not_forgotten(users, agents, monkeypatch):
    monkeypatch.setattr(ds, "_MAX_LINKS", 2)
    ids = [link(sign_in(name)) for name in ("ann", "ben", "boss", "ann")]
    assert wait_until(ds._queue.idle)
    assert list(ds._links) == ids[2:] and len(oc._entries) == 2
    assert [lid for _aid, body in agents.sent for lid in body["links"]] == ids[:2]


def test_a_user_disabled_while_the_link_is_made_still_loses_it(users, agents, monkeypatch):
    ann, add = sign_in("ann"), oc.add

    def add_then_end(*a, **kw):
        entry = add(*a, **kw)
        users.set_disabled("ann", True)
        oc.check()
        return entry
    monkeypatch.setattr(oc, "add", add_then_end)
    lid = link(ann)
    assert wait_until(ds._queue.idle)
    assert [list(b["links"]) for _aid, b in agents.sent] == [[lid]]


def test_an_expired_link_is_forgotten_once_its_stream_is_closed(users, agents, monkeypatch):
    watched, closed = link(sign_in("ann")), link(sign_in("ben"))
    now = ds.time.time()
    ds.agent_seen(A, "b", [])
    assert set(ds._links) == {watched, closed}
    monkeypatch.setattr(ds.time, "time", lambda: now + 1000)
    ds.agent_seen(A, "b")
    ds.agent_seen(B, "b", [])
    assert set(ds._links) == {watched, closed}
    ds.agent_seen(A, "b", [watched])
    assert set(ds._links) == {watched} and len(oc._entries) == 1
    users.set_disabled("ann", True)
    assert oc.check() == 1 and wait_until(ds._queue.idle)
    assert list(agents.sent[0][1]["links"]) == [watched]
