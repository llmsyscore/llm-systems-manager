"""#924: Flask-free gateway completions used by Tower."""
from __future__ import annotations

import json
import logging
import types

import pytest

import gateway
import gateway_usage

AGENT = {"agent_id": "a" * 32, "hostname": "box", "token": "t"}


class _Resp:
    def __init__(self, status, payload=None, lines=None, ctype="application/json"):
        self.status_code = status
        self.content = json.dumps(payload or {}).encode()
        self.headers = {"content-type": ctype}
        self._lines = lines or []
    def json(self): return json.loads(self.content)
    def iter_lines(self, decode_unicode=True): return iter(self._lines)
    def close(self): pass


@pytest.fixture(autouse=True)
def _enabled(monkeypatch):
    monkeypatch.setattr(gateway, "_gw_enabled", lambda: True)
    monkeypatch.setattr(gateway, "_provider_for_model", lambda m: "llama")
    monkeypatch.setattr(gateway, "_candidates", lambda *a, **k: [AGENT])


def test_complete_json_returns_upstream_payload_and_counts_usage(monkeypatch):
    payload = {"choices": [{"message": {"content": "hi"}}], "usage": {"prompt_tokens": 3, "completion_tokens": 2}}
    monkeypatch.setattr(gateway, "_forward_json", lambda agent, path, body: (_Resp(200, payload), None))
    seen = {}
    monkeypatch.setattr(gateway_usage, "client_record", lambda key, p, g: seen.update({"key": key, "p": p, "g": g}))
    out = gateway.complete_json({"model": "m", "messages": []}, label="tower")
    assert out["choices"][0]["message"]["content"] == "hi"
    assert seen["key"][0] == "tower" and (seen["p"], seen["g"]) == (3, 2)


def test_complete_json_fails_over_then_raises(monkeypatch):
    monkeypatch.setattr(gateway, "_candidates", lambda *a, **k: [AGENT, dict(AGENT, agent_id="b" * 32)])
    calls = []
    def fwd(agent, path, body):
        calls.append(agent["agent_id"][0]); return (_Resp(503), None)
    monkeypatch.setattr(gateway, "_forward_json", fwd)
    with pytest.raises(gateway.GatewayError) as ei:
        gateway.complete_json({"model": "m", "messages": []}, label="tower")
    assert ei.value.status == 503 and calls == ["a", "b"]


def test_complete_json_no_backend_is_404(monkeypatch):
    monkeypatch.setattr(gateway, "_candidates", lambda *a, **k: [])
    with pytest.raises(gateway.GatewayError) as ei:
        gateway.complete_json({"model": "m", "messages": []}, label="tower")
    assert ei.value.status == 404 and ei.value.err_type == "no_backend"


def test_complete_stream_yields_chunks_until_done(monkeypatch):
    lines = ['data: {"choices":[{"delta":{"content":"a"}}]}', '', 'data: {"choices":[{"delta":{"content":"b"}}],"usage":{"prompt_tokens":1,"completion_tokens":2}}', 'data: [DONE]']
    monkeypatch.setattr(gateway, "_dial_stream", lambda agent, path, body, read_timeout=None: _Resp(200, lines=lines, ctype="text/event-stream"))
    chunks = list(gateway.complete_stream({"model": "m", "messages": [], "stream": True}, label="tower"))
    assert [c["choices"][0]["delta"]["content"] for c in chunks] == ["a", "b"]


def test_complete_stream_non_stream_upstream_error_raises(monkeypatch):
    monkeypatch.setattr(gateway, "_dial_stream", lambda agent, path, body, read_timeout=None: _Resp(400, {"error": {"message": "bad"}}))
    with pytest.raises(gateway.GatewayError) as ei:
        list(gateway.complete_stream({"model": "m", "messages": [], "stream": True}, label="tower"))
    assert ei.value.status == 400


def _sse_lines():
    return ['data: {"choices":[{"delta":{"content":"a"}}]}',
            'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":7}}',
            'data: [DONE]']


