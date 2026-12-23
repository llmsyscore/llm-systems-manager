"""#1488: a cut-off stream ends with an error event; #1489(b): a host slow to start fails over."""
import threading
import time
import types

import pytest
import requests
from flask import Flask

import gateway

A1 = {"agent_id": "a1", "hostname": "h1"}
A2 = {"agent_id": "a2", "hostname": "h2"}
_DATA = b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n'
_DROPPED = b'data: {"error": {"message": "upstream dropped", "type": "upstream", "code": 502}}\n\n'
_STALLED = b'data: {"error": {"message": "upstream stalled", "type": "upstream", "code": 502}}\n\n'
_ROLE = b'data: {"choices":[{"delta":{"role":"assistant","content":""}}]}\n\n'
_BLOCK = 3.0  # fake upstreams block this long unless the gateway closes them
_FAST = 2.0  # a step the gateway ends itself must finish well within this


class _Up:
    """Fake SSE upstream: waits delay_s, yields chunks, then waits on an Event up to block_s,
    then raises fail."""

    def __init__(self, chunks=(), fail=None, block_s=0.0, close_releases=True, delay_s=0.0):
        self.status_code = 200
        self.headers = {"content-type": "text/event-stream"}
        self._chunks, self._fail, self._block_s = list(chunks), fail, block_s
        self._close_releases = close_releases
        self.released, self.finished = threading.Event(), threading.Event()
        self.closed = False
        self.shutdowns = 0
        self.raw = types.SimpleNamespace(shutdown=self._shutdown)
        self.probe = None
        self._delay_s = delay_s

    def _shutdown(self):
        self.shutdowns += 1
        self.released.set()

    def _items(self):
        try:
            if self._delay_s:
                threading.Event().wait(self._delay_s)
            yield from self._chunks
            if self.probe is not None:
                self.probe()
            if self._block_s:
                self.released.wait(self._block_s)
            if self._fail is not None:
                raise self._fail
        finally:
            self.finished.set()

    def iter_content(self, chunk_size=None):
        return self._items()

    def iter_lines(self, decode_unicode=True):
        return self._items()

    def close(self):
        self.closed = True
        if self._close_releases:
            self.released.set()


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    monkeypatch.setattr(gateway, "_cooldown", {})
    monkeypatch.setattr(gateway, "_affinity", gateway.OrderedDict())
    monkeypatch.setattr(gateway.gateway_usage, "_inflight", {})
    monkeypatch.setattr(gateway, "_gw_cfg", lambda: types.SimpleNamespace(
        cooldown_s=30.0, stall_timeout_s=0.2, first_token_timeout_s=0.2, read_timeout_s=0.4,
        usage_probe=True))
    monkeypatch.setattr(gateway, "_gw_enabled", lambda: True)
    monkeypatch.setattr(gateway, "_provider_for_model", lambda m: "llama")
    errors = []
    monkeypatch.setattr(gateway.gateway_usage, "record_error", lambda now=None: errors.append(1))
    counts = []
    monkeypatch.setattr(gateway.forecast_wiring, "count_gateway", lambda m, k: counts.append(k))
    pool = {"taken": 0, "freed": 0}
    monkeypatch.setattr(gateway.stream_pool.POOL, "try_acquire",
                        lambda: pool.__setitem__("taken", pool["taken"] + 1) or True)
    monkeypatch.setattr(gateway.stream_pool.POOL, "release",
                        lambda: pool.__setitem__("freed", pool["freed"] + 1))
    return types.SimpleNamespace(errors=errors, counts=counts, pool=pool)


def _client(monkeypatch, cands, dial):
    monkeypatch.setattr(gateway, "_candidates", lambda m, a, p="llama", **kw: list(cands))
    monkeypatch.setattr(gateway, "_dial_stream", dial)
    app = Flask(__name__)
    gateway.register_routes(app, types.SimpleNamespace())
    return app.test_client()


def _post(client):
    return client.post("/api/gateway/v1/chat/completions",
                       json={"model": "m", "stream": True, "messages": [{"role": "user", "content": "q"}]})


def test_mid_stream_drop_ends_with_one_error_event(monkeypatch, _cfg):
    up = _Up([_DATA], fail=requests.exceptions.ConnectionError("reset"))
    r = _post(_client(monkeypatch, [A1], lambda a, p, b: up))
    body = r.get_data()
    assert r.status_code == 200 and body == _DATA + _DROPPED
    assert _cfg.errors == [1] and up.closed
    r.close()
    assert _cfg.pool["taken"] == _cfg.pool["freed"] == 1


