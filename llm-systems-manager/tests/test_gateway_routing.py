"""#1486: _candidates puts the least busy live host first within its group; #1487: failed hosts go last."""
import json
import time
import types

import pytest

import gateway

A1 = {"agent_id": "a1", "hostname": "h1"}
A2 = {"agent_id": "a2", "hostname": "h2"}
_AGENTS = {"a1": A1, "a2": A2}


@pytest.fixture(autouse=True)
def _no_cooldown_leak(monkeypatch):
    monkeypatch.setattr(gateway, "_cooldown", {})
    monkeypatch.setattr(gateway, "_affinity", gateway.OrderedDict())
    monkeypatch.setattr(gateway, "_gw_cfg", lambda: types.SimpleNamespace(cooldown_s=30.0))


def _setup(monkeypatch, *, inflight=None, samples=None, serving=("a1", "a2"),
           pinned=None, dead=()):
    inflight = dict(inflight or {})
    samples = dict(samples or {})
    monkeypatch.setattr(gateway.proxies, "_resolve_target",
                        lambda pk, m, a, allow_pool=True:
                        (_AGENTS[a] if a else (pinned or A1), None))
    monkeypatch.setattr(gateway.agent_registry, "load_agents",
                        lambda: {"global": {"llama_pool": ["a1", "a2"]}})
    monkeypatch.setattr(gateway.agent_registry, "default_agent_id_for", lambda p: None)
    monkeypatch.setattr(gateway.agent_registry, "resolve_agent_by_id",
                        lambda aid, capability=None: _AGENTS.get(aid))
    monkeypatch.setattr(gateway.agent_registry, "agent_liveness",
                        lambda a: "stale" if a["agent_id"] in dead else "live")
    monkeypatch.setattr(gateway.agent_registry, "pinned_agent", lambda p, m: pinned)
    monkeypatch.setattr(gateway, "_serving_agent_ids", lambda p, m: set(serving))
    monkeypatch.setattr(gateway.gateway_usage, "inflight",
                        lambda aid=None: inflight.get(aid, 0))
    monkeypatch.setattr(gateway.provider_state.STORE, "get",
                        lambda p, aid: ({"sample": samples[aid]} if aid in samples else None))


def _ids(model="m", agent=None, advance_rr=True):
    return [a["agent_id"] for a in gateway._candidates(model, agent, advance_rr=advance_rr)]


def test_idle_host_goes_ahead_of_busy_rr_primary(monkeypatch):
    _setup(monkeypatch, inflight={"a1": 1})
    assert _ids() == ["a2", "a1"]


def test_equal_busy_keeps_rr_order(monkeypatch):
    _setup(monkeypatch, inflight={"a1": 1, "a2": 1})
    assert _ids() == ["a1", "a2"]


def test_provider_reported_busy_counts_without_gateway_inflight(monkeypatch):
    _setup(monkeypatch, samples={"a1": {"llama": {"slots_processing": 2}}})
    assert _ids() == ["a2", "a1"]


def test_model_pin_stays_first_when_busier(monkeypatch):
    _setup(monkeypatch, inflight={"a1": 3}, pinned=A1)
    assert _ids() == ["a1", "a2"]


def test_explicit_agent_pick_stays_first_when_busier(monkeypatch):
    _setup(monkeypatch, inflight={"a2": 3})
    assert _ids(agent="a2") == ["a2", "a1"]


def test_non_serving_idle_host_stays_behind_serving_busy_host(monkeypatch):
    _setup(monkeypatch, inflight={"a1": 2}, serving=("a1",))
    assert _ids() == ["a1", "a2"]


def test_busy_lookup_error_falls_back_to_inflight(monkeypatch):
    _setup(monkeypatch, inflight={"a1": 1})

    def boom(p, aid):
        raise RuntimeError("store down")
    monkeypatch.setattr(gateway.provider_state.STORE, "get", boom)
    assert _ids() == ["a2", "a1"]


def test_non_live_idle_host_stays_behind_busy_live_host(monkeypatch):
    _setup(monkeypatch, inflight={"a1": 2}, dead=("a2",))
    assert _ids() == ["a1", "a2"]


