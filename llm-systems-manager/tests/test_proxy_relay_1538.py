"""Reverse-proxy relay: Authorization filter (#1531), sd.cpp errors and headers (#1538),
alarm-engine event streams (#1541), alarm WebSocket host lookup cache (#1542)."""
from __future__ import annotations

import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests
from flask import Flask
from urllib3 import HTTPHeaderDict

import auth
import proxies


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _serve(self):
        srv = self.server
        srv.seen.append((self.command, self.path, dict(self.headers)))
        n = int(self.headers.get("Content-Length") or 0)
        srv.bodies.append(self.rfile.read(n) if n else b"")
        if self.path.startswith("/api/alarm/stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"d\r\ndata: first\n\n\r\n")
            self.wfile.flush()
            # Holds the stream open until the test ends or 10 s pass.
            srv.release.wait(10)
            return
        body = b"{}"
        self.send_response(302 if "redirect" in self.path else 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Set-Cookie", "a=1; Domain=img.example; Path=/; Secure; SameSite=None")
        self.send_header("Set-Cookie", "b=2; Expires=Wed, 21 Oct 2037 07:28:00 GMT; Path=/")
        if "redirect" in self.path:
            self.send_header("Location", f"http://127.0.0.1:{srv.server_port}/sdcpp/next")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _serve

    def log_message(self, *a):
        pass


@pytest.fixture
def upstream():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    srv.seen, srv.bodies, srv.release = [], [], threading.Event()
    srv.base = f"http://127.0.0.1:{srv.server_port}"
    threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True).start()
    yield srv
    srv.release.set()
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(proxies, "_deps", SimpleNamespace(
        listener_kind=lambda: "dashboard", tool_frame_ancestors=lambda: "",
        request_host_no_port=lambda: "mgr.example.com"))
    monkeypatch.setattr(proxies.agent_registry, "load_agents", lambda: {"agents": {
        "a1": {"token": "agent-tok", "status": "approved"}, "a2": {"token": "pending-tok", "status": "pending"},
        "a3": {}}})
    monkeypatch.setattr(proxies.settings.alarm_engine, "management_token", " mgmt-tok ", raising=False)
    monkeypatch.setattr(proxies.settings.alarm_engine, "ingest_token", "ingest-tok", raising=False)
    monkeypatch.setattr(auth, "_raw_gateway_api_keys", lambda: ["laptop=gw-key"])
    return Flask(__name__)


_PROXIES = {
    "chat": proxies._proxy_llmchat, "openclaw": proxies._proxy_openclaw,
    "imggen": proxies._proxy_imggen, "sdcpp": proxies._proxy_sdcpp,
}


def _sent_authorization(app, upstream, name, value):
    with app.test_request_context("/x", headers={"Authorization": value}):
        resp = _PROXIES[name]("v1/x", upstream.base)
        resp.get_data()
    assert resp.status_code == 200
    return {k.lower(): v for k, v in upstream.seen[-1][2].items()}.get("authorization")


# ── Authorization filter (#1531) ─────────────────────────────────────

@pytest.mark.parametrize("name", ["chat", "openclaw"])
def test_a_tools_own_bearer_is_forwarded(app, upstream, name):
    assert _sent_authorization(app, upstream, name, "Bearer tool-key") == "Bearer tool-key"


@pytest.mark.parametrize("name", ["chat", "openclaw"])
@pytest.mark.parametrize("value", [
    "Basic dXNlcjpwYXNz", "Digest username=x", "Bearer gw-key", "bearer gw-key",
    "Bearer  gw-key", "Bearer agent-tok", "Bearer pending-tok",
    "Bearer mgmt-tok", "Bearer ingest-tok", "Bearer", "Bearer ", "Basic x, Bearer y"])
def test_other_credentials_are_not_forwarded(app, upstream, name, value):
    assert _sent_authorization(app, upstream, name, value) is None


@pytest.mark.parametrize("name", ["imggen", "sdcpp"])
@pytest.mark.parametrize("value", ["Bearer tool-key", "Basic dXNlcjpwYXNz"])
def test_image_upstreams_never_get_authorization(app, upstream, name, value):
    assert _sent_authorization(app, upstream, name, value) is None


# ── sd.cpp proxy (#1538) ─────────────────────────────────────────────

def test_sdcpp_is_502_when_the_image_host_is_down(app):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{s.getsockname()[1]}"
        with app.test_request_context("/sdcpp/txt2img"):
            resp = proxies._proxy_sdcpp("txt2img", base)
    assert resp.status_code == 502
    assert resp.get_data() == b"Image Generation proxy error"


@pytest.mark.parametrize("method", proxies._PROXY_METHODS)
def test_sdcpp_forwards_every_method_with_repeated_query_keys(app, upstream, method):
    with app.test_request_context("/sdcpp/x?lora=a&lora=b&q=1%202", method=method, data=b"body"):
        resp = proxies._proxy_sdcpp("x", upstream.base)
        resp.get_data()
    assert resp.status_code == 200
    got_method, path, _ = upstream.seen[-1]
    assert (got_method, path) == (method, "/sdcpp/x?lora=a&lora=b&q=1%202")
    assert upstream.bodies[-1] == b"body"


def test_sdcpp_keeps_its_forwarded_headers(app, upstream):
    with app.test_request_context("/sdcpp/x", base_url="http://mgr.example:5000",
                                  environ_base={"REMOTE_ADDR": "10.0.0.9"}):
        proxies._proxy_sdcpp("x", upstream.base).get_data()
    sent = upstream.seen[-1][2]
    assert sent["X-Forwarded-For"] == "10.0.0.9"
    assert sent["X-Forwarded-Proto"] == "http"
    assert sent["X-Forwarded-Host"] == "mgr.example:5000"


@pytest.mark.parametrize("name", list(_PROXIES))
def test_cookies_stay_separate_and_lose_host_bound_attributes(app, upstream, name):
    with app.test_request_context("/x"):
        resp = _PROXIES[name]("x", upstream.base)
        resp.get_data()
    assert resp.headers.getlist("Set-Cookie") == [
        "a=1; Path=/", "b=2; Expires=Wed, 21 Oct 2037 07:28:00 GMT; Path=/"]


@pytest.mark.parametrize("name,location", [
    ("chat", "/proxy/llmchat/sdcpp/next"), ("openclaw", "/proxy/openclaw/sdcpp/next"),
    ("imggen", "/proxy/imggen/sdcpp/next"), ("sdcpp", "/sdcpp/next")])
def test_redirects_point_back_at_the_proxy(app, upstream, name, location):
    with app.test_request_context("/x"):
        resp = _PROXIES[name]("redirect", upstream.base)
        resp.get_data()
    assert resp.status_code == 302
    assert resp.headers["Location"] == location


def _relayed(headers, *moves):
    return proxies._relay_headers(SimpleNamespace(headers=headers), *moves)


@pytest.mark.parametrize("location,want", [
    ("http://h:80/a?next=http://h:80/b", "/p/a?next=http://h:80/b"), ("http://h:80", "/p"),
    ("http://h:8080/a", "http://h:8080/a"), ("/a", "/a"), ("http://h:80/sdcpp/a", "/sdcpp/a"),
    ("http://h:80/sdcppx", "/p/sdcppx")])
def test_only_locations_under_the_base_are_moved(location, want):
    moves = (("http://h:80/sdcpp", "/sdcpp"), ("http://h:80", "/p"))
    assert _relayed({"Location": location, "Connection": "close"}, *moves) == [("Location", want)]


def test_repeated_headers_all_reach_the_browser():
    raw = HTTPHeaderDict([("Link", "<a>"), ("Link", "<b>")])
    up = SimpleNamespace(headers={"Link": "<a>, <b>"}, raw=SimpleNamespace(headers=raw))
    assert [v for _k, v in proxies._relay_headers(up)] == ["<a>", "<b>"]


def test_an_undecodable_query_string_is_502(app, upstream):
    with app.test_request_context("/sdcpp/x", environ_overrides={"QUERY_STRING": "q=\xff"}):
        assert proxies._proxy_sdcpp("x", upstream.base).status_code == 502


# ── Alarm-engine event streams (#1541) ───────────────────────────────

def test_a_dropped_end_marker_ends_the_stream(monkeypatch):
    class Queue(proxies._queue_lib.Queue):
        def put_nowait(self, item):
            raise proxies._queue_lib.Full

    monkeypatch.setattr(proxies._queue_lib, "Queue", Queue)
    up = SimpleNamespace(iter_content=lambda chunk_size=None: iter([b"x"]), close=lambda: None)
    start = time.monotonic()
    assert b"x" in list(proxies.thread_pumped(up, "/p", keepalive_s=0.05, max_lifetime_s=5))
    assert time.monotonic() - start < 2


def test_closing_a_silent_stream_returns_at_once(upstream):
    with requests.get(upstream.base + "/api/alarm/stream", stream=True, timeout=(2, 9)) as up:
        gen = proxies.thread_pumped(up, "/p")
        assert next(gen) == b"data: first\n\n"
        start = time.monotonic()
        gen.close()
        assert time.monotonic() - start < 1.0
        assert up.raw.closed


@pytest.mark.parametrize("method,accept", [
    ("GET", "text/event-stream"), ("GET", "*/*"), ("POST", "text/event-stream")])
def test_alarm_event_stream_passes_through_and_frees_its_slot(app, upstream, monkeypatch, accept, method):
    slots = []
    monkeypatch.setattr(proxies.stream_pool.POOL, "try_acquire", lambda: slots.append(1) or True)
    monkeypatch.setattr(proxies.stream_pool.POOL, "release", lambda: slots.pop())
    out = {}
    session = requests.Session()
    proxies._deps.ctx = SimpleNamespace(alarm_engine_url=lambda: upstream.base, ae_session=session)

    def call():
        with app.test_request_context("/api/alarm/stream", headers={"Accept": accept}, method=method):
            resp = proxies._proxy_alarm_engine("stream")
            out["first"] = next(iter(resp.response))
            out["held"] = len(slots)
            resp.close()

    t = threading.Thread(target=call, daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive(), "the event stream was buffered or its close blocked"
    assert out == {"first": b"data: first\n\n", "held": 1}
    assert slots == []
    session.close()


# ── Alarm WebSocket host lookup (#1542) ──────────────────────────────

@pytest.fixture
def ws(monkeypatch):
    """Direct-dial wiring with a scripted resolver and clock."""
    state = SimpleNamespace(calls=[], now=1000.0, answer="10.0.0.5", host="ae-host")
    monkeypatch.setattr(proxies, "_deps", SimpleNamespace(
        ctx=SimpleNamespace(alarm_engine_url=lambda: f"http://{state.host}:8081"),
        request_host_no_port=lambda: "mgr.example.com",
        rewrite_loopback_host=lambda url, host: url,
        request_is_https=lambda: False, wss_bridge_port=lambda: 0))
    monkeypatch.setattr(proxies.settings.manager, "ws_proxy_port", 0, raising=False)
    monkeypatch.setattr(proxies.ae_auth, "effective_bearer", lambda s: "")

    def resolve(host):
        state.calls.append(host)
        if isinstance(state.answer, Exception):
            raise state.answer
        return state.answer

    monkeypatch.setattr(proxies.socket, "gethostbyname", resolve)
    monkeypatch.setattr(proxies, "_time", SimpleNamespace(monotonic=lambda: state.now))
    monkeypatch.setattr(proxies, "_ws_host_cache", {}, raising=False)
    return state


def test_two_loads_resolve_once(ws):
    assert [proxies.ae_ws_url_for_browser() for _ in range(2)] == ["ws://10.0.0.5:8081/ws"] * 2
    assert ws.calls == ["ae-host"]


def test_the_lookup_repeats_after_the_ttl(ws):
    proxies.ae_ws_url_for_browser()
    ws.now, ws.answer = ws.now + 61, "10.0.0.6"
    assert proxies.ae_ws_url_for_browser() == "ws://10.0.0.6:8081/ws"
    assert len(ws.calls) == 2


@pytest.mark.parametrize("error", [socket.gaierror("no resolver"), UnicodeError("label too long")])
def test_a_failed_lookup_is_cached_with_the_name_kept(ws, error):
    ws.answer = error
    assert [proxies.ae_ws_url_for_browser() for _ in range(2)] == ["ws://ae-host:8081/ws"] * 2
    assert ws.calls == ["ae-host"]


def test_a_failed_refresh_keeps_the_last_address(ws):
    proxies.ae_ws_url_for_browser()
    ws.now, ws.answer = ws.now + 61, socket.gaierror("no resolver")
    assert proxies.ae_ws_url_for_browser() == "ws://10.0.0.5:8081/ws"


def test_the_cache_stays_bounded(ws):
    for i in range(200):
        ws.host = f"host-{i}"
        proxies.ae_ws_url_for_browser()
    assert len(proxies._ws_host_cache) <= proxies._WS_HOST_CACHE_MAX


def test_each_host_has_its_own_entry(ws):
    proxies.ae_ws_url_for_browser()
    ws.host, ws.answer = "ae-two", "10.0.0.7"
    assert proxies.ae_ws_url_for_browser() == "ws://10.0.0.7:8081/ws"
    assert ws.calls == ["ae-host", "ae-two"]


def test_a_load_during_a_slow_lookup_does_not_wait(ws, monkeypatch):
    started, finish = threading.Event(), threading.Event()

    def slow(host):
        ws.calls.append(host)
        started.set()
        finish.wait(5)
        return "10.0.0.5"

    monkeypatch.setattr(proxies.socket, "gethostbyname", slow)
    t = threading.Thread(target=proxies.ae_ws_url_for_browser, daemon=True)
    t.start()
    assert started.wait(5)
    try:
        assert proxies.ae_ws_url_for_browser() == "ws://ae-host:8081/ws"
        assert ws.calls == ["ae-host"]
    finally:
        finish.set()
        t.join(5)
    assert proxies.ae_ws_url_for_browser() == "ws://10.0.0.5:8081/ws"