def test_stall_after_first_chunk_ends_with_error_event(monkeypatch, _cfg):
    up = _Up([_DATA], block_s=_BLOCK)
    c = _client(monkeypatch, [A1], lambda a, p, b: up)
    t = time.monotonic()
    body = _post(c).get_data()
    assert time.monotonic() - t < _FAST
    assert body == _DATA + _STALLED and _cfg.errors == [1]
    assert up.finished.wait(_FAST) and up.closed


def test_keepalives_do_not_reset_the_stall_timer(monkeypatch, _cfg):
    monkeypatch.setattr(gateway.proxies, "_STREAM_KEEPALIVE_S", 0.02)
    monkeypatch.setattr(gateway, "_gw_cfg", lambda: types.SimpleNamespace(
        stall_timeout_s=0.3, first_token_timeout_s=0.2))
    up = _Up([_DATA], block_s=_BLOCK)
    body = _post(_client(monkeypatch, [A1], lambda a, p, b: up)).get_data()
    assert b": ka\n\n" in body and body.endswith(_STALLED)


def test_error_event_starts_on_a_new_event_after_a_partial_line():
    assert gateway._cut_event("upstream dropped", b'{"a"') == b"\n\n" + _DROPPED
    assert gateway._cut_event("upstream dropped", b"x\n") == b"\n" + _DROPPED
    assert gateway._cut_event("upstream dropped", b"\n\n") == _DROPPED


def test_clean_end_is_relayed_unchanged(monkeypatch, _cfg):
    up = _Up([b": hello\n\n", _DATA, b"data: [DONE]\n\n"])
    r = _post(_client(monkeypatch, [A1], lambda a, p, b: up))
    assert r.get_data() == b": hello\n\n" + _DATA + b"data: [DONE]\n\n"
    assert _cfg.errors == [] and gateway._cooldown == {}


def test_usage_tap_still_records_before_a_drop(monkeypatch, _cfg):
    monkeypatch.setattr(gateway, "_provider_for_model", lambda m: "lms")
    seen = []
    monkeypatch.setattr(gateway.gateway_usage, "record", lambda aid, p, g, model=None: seen.append((aid, p, g)))
    usage = b'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":7}}\n\n'
    up = _Up([_DATA, usage], fail=requests.exceptions.ConnectionError("reset"))
    body = _post(_client(monkeypatch, [A1], lambda a, p, b: up)).get_data()
    assert body.endswith(_DROPPED) and ("a1", 5, 7) in seen


def test_silent_host_fails_over_to_the_next(monkeypatch, _cfg):
    silent = _Up([b": ping\n\n"], block_s=_BLOCK, close_releases=False)
    good = _Up([_DATA, b"data: [DONE]\n\n"])
    r = _post(_client(monkeypatch, [A1, A2], lambda a, p, b: silent if a is A1 else good))
    body = r.get_data()
    assert r.status_code == 200 and r.headers["X-Proxied-To"] == "a2@h2"
    assert body == _DATA + b"data: [DONE]\n\n"
    assert set(gateway._cooldown) == {"a1"} and "timeouts" in _cfg.counts
    assert silent.closed and silent.shutdowns == 1 and silent.finished.wait(_FAST)
    r.close()
    assert _cfg.pool["taken"] == _cfg.pool["freed"] == 1


def test_data_line_split_across_chunks_counts_as_first_token():
    up = _Up([b": c\n\nda", b'ta: {"x":1}', b"\n\n"], block_s=_BLOCK)
    drain = gateway._Drain(lambda: up.iter_content(), up, "/p")
    head, got = gateway._await_first_data(drain, _FAST)
    drain.close()
    assert got == "data" and head == [b": c\n\nda", b'ta: {"x":1}', b"\n\n"]
    assert up.finished.wait(_FAST)


def test_every_host_silent_is_504_timeout(monkeypatch, _cfg):
    ups = {"a1": _Up(block_s=_BLOCK), "a2": _Up(block_s=_BLOCK)}
    r = _post(_client(monkeypatch, [A1, A2], lambda a, p, b: ups[a["agent_id"]]))
    assert r.status_code == 504 and r.get_json()["error"]["type"] == "timeout"
    assert _cfg.pool["taken"] == _cfg.pool["freed"] == 1
    assert all(u.closed and u.finished.wait(_FAST) for u in ups.values())