def test_complete_stream_injects_the_usage_probe_for_counted_providers(monkeypatch):
    monkeypatch.setattr(gateway, "_provider_for_model", lambda m: "lms")
    monkeypatch.setattr(gateway, "_gw_cfg", lambda: types.SimpleNamespace(usage_probe=True))
    sent = {}
    def dial(agent, path, body, read_timeout=None):
        sent.update(body); return _Resp(200, lines=_sse_lines(), ctype="text/event-stream")
    monkeypatch.setattr(gateway, "_dial_stream", dial)
    recorded = []
    monkeypatch.setattr(gateway_usage, "record", lambda aid, p, g, model=None: recorded.append((aid, p, g)))
    monkeypatch.setattr(gateway_usage, "record_latency", lambda ms: recorded.append(("latency", ms)))
    list(gateway.complete_stream({"model": "m", "messages": []}, label="tower"))
    assert sent["stream"] is True
    assert (AGENT["agent_id"], 5, 7) in recorded
    assert any(r[0] == "latency" for r in recorded)
    assert sent["stream_options"] == {"include_usage": True}


def test_complete_stream_probes_usage_but_no_per_agent_record_for_llama(monkeypatch):
    monkeypatch.setattr(gateway, "_gw_cfg", lambda: types.SimpleNamespace(usage_probe=True))
    sent = {}
    def dial(agent, path, body, read_timeout=None):
        sent.update(body); return _Resp(200, lines=_sse_lines(), ctype="text/event-stream")
    monkeypatch.setattr(gateway, "_dial_stream", dial)
    recorded = []
    monkeypatch.setattr(gateway_usage, "record", lambda aid, p, g, model=None: recorded.append((aid, p, g)))
    list(gateway.complete_stream({"model": "m", "messages": []}, label="tower"))
    assert sent["stream_options"] == {"include_usage": True}
    assert recorded == []


def test_complete_stream_respects_usage_probe_off(monkeypatch):
    monkeypatch.setattr(gateway, "_provider_for_model", lambda m: "lms")
    monkeypatch.setattr(gateway, "_gw_cfg", lambda: types.SimpleNamespace(usage_probe=False))
    sent = {}
    def dial(agent, path, body, read_timeout=None):
        sent.update(body); return _Resp(200, lines=_sse_lines(), ctype="text/event-stream")
    monkeypatch.setattr(gateway, "_dial_stream", dial)
    list(gateway.complete_stream({"model": "m", "messages": []}, label="tower"))
    assert "stream_options" not in sent


def test_complete_stream_maps_a_read_failure_before_the_first_chunk_to_a_timeout(monkeypatch):
    import requests

    class _Broken(_Resp):
        def iter_lines(self, decode_unicode=True):
            raise requests.exceptions.ConnectionError("read timed out")
            yield  # pragma: no cover

    seen = {}
    def dial(agent, path, body, read_timeout=None):
        seen["read_timeout"] = read_timeout
        return _Broken(200, lines=[], ctype="text/event-stream")
    monkeypatch.setattr(gateway, "_dial_stream", dial)
    with pytest.raises(gateway.GatewayError) as ei:
        list(gateway.complete_stream({"model": "m", "messages": []}, label="tower", read_timeout=7))
    assert ei.value.err_type == "timeout" and ei.value.status == 504
    assert seen["read_timeout"] == 7


def test_complete_stream_maps_a_read_failure_mid_stream_to_upstream_dropped(monkeypatch):
    import requests

    class _Cut(_Resp):
        def iter_lines(self, decode_unicode=True):
            yield 'data: {"choices":[{"delta":{"content":"a"}}]}'
            raise requests.exceptions.ConnectionError("reset")

    monkeypatch.setattr(gateway, "_dial_stream", lambda agent, path, body, read_timeout=None: _Cut(200, lines=[], ctype="text/event-stream"))
    gen = gateway.complete_stream({"model": "m", "messages": []}, label="tower")
    assert next(gen)["choices"][0]["delta"]["content"] == "a"
    with pytest.raises(gateway.GatewayError) as ei:
        next(gen)
    assert ei.value.err_type == "upstream" and ei.value.status == 502