def test_busy_orders_live_hosts_without_model(monkeypatch):
    _setup(monkeypatch, inflight={"a1": 1}, serving=())
    assert _ids(model=None) == ["a2", "a1"]


def test_listing_call_keeps_pool_order_when_first_host_busier(monkeypatch):
    _setup(monkeypatch, inflight={"a1": 3})
    assert _ids(advance_rr=False) == ["a1", "a2"]


# #1487: a host that just failed goes to the back of the line for cooldown_s.
class _Resp:
    def __init__(self, status, payload=None):
        self.status_code = status
        self.content = json.dumps(payload or {}).encode()
        self.headers = {"content-type": "application/json"}

    def json(self):
        return json.loads(self.content)

    def close(self):
        pass


def _replies(monkeypatch, by_aid):
    calls = []

    def fwd(agent, path, body):
        calls.append(agent["agent_id"])
        r = by_aid[agent["agent_id"]]
        return (None, "unreachable") if r is None else (r, None)
    monkeypatch.setattr(gateway, "_forward_json", fwd)
    monkeypatch.setattr(gateway, "_gw_enabled", lambda: True)
    return calls


def _complete():
    return gateway.complete_json({"model": "m", "messages": []}, label="t", provider="llama")


def _clock(monkeypatch, t):
    monkeypatch.setattr(gateway, "time", types.SimpleNamespace(
        monotonic=lambda: t, perf_counter=time.perf_counter, time=time.time))


def test_unreachable_host_goes_last_on_next_request(monkeypatch):
    _setup(monkeypatch)
    calls = _replies(monkeypatch, {"a1": None, "a2": _Resp(200)})
    _complete()
    assert calls == ["a1", "a2"]
    assert _ids() == ["a2", "a1"]


def test_502_marks_host_cooling(monkeypatch):
    _setup(monkeypatch)
    _replies(monkeypatch, {"a1": _Resp(502), "a2": _Resp(200)})
    _complete()
    assert _ids() == ["a2", "a1"]


def test_relayed_4xx_does_not_mark_host(monkeypatch):
    _setup(monkeypatch)
    _replies(monkeypatch, {"a1": _Resp(400), "a2": _Resp(200)})
    with pytest.raises(gateway.GatewayError):
        _complete()
    assert _ids() == ["a1", "a2"]


def test_cooldown_expires_after_cooldown_s(monkeypatch):
    _setup(monkeypatch)
    _clock(monkeypatch, 1000.0)
    gateway._note_failed("a1")
    _clock(monkeypatch, 1029.0)
    assert _ids() == ["a2", "a1"]
    _clock(monkeypatch, 1031.0)
    assert _ids() == ["a1", "a2"]
    assert "a1" not in gateway._cooldown


def test_success_clears_cooldown(monkeypatch):
    _setup(monkeypatch)
    gateway._note_failed("a1")
    calls = _replies(monkeypatch, {"a1": _Resp(200), "a2": _Resp(503)})
    _complete()
    assert calls == ["a2", "a1"]
    assert _ids() == ["a1", "a2"]


def test_every_host_cooling_still_lists_all(monkeypatch):
    _setup(monkeypatch)
    gateway._note_failed("a1")
    gateway._note_failed("a2")
    assert sorted(_ids()) == ["a1", "a2"]


def test_cooling_pinned_host_goes_back(monkeypatch):
    _setup(monkeypatch, pinned=A1)
    gateway._note_failed("a1")
    assert _ids() == ["a2", "a1"]


def test_cooling_serving_host_stays_ahead_of_non_serving(monkeypatch):
    _setup(monkeypatch, serving=("a1",))
    gateway._note_failed("a1")
    assert _ids() == ["a1", "a2"]


def test_cooling_pinned_serving_host_stays_ahead_of_non_serving(monkeypatch):
    _setup(monkeypatch, serving=("a1",), pinned=A1)
    gateway._note_failed("a1")
    assert _ids() == ["a1", "a2"]


def test_cooling_live_host_stays_ahead_of_non_live(monkeypatch):
    _setup(monkeypatch, dead=("a2",))
    gateway._note_failed("a1")
    assert _ids() == ["a1", "a2"]