def test_silent_plus_unreachable_stays_503(monkeypatch, _cfg):
    silent = _Up(block_s=_BLOCK)
    r = _post(_client(monkeypatch, [A1, A2], lambda a, p, b: silent if a is A1 else None))
    assert r.status_code == 503 and r.get_json()["error"]["type"] == "unavailable"


def test_drop_before_first_data_fails_over(monkeypatch, _cfg):
    broken = _Up(fail=requests.exceptions.ConnectionError("reset"))
    good = _Up([_DATA])
    r = _post(_client(monkeypatch, [A1, A2], lambda a, p, b: broken if a is A1 else good))
    assert r.status_code == 200 and r.headers["X-Proxied-To"] == "a2@h2" and r.get_data() == _DATA
    assert set(gateway._cooldown) == {"a1"}


def test_in_process_stall_raises_upstream_error(monkeypatch, _cfg):
    up = _Up(['data: {"choices":[{"delta":{"content":"a"}}]}'], block_s=_BLOCK)
    monkeypatch.setattr(gateway, "_candidates", lambda *a, **k: [A1])
    monkeypatch.setattr(gateway, "_dial_stream", lambda a, p, b, read_timeout=None: up)
    gen = gateway.complete_stream({"model": "m", "messages": []}, label="tower")
    assert next(gen)["choices"][0]["delta"]["content"] == "a"
    t = time.monotonic()
    with pytest.raises(gateway.GatewayError) as ei:
        next(gen)
    assert time.monotonic() - t < _FAST
    assert (ei.value.status, ei.value.err_type, str(ei.value)) == (502, "upstream", "upstream stalled")
    assert _cfg.errors == [1] and up.finished.wait(_FAST)


def test_in_process_first_chunk_wait_uses_the_read_timeout(monkeypatch, _cfg):
    up = _Up(block_s=_BLOCK)
    monkeypatch.setattr(gateway, "_candidates", lambda *a, **k: [A1])
    monkeypatch.setattr(gateway, "_dial_stream", lambda a, p, b, read_timeout=None: up)
    t = time.monotonic()
    with pytest.raises(gateway.GatewayError) as ei:
        list(gateway.complete_stream({"model": "m", "messages": []}, label="tower", read_timeout=0.2))
    assert time.monotonic() - t < _FAST
    assert (ei.value.status, ei.value.err_type) == (504, "timeout")
    assert up.finished.wait(_FAST)


def _cut(message):
    return gateway._cut_event(message, b"\n\n")


def test_host_is_in_flight_during_the_wait_and_not_after(monkeypatch, _cfg):
    inflight = gateway.gateway_usage.inflight
    seen = {}
    silent = _Up([b": ping\n\n"], block_s=_BLOCK)
    silent.probe = lambda: seen.setdefault("a1", inflight("a1"))
    good = _Up([_DATA])
    r = _post(_client(monkeypatch, [A1, A2], lambda a, p, b: silent if a is A1 else good))
    assert r.status_code == 200 and seen == {"a1": 1}
    assert inflight("a1") == 0 and inflight("a2") == 1
    r.get_data()
    r.close()
    assert inflight("a2") == 0


def test_lifetime_cap_ends_with_error_event(monkeypatch, _cfg):
    monkeypatch.setattr(gateway.proxies, "_STREAM_OP_MAX_LIFETIME_S", 0.1)
    up = _Up([_DATA], block_s=_BLOCK)
    body = _post(_client(monkeypatch, [A1], lambda a, p, b: up)).get_data()
    assert body == _DATA + _cut("stream lifetime exceeded") and _cfg.errors == [1]


def test_keepalive_only_between_lines(monkeypatch, _cfg):
    monkeypatch.setattr(gateway.proxies, "_STREAM_KEEPALIVE_S", 0.02)
    monkeypatch.setattr(gateway, "_gw_cfg", lambda: types.SimpleNamespace(
        stall_timeout_s=0.3, first_token_timeout_s=0.2))
    for partial in (b'data: {"choices":[{"delta":{"content":"x"}}]}\ndata: {"a":', _DATA[:-1]):
        up = _Up([partial], block_s=_BLOCK)
        body = _post(_client(monkeypatch, [A1], lambda a, p, b: up)).get_data()
        assert b": ka" not in body and body.startswith(partial) and body.endswith(_STALLED)
    up = _Up([_DATA], block_s=_BLOCK)
    body = _post(_client(monkeypatch, [A1], lambda a, p, b: up)).get_data()
    assert body.startswith(_DATA + b": ka\n\n") and body.endswith(b": ka\n\n" + _STALLED)