def test_dial_stream_read_timeout_tries_every_url_and_reports_the_timeout(monkeypatch):
    import requests
    import agent_registry
    noted = []
    monkeypatch.setattr(agent_registry, "agent_callback_urls", lambda agent: ["https://box:8443", "https://box.local:8443"])
    monkeypatch.setattr(agent_registry, "agent_tls_kwargs", lambda url: {})
    monkeypatch.setattr(agent_registry, "note_dial_error", lambda agent, base, e: noted.append(base))
    def post(*a, **kw):
        raise requests.exceptions.ReadTimeout("slow")
    monkeypatch.setattr(gateway.requests, "post", post)
    assert gateway._dial_stream({"token": "t"}, "/p", {}) is None
    assert gateway._dial_stream({"token": "t"}, "/p", {}, read_timeout=5) is gateway._TIMED_OUT
    assert noted == ["https://box:8443", "https://box.local:8443"] * 2


def test_complete_stream_fails_over_to_the_next_host_on_a_first_token_timeout(monkeypatch):
    import requests

    class _Slow(_Resp):
        def iter_lines(self, decode_unicode=True):
            raise requests.exceptions.ConnectionError("read timed out")
            yield  # pragma: no cover

    seen = []
    def dial(agent, path, body, read_timeout=None):
        seen.append(agent["agent_id"])
        if agent["agent_id"] == "a1":
            return gateway._TIMED_OUT
        if agent["agent_id"] == "a2":
            return _Slow(200, lines=[], ctype="text/event-stream")
        return _Resp(200, lines=['data: {"choices":[{"delta":{"content":"ok"}}]}', "data: [DONE]"], ctype="text/event-stream")
    monkeypatch.setattr(gateway, "_dial_stream", dial)
    monkeypatch.setattr(gateway, "_candidates", lambda m, a, p, **kw: [{"agent_id": "a1", "hostname": "h1"}, {"agent_id": "a2", "hostname": "h2"}, {"agent_id": "a3", "hostname": "h3"}])
    chunks = list(gateway.complete_stream({"model": "m", "messages": []}, label="tower", read_timeout=5))
    assert seen == ["a1", "a2", "a3"] and chunks[0]["choices"][0]["delta"]["content"] == "ok"
    monkeypatch.setattr(gateway, "_candidates", lambda m, a, p, **kw: [{"agent_id": "a1", "hostname": "h1"}, {"agent_id": "a2", "hostname": "h2"}])
    with pytest.raises(gateway.GatewayError) as ei:
        list(gateway.complete_stream({"model": "m", "messages": []}, label="tower", read_timeout=5))
    assert ei.value.err_type == "timeout" and ei.value.status == 504


# --- debug trace (round 2d, #924) ---

def test_complete_stream_treats_a_400_after_an_earlier_timeout_as_failover(monkeypatch):
    closed = []
    class _Closeable(_Resp):
        def close(self):
            closed.append(True)
    def dial(agent, path, body, read_timeout=None):
        if agent["agent_id"] == "a1":
            return gateway._TIMED_OUT
        return _Closeable(400, {"error": {"message": "bad"}})
    monkeypatch.setattr(gateway, "_dial_stream", dial)
    monkeypatch.setattr(gateway, "_candidates", lambda m, a, p, **kw: [{"agent_id": "a1", "hostname": "h1"}, {"agent_id": "a2", "hostname": "h2"}])
    with pytest.raises(gateway.GatewayError) as ei:
        list(gateway.complete_stream({"model": "m", "messages": []}, label="tower", read_timeout=5))
    assert ei.value.err_type == "timeout" and ei.value.status == 504
    assert closed == [True]


def test_complete_stream_raises_immediately_on_400_with_no_prior_timeout(monkeypatch):
    seen = []
    def dial(agent, path, body, read_timeout=None):
        seen.append(agent["agent_id"])
        return _Resp(400, {"error": {"message": "bad"}})
    monkeypatch.setattr(gateway, "_dial_stream", dial)
    monkeypatch.setattr(gateway, "_candidates", lambda m, a, p, **kw: [{"agent_id": "a1", "hostname": "h1"}, {"agent_id": "a2", "hostname": "h2"}])
    with pytest.raises(gateway.GatewayError) as ei:
        list(gateway.complete_stream({"model": "m", "messages": []}, label="tower"))
    assert ei.value.status == 400 and seen == ["a1"]