def test_listing_call_ignores_cooldown(monkeypatch):
    _setup(monkeypatch)
    gateway._note_failed("a1")
    assert _ids(advance_rr=False) == ["a1", "a2"]


def test_cooldown_zero_disables(monkeypatch):
    _setup(monkeypatch)
    monkeypatch.setattr(gateway, "_gw_cfg", lambda: types.SimpleNamespace(cooldown_s=0))
    _replies(monkeypatch, {"a1": None, "a2": _Resp(200)})
    _complete()
    assert gateway._cooldown == {}
    assert _ids() == ["a1", "a2"]


def test_stream_unreachable_marks_and_first_chunk_clears(monkeypatch):
    _setup(monkeypatch)
    gateway._note_failed("a2")
    lines = ['data: {"choices":[{"delta":{"content":"x"}}]}', "data: [DONE]"]

    class _Up(_Resp):
        def __init__(self):
            super().__init__(200)
            self.headers = {"content-type": "text/event-stream"}

        def iter_lines(self, decode_unicode=True):
            return iter(lines)

    monkeypatch.setattr(gateway, "_gw_enabled", lambda: True)
    monkeypatch.setattr(gateway, "_dial_stream",
                        lambda agent, path, body, read_timeout=None:
                        None if agent["agent_id"] == "a1" else _Up())
    out = list(gateway.complete_stream({"model": "m", "messages": []}, label="t", provider="llama"))
    assert len(out) == 1
    assert _ids() == ["a2", "a1"]


def test_note_failed_drops_expired_entries(monkeypatch):
    _clock(monkeypatch, 1000.0)
    gateway._note_failed("gone")
    _clock(monkeypatch, 1100.0)
    gateway._note_failed("a1")
    assert gateway._cooldown == {"a1": 1130.0}


class _Upstream:
    def __init__(self, status=200, ctype="text/event-stream"):
        self.status_code = status
        self.headers = {"content-type": ctype}
        self.content = b"{}"
        self.closed = False

    def iter_content(self, chunk_size=None):
        yield from [b"data: [DONE]\n\n"]

    def close(self):
        self.closed = True


def _client(monkeypatch, cands, dial):
    from flask import Flask
    monkeypatch.setattr(gateway, "_gw_enabled", lambda: True)
    monkeypatch.setattr(gateway, "_provider_for_model", lambda m: "llama")
    monkeypatch.setattr(gateway, "_candidates", lambda m, a, p="llama", **kw: list(cands))
    monkeypatch.setattr(gateway, "_dial_stream", dial)
    app = Flask(__name__)
    gateway.register_routes(app, types.SimpleNamespace())
    return app.test_client()


def _post(client, stream):
    return client.post("/api/gateway/v1/chat/completions", json={"model": "m", "stream": stream})


def test_stream_pool_capacity_503_marks_nothing(monkeypatch):
    up = _Upstream()
    c = _client(monkeypatch, [A1], lambda a, p, b: up)
    monkeypatch.setattr(gateway.stream_pool.POOL, "try_acquire", lambda: False)
    assert _post(c, True).status_code == 503
    assert gateway._cooldown == {}


def test_handle_completion_unreachable_marks_host(monkeypatch):
    c = _client(monkeypatch, [A1, A2], lambda a, p, b: None)
    _replies(monkeypatch, {"a1": None, "a2": _Resp(200)})
    assert _post(c, False).status_code == 200
    assert set(gateway._cooldown) == {"a1"}


def test_stream_from_unreachable_and_502_mark_handed_off_clears(monkeypatch):
    gateway._note_failed("a2")
    dial = {"a1": None, "a2": _Upstream(502)}
    c = _client(monkeypatch, [A1, A2], lambda a, p, b: dial[a["agent_id"]])
    assert _post(c, True).status_code == 503
    assert set(gateway._cooldown) == {"a1", "a2"}
    dial["a2"] = _Upstream()
    r = _post(c, True)
    assert r.status_code == 200 and b"[DONE]" in r.get_data()
    assert set(gateway._cooldown) == {"a1"}