def test_clean_end_before_any_data_fails_over(monkeypatch, _cfg):
    empty = _Up([b": hi\n\n"])
    good = _Up([_DATA])
    r = _post(_client(monkeypatch, [A1, A2], lambda a, p, b: empty if a is A1 else good))
    assert r.status_code == 200 and r.headers["X-Proxied-To"] == "a2@h2" and r.get_data() == _DATA
    assert set(gateway._cooldown) == {"a1"} and empty.closed


def test_client_disconnect_mid_stream_frees_everything(monkeypatch, _cfg):
    monkeypatch.setattr(gateway, "_gw_cfg", lambda: types.SimpleNamespace(
        stall_timeout_s=10.0, first_token_timeout_s=0.2))
    up = _Up([_DATA], block_s=_BLOCK, close_releases=False)
    r = _post(_client(monkeypatch, [A1], lambda a, p, b: up))
    assert next(iter(r.response)) == _DATA
    t = time.monotonic()
    r.close()
    assert up.shutdowns == 1 and up.closed and up.finished.wait(_FAST)
    assert time.monotonic() - t < _FAST
    assert _cfg.pool["taken"] == _cfg.pool["freed"] == 1
    assert gateway.gateway_usage.inflight("a1") == 0


def test_single_slow_host_is_served_past_the_first_token_timeout(monkeypatch, _cfg):
    monkeypatch.setattr(gateway, "_gw_cfg", lambda: types.SimpleNamespace(
        stall_timeout_s=1.0, first_token_timeout_s=0.2, read_timeout_s=_FAST))
    slow = _Up([_DATA], delay_s=0.5)
    r = _post(_client(monkeypatch, [A1], lambda a, p, b: slow))
    assert r.status_code == 200 and r.get_data() == _DATA and gateway._cooldown == {}


def test_first_of_two_slow_hosts_is_cut_at_the_first_token_timeout(monkeypatch, _cfg):
    monkeypatch.setattr(gateway, "_gw_cfg", lambda: types.SimpleNamespace(
        stall_timeout_s=1.0, first_token_timeout_s=0.2, read_timeout_s=_FAST, cooldown_s=30.0))
    ups = {"a1": _Up([_DATA], delay_s=0.5), "a2": _Up([_DATA], delay_s=0.5)}
    r = _post(_client(monkeypatch, [A1, A2], lambda a, p, b: ups[a["agent_id"]]))
    assert r.status_code == 200 and r.headers["X-Proxied-To"] == "a2@h2" and r.get_data() == _DATA
    assert set(gateway._cooldown) == {"a1"}


def test_role_only_first_delta_is_not_the_first_token(monkeypatch, _cfg):
    quiet = _Up([_ROLE], block_s=_BLOCK)
    good = _Up([_DATA])
    r = _post(_client(monkeypatch, [A1, A2], lambda a, p, b: quiet if a is A1 else good))
    assert r.headers["X-Proxied-To"] == "a2@h2" and r.get_data() == _DATA
    up = _Up([_ROLE, _DATA])
    r = _post(_client(monkeypatch, [A1, A2], lambda a, p, b: up))
    assert r.headers["X-Proxied-To"] == "a1@h1" and r.get_data() == _ROLE + _DATA


@pytest.mark.parametrize("obj,starts", [
    ({"choices": [{"delta": {"role": "assistant", "content": ""}}]}, False),
    ({"choices": [{"delta": {"role": "assistant"}}]}, False),
    ({"choices": [{"text": ""}]}, False),
    ({"choices": [{"delta": {"content": "x"}}]}, True),
    ({"choices": [{"delta": {"reasoning_content": "t"}}]}, True),
    ({"choices": [{"delta": {"reasoning": "t"}}]}, True),
    ({"choices": [{"delta": {"tool_calls": [{"index": 0}]}}]}, True),
    ({"choices": [{"delta": {}, "finish_reason": "stop"}]}, True),
    ({"choices": [{"text": "hi"}]}, True),
    ({"choices": [{"text": "", "finish_reason": "length"}]}, True),
    ({"choices": [], "usage": {"prompt_tokens": 1}}, True),
    ({"error": {"message": "boom"}}, True),
    ({"choices": [{"index": 0, "message": {"content": "x"}}]}, True),
])
def test_starts_answer(obj, starts):
    assert gateway._starts_answer(obj) is starts