def test_debug_trace_logs_the_completion_start_and_end(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="llm-systems-manager.gateway")
    monkeypatch.setattr(gateway, "_dial_stream",
                        lambda agent, path, body, read_timeout=None: _Resp(200, lines=_sse_lines(), ctype="text/event-stream"))
    list(gateway.complete_stream({"model": "m", "messages": []}, label="tower"))
    blob = "\n".join(r.getMessage() for r in caplog.records if r.name == "llm-systems-manager.gateway")
    assert "gateway completion label=tower" in blob
    assert "gateway serving host=" in blob
    assert "gateway first_token_ms=" in blob
    assert "gateway completion end label=tower" in blob


def test_debug_trace_logs_a_skipped_candidate_on_failover(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="llm-systems-manager.gateway")
    def dial(agent, path, body, read_timeout=None):
        if agent["agent_id"] == "a1":
            return None
        return _Resp(200, lines=_sse_lines(), ctype="text/event-stream")
    monkeypatch.setattr(gateway, "_dial_stream", dial)
    monkeypatch.setattr(gateway, "_candidates", lambda m, a, p, **kw: [{"agent_id": "a1", "hostname": "h1"},
                                                                 {"agent_id": "a2", "hostname": "h2"}])
    list(gateway.complete_stream({"model": "m", "messages": []}, label="tower"))
    blob = "\n".join(r.getMessage() for r in caplog.records if r.name == "llm-systems-manager.gateway")
    assert "gateway candidate skipped" in blob and "reason=unreachable" in blob


def test_debug_trace_logs_a_failed_completion(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="llm-systems-manager.gateway")
    monkeypatch.setattr(gateway, "_candidates", lambda *a, **k: [])
    with pytest.raises(gateway.GatewayError):
        list(gateway.complete_stream({"model": "m", "messages": []}, label="tower"))
    blob = "\n".join(r.getMessage() for r in caplog.records if r.name == "llm-systems-manager.gateway")
    assert "gateway completion failed label=tower" in blob


def test_debug_trace_covers_the_json_path(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="llm-systems-manager.gateway")
    payload = {"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}],
               "usage": {"prompt_tokens": 3, "completion_tokens": 2}}
    monkeypatch.setattr(gateway, "_forward_json", lambda agent, path, body: (_Resp(200, payload), None))
    gateway.complete_json({"model": "m", "messages": []}, label="tower")
    blob = "\n".join(r.getMessage() for r in caplog.records if r.name == "llm-systems-manager.gateway")
    assert "gateway completion label=tower" in blob and "stream=False" in blob
    assert "gateway completion end label=tower" in blob


# ── #958 non-streaming failover after a first-token timeout ──

def _timeout_err():
    import agent_registry
    return agent_registry.RequestError("box: timeout", timed_out=True)


def test_complete_json_fails_over_past_4xx_after_timeout(monkeypatch):
    b, c = dict(AGENT, agent_id="b" * 32), dict(AGENT, agent_id="c" * 32)
    monkeypatch.setattr(gateway, "_candidates", lambda *a, **k: [AGENT, b, c])
    payload = {"choices": [{"message": {"content": "late"}}]}
    replies = {"a": (None, _timeout_err()), "b": (_Resp(400), None), "c": (_Resp(200, payload), None)}
    monkeypatch.setattr(gateway, "_forward_json", lambda agent, path, body: replies[agent["agent_id"][0]])
    out = gateway.complete_json({"model": "m", "messages": []}, label="tower")
    assert out["choices"][0]["message"]["content"] == "late"


def test_complete_json_timeout_with_no_survivor_is_504(monkeypatch):
    b = dict(AGENT, agent_id="b" * 32)
    monkeypatch.setattr(gateway, "_candidates", lambda *a, **k: [AGENT, b])
    replies = {"a": (None, _timeout_err()), "b": (_Resp(400), None)}
    monkeypatch.setattr(gateway, "_forward_json", lambda agent, path, body: replies[agent["agent_id"][0]])
    with pytest.raises(gateway.GatewayError) as ei:
        gateway.complete_json({"model": "m", "messages": []}, label="tower")
    assert ei.value.status == 504 and ei.value.err_type == "timeout"