# #1489(a): a conversation goes back to the host that served its earlier turns.
_T1 = {"model": "m", "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]}
_T2 = {"model": "m", "messages": _T1["messages"] + [{"role": "assistant", "content": "a"},
                                                    {"role": "user", "content": "q2"}]}


def _aff_ids(body, agent=None, label="t"):
    return [a["agent_id"] for a in gateway._candidates("m", agent, affinity=gateway._AffinityKey(body, label))]


def _remember(aid, body=_T1, label="t"):
    ak = gateway._AffinityKey(body, label)
    ak()
    gateway._affinity_note("llama", "m", ak, aid)


def test_affinity_key_same_across_turns_and_none_without_user():
    assert gateway._affinity_key(_T1) == gateway._affinity_key(_T2)
    assert gateway._affinity_key(_T1) != gateway._affinity_key(
        {"messages": [{"role": "user", "content": "other"}]})
    assert gateway._affinity_key({"messages": [{"role": "system", "content": "s"}]}) is None
    assert gateway._affinity_key({"messages": []}) is None
    assert gateway._affinity_key({"prompt": "x"}) is None


def test_affinity_key_skips_non_dict_entries():
    body = {"messages": ["junk", None, {"role": "user", "content": "q"}]}
    assert gateway._affinity_key(body) is not None
    assert gateway._affinity_key({"messages": ["junk", 3]}) is None


def test_affinity_key_none_for_non_serialisable_content():
    assert gateway._affinity_key({"messages": [{"role": "user", "content": object()}]}) is None
    loop = {"role": "user"}
    loop["content"] = loop
    assert gateway._affinity_key({"messages": [loop]}) is None


def test_affinity_key_differs_by_caller_label():
    assert gateway._affinity_key(_T1, "key-a") != gateway._affinity_key(_T1, "key-b")
    assert gateway._affinity_key(_T1, "key-a") == gateway._affinity_key(_T2, "key-a")


def test_other_caller_does_not_share_sticky_host(monkeypatch):
    _setup(monkeypatch)
    _remember("a2", label="key-a")
    assert _aff_ids(_T2, label="key-a") == ["a2", "a1"]
    assert _aff_ids(_T2, label="key-b") == ["a1", "a2"]


def test_turn_two_lands_on_turn_one_host(monkeypatch):
    _setup(monkeypatch)
    calls = _replies(monkeypatch, {"a1": _Resp(503), "a2": _Resp(200)})
    gateway.complete_json(_T1, label="t", provider="llama")
    assert calls == ["a1", "a2"]
    gateway._note_ok("a1")
    assert _aff_ids(_T2) == ["a2", "a1"]


def test_busier_remembered_host_loses_to_idle(monkeypatch):
    _setup(monkeypatch, inflight={"a2": 1})
    _remember("a2")
    assert _aff_ids(_T2) == ["a1", "a2"]


def test_equally_busy_remembered_host_wins(monkeypatch):
    _setup(monkeypatch, inflight={"a1": 1, "a2": 1})
    _remember("a2")
    assert _aff_ids(_T2) == ["a2", "a1"]


def test_cooling_remembered_host_skipped(monkeypatch):
    _setup(monkeypatch)
    _remember("a1")
    gateway._note_failed("a1")
    assert _aff_ids(_T2) == ["a2", "a1"]


def test_non_live_remembered_host_skipped(monkeypatch):
    _setup(monkeypatch, dead=("a2",))
    _remember("a2")
    assert _aff_ids(_T2) == ["a1", "a2"]


def test_non_serving_remembered_host_skipped(monkeypatch):
    _setup(monkeypatch, serving=("a1",))
    _remember("a2")
    assert _aff_ids(_T2) == ["a1", "a2"]


def _three(monkeypatch, **kw):
    monkeypatch.setitem(_AGENTS, "a3", {"agent_id": "a3", "hostname": "h3"})
    _setup(monkeypatch, **kw)
    monkeypatch.setattr(gateway.agent_registry, "load_agents",
                        lambda: {"global": {"llama_pool": ["a1", "a2", "a3"]}})
    monkeypatch.setattr(gateway, "_serving_agent_ids", lambda p, m: {"a1", "a2", "a3"})


def test_pin_and_pick_still_win_over_affinity(monkeypatch):
    _three(monkeypatch, pinned=A1)
    _remember("a3")
    assert _aff_ids(_T2) == ["a1", "a3", "a2"]
    assert _aff_ids(_T2, agent="a2")[:2] == ["a2", "a3"]


def test_busy_explicit_primary_not_compared_against_remembered_host(monkeypatch):
    _three(monkeypatch, pinned=A1, inflight={"a3": 1, "a2": 1})
    _remember("a3")
    assert _aff_ids(_T2) == ["a1", "a3", "a2"]


def test_pin_that_is_remembered_host_stays_first(monkeypatch):
    _setup(monkeypatch, pinned=A2, inflight={"a2": 3})
    _remember("a2")
    assert _aff_ids(_T2) == ["a2", "a1"]


def test_expired_affinity_ignored(monkeypatch):
    _setup(monkeypatch)
    _clock(monkeypatch, 1000.0)
    _remember("a2")
    _clock(monkeypatch, 1000.0 + gateway._AFFINITY_TTL_S - 1)
    assert _aff_ids(_T2) == ["a2", "a1"]
    _clock(monkeypatch, 1000.0 + gateway._AFFINITY_TTL_S + 1)
    assert _aff_ids(_T2) == ["a1", "a2"]
    assert len(gateway._affinity) == 0


def test_listing_call_ignores_affinity(monkeypatch):
    _setup(monkeypatch)
    _remember("a2")
    ids = [a["agent_id"] for a in gateway._candidates(
        "m", None, advance_rr=False, affinity=gateway._AffinityKey(_T2, "t"))]
    assert ids == ["a1", "a2"]


def test_no_key_computed_with_single_live_candidate(monkeypatch):
    _setup(monkeypatch, dead=("a2",))
    computed = []
    real = gateway._affinity_key
    monkeypatch.setattr(gateway, "_affinity_key", lambda b, l="": computed.append(1) or real(b, l))
    _replies(monkeypatch, {"a1": _Resp(200), "a2": _Resp(200)})
    gateway.complete_json(_T1, label="t", provider="llama")
    assert computed == [] and len(gateway._affinity) == 0
    monkeypatch.setattr(gateway, "_affinity_key", lambda b, l="": computed.append(1) or real(b, l))
    _setup(monkeypatch)
    gateway.complete_json(_T1, label="t", provider="llama")
    assert computed == [1] and len(gateway._affinity) == 1


def test_affinity_lru_stays_bounded(monkeypatch):
    monkeypatch.setattr(gateway, "_AFFINITY_MAX", 4)
    for i in range(10):
        _remember("a1", body={"messages": [{"role": "user", "content": f"k{i}"}]})
    assert len(gateway._affinity) == 4
    assert gateway._affinity_get("llama", "m", gateway._affinity_key(
        {"messages": [{"role": "user", "content": "k9"}]}, "t")) == "a1"
    assert gateway._affinity_get("llama", "m", gateway._affinity_key(
        {"messages": [{"role": "user", "content": "k0"}]}, "t")) is None


def _real_candidates(monkeypatch, dial):
    c = _client(monkeypatch, [], dial)
    monkeypatch.setattr(gateway, "_candidates", _ORIG_CANDIDATES)
    return c


_ORIG_CANDIDATES = gateway._candidates


def test_stream_handoff_records_affinity(monkeypatch):
    _setup(monkeypatch)
    c = _real_candidates(monkeypatch, lambda a, p, b: _Upstream() if a["agent_id"] == "a2" else None)
    r = c.post("/api/gateway/v1/chat/completions", json={**_T1, "stream": True})
    assert r.status_code == 200
    r.get_data()
    assert [v[0] for v in gateway._affinity.values()] == ["a2"]


def test_completions_sub_records_no_affinity(monkeypatch):
    _setup(monkeypatch)
    c = _real_candidates(monkeypatch, lambda a, p, b: None)
    _replies(monkeypatch, {"a1": _Resp(200), "a2": _Resp(200)})
    r = c.post("/api/gateway/v1/completions", json={**_T1})
    assert r.status_code == 200
    assert len(gateway._affinity) == 0