def test_non_json_data_line_counts_as_the_first_token():
    assert gateway._line_starts_answer(b"data: [DONE]") is True
    assert gateway._line_starts_answer(b": comment") is False


def test_in_process_role_only_chunk_keeps_the_first_token_wait(monkeypatch, _cfg):
    up = _Up([_ROLE.decode().strip()], block_s=_BLOCK)
    monkeypatch.setattr(gateway, "_candidates", lambda *a, **k: [A1])
    monkeypatch.setattr(gateway, "_dial_stream", lambda a, p, b, read_timeout=None: up)
    gen = gateway.complete_stream({"model": "m", "messages": []}, label="tower", read_timeout=0.2)
    assert next(gen)["choices"][0]["delta"]["role"] == "assistant"
    with pytest.raises(gateway.GatewayError) as ei:
        next(gen)
    assert ei.value.err_type == "timeout" and A1["agent_id"] in gateway._cooldown


@pytest.mark.parametrize("before_first", [True, False])
def test_in_process_chunked_encoding_error_maps_like_a_drop(monkeypatch, _cfg, before_first):
    lines = [] if before_first else ['data: {"choices":[{"delta":{"content":"a"}}]}']
    up = _Up(lines, fail=requests.exceptions.ChunkedEncodingError("bad chunk"))
    monkeypatch.setattr(gateway, "_candidates", lambda *a, **k: [A1])
    monkeypatch.setattr(gateway, "_dial_stream", lambda a, p, b, read_timeout=None: up)
    gen = gateway.complete_stream({"model": "m", "messages": []}, label="tower")
    if not before_first:
        assert next(gen)["choices"][0]["delta"]["content"] == "a"
    with pytest.raises(gateway.GatewayError) as ei:
        next(gen)
    expected = (504, "timeout") if before_first else (502, "upstream")
    assert (ei.value.status, ei.value.err_type) == expected


@pytest.mark.parametrize("reply, status", [(200, 200), (400, 400), (None, 503), (502, 503)])
def test_non_stream_holds_one_slot_and_frees_it(monkeypatch, _cfg, reply, status):
    """#1513: a non-streaming completion takes one pool slot across all its hosts."""
    held = []

    def forward(agent, path, body):
        held.append(_cfg.pool["taken"] - _cfg.pool["freed"])
        if reply is None:
            return None, "down"
        return types.SimpleNamespace(status_code=reply, content=b"{}",
                                     headers={"content-type": "application/json"}), None
    c = _client(monkeypatch, [A1, A2], lambda a, p, b: None)
    monkeypatch.setattr(gateway, "_forward_json", forward)
    r = c.post("/api/gateway/v1/chat/completions", json={"model": "m", "messages": []})
    assert r.status_code == status and set(held) == {1}
    assert _cfg.pool["taken"] == _cfg.pool["freed"] == 1


def test_non_stream_frees_its_slot_when_the_forward_raises(monkeypatch, _cfg):
    c = _client(monkeypatch, [A1], lambda a, p, b: None)

    def boom(*a):
        raise RuntimeError("x")
    monkeypatch.setattr(gateway, "_forward_json", boom)
    assert c.post("/api/gateway/v1/chat/completions", json={"model": "m"}).status_code == 500
    assert _cfg.pool["taken"] == _cfg.pool["freed"] == 1


def test_stream_holds_its_slot_while_waiting_for_the_host(monkeypatch, _cfg):
    held = []

    def dial(a, p, b):
        held.append(_cfg.pool["taken"] - _cfg.pool["freed"])
        return None
    assert _post(_client(monkeypatch, [A1, A2], dial)).status_code == 503
    assert held == [1, 1] and _cfg.pool["taken"] == _cfg.pool["freed"] == 1


def test_no_candidates_takes_no_slot(monkeypatch, _cfg):
    assert _post(_client(monkeypatch, [], lambda a, p, b: None)).status_code == 404
    assert _cfg.pool == {"taken": 0, "freed": 0}


def test_a_failure_after_the_first_token_closes_the_host_and_frees_the_slot(monkeypatch, _cfg):
    def boom(aid):
        raise RuntimeError("x")
    monkeypatch.setattr(gateway, "_note_ok", boom)
    up = _Up([_DATA])
    assert _post(_client(monkeypatch, [A1], lambda a, p, b: up)).status_code == 500
    assert up.closed and gateway.gateway_usage.inflight("a1") == 0
    assert _cfg.pool["taken"] == _cfg.pool["freed"] == 1