def test_complete_json_4xx_without_timeout_still_raises(monkeypatch):
    import agent_registry
    b = dict(AGENT, agent_id="b" * 32)
    monkeypatch.setattr(gateway, "_candidates", lambda *a, **k: [AGENT, b])
    replies = {"a": (None, agent_registry.RequestError("box: request failed")), "b": (_Resp(400), None)}
    monkeypatch.setattr(gateway, "_forward_json", lambda agent, path, body: replies[agent["agent_id"][0]])
    with pytest.raises(gateway.GatewayError) as ei:
        gateway.complete_json({"model": "m", "messages": []}, label="tower")
    assert ei.value.status == 400 and ei.value.err_type == "upstream"


def test_agent_request_marks_read_timeout(monkeypatch):
    import agent_registry
    import requests
    monkeypatch.setattr(agent_registry, "agent_callback_urls", lambda a: ["http://h1", "http://h2"])
    monkeypatch.setattr(agent_registry, "note_dial_error", lambda *a: None)
    errs = {"http://h1/x": requests.exceptions.ConnectionError("refused"),
            "http://h2/x": requests.exceptions.ReadTimeout("slow")}

    def boom(method, url, **kw):
        raise errs[url]

    monkeypatch.setattr(agent_registry.requests, "request", boom)
    r, tried, err = agent_registry.agent_request("POST", AGENT, "/x")
    assert r is None and tried == ["http://h1/x", "http://h2/x"]
    assert isinstance(err, str) and err.timed_out is True
    errs["http://h2/x"] = requests.exceptions.ConnectionError("refused")
    _r, _t, err = agent_registry.agent_request("POST", AGENT, "/x")
    assert err.timed_out is False


# ── LM Studio native chat over the agent (#910) ─────────────────────────────

def _native_lines(stop_after_end=True):
    end = {"type": "chat.end", "result": {"model_instance_id": "m", "output": [{"type": "message", "content": "Hi."}],
                                          "stats": {"input_tokens": 9, "total_output_tokens": 4, "reasoning_output_tokens": 2}}}
    lines = ["event: chat.start", "data: " + json.dumps({"type": "chat.start", "model_instance_id": "m"}), "",
             "event: reasoning.delta", "data: " + json.dumps({"type": "reasoning.delta", "content": "hm"}), "",
             "event: message.delta", "data: " + json.dumps({"type": "message.delta", "content": "Hi."}), "",
             "event: chat.end", "data: " + json.dumps(end), ""]
    if stop_after_end:
        lines += ["event: never", "data: " + json.dumps({"type": "never"}), ""]
    return lines


def test_native_chat_stream_dials_the_native_route_and_stops_at_chat_end(monkeypatch):
    seen = {}
    def dial(agent, path, body, read_timeout=None):
        seen.update(path=path, body=body); return _Resp(200, lines=_native_lines(), ctype="text/event-stream")
    monkeypatch.setattr(gateway, "_dial_stream", dial)
    recorded = []
    monkeypatch.setattr(gateway_usage, "record", lambda aid, p, g, model=None: recorded.append((aid, p, g)))
    events = list(gateway.native_chat_stream({"model": "m", "input": "hi", "reasoning": "off"}, label="forecast"))
    assert seen["path"] == "/lms/native/chat" and seen["body"]["stream"] is True and "stream_options" not in seen["body"]
    assert [e["type"] for e in events] == ["chat.start", "reasoning.delta", "message.delta", "chat.end"]
    assert (AGENT["agent_id"], 9, 4) in recorded


def test_native_chat_stream_missing_route_raises_upstream_error(monkeypatch):
    monkeypatch.setattr(gateway, "_dial_stream", lambda agent, path, body, read_timeout=None: _Resp(404, {"detail": "Not Found"}))
    with pytest.raises(gateway.GatewayError) as ei:
        list(gateway.native_chat_stream({"model": "m", "input": "hi"}, label="forecast"))
    assert ei.value.status == 404


@pytest.mark.parametrize("call", [
    lambda b: gateway.complete_json(b, label="tower"),
    lambda b: list(gateway.complete_stream(b, label="tower")),
    lambda b: list(gateway.native_chat_stream(b, label="tower")),
])
def test_model_that_is_not_a_string_raises_400(call):
    # #1522
    with pytest.raises(gateway.GatewayError) as ei:
        call({"model": ["x"], "messages": []})
    assert ei.value.status == 400 and ei.value.err_type == "invalid_request_error"
