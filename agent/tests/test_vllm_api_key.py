"""#1421: a vLLM server that needs an API key: where the key goes, where it never shows, and the masked start command."""
from __future__ import annotations

import ast
import asyncio
import contextlib
import importlib.util
import json
import logging
import shlex
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests._vllm_host import CONTAINER, NOTHING, det, host, mods, vllm

# The fixtures that this file's tests take by name.
__all__ = ["host", "mods", "vllm"]

try:
    import requests as real_requests
except ImportError:
    real_requests = None
if real_requests is not None and not hasattr(real_requests, "__version__"):
    real_requests = None

_getaddrinfo = socket.getaddrinfo
KEY, OWN, K2 = "test-key-1", "test-own-key-9", "test-key-2"
MASK = "********"
BEARER = {"Authorization": f"Bearer {KEY}"}
URL = "http://127.0.0.1:8001"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def tools(mods, host, monkeypatch):
    """vllm_tools with sleeps that move the fake clock."""
    monkeypatch.setattr(mods[2].time, "sleep", lambda s: host.clock.__setitem__(0, host.clock[0] + s))
    return mods[2]


class Api:
    """A fake vLLM API that wants one key (None = no key) on /v1 and leaves the other paths open."""

    def __init__(self, key=KEY, ids=("org/m",)):
        self.key, self.ids, self.seen = key, list(ids), []

    def reply(self, method, url, timeout=None, headers=None, **kw):
        path = url.split("/", 3)[3]
        self.seen.append((method, url, dict(headers or {}), kw))
        if path.startswith("v1/") and self.key and (headers or {}).get("Authorization") != f"Bearer {self.key}":
            return SimpleNamespace(ok=False, status_code=401, text='{"error":"Unauthorized"}', content=b"{}",
                                   headers={"content-type": "application/json"}, json=lambda: {"error": "Unauthorized"},
                                   close=lambda: None)
        body = {"v1/models": {"data": [{"id": i, "max_model_len": 4096} for i in self.ids]},
                "version": {"version": "0.30.0"}}.get(path, {})
        text = "vllm:num_requests_running 2\n" if path == "metrics" else "done"
        return SimpleNamespace(ok=True, status_code=200, text=text, content=b"{}", json=lambda: body,
                               headers={"content-type": "application/json"}, close=lambda: None)

    def session(self):
        return SimpleNamespace(get=lambda url, **kw: self.reply("GET", url, **kw),
                               post=lambda url, **kw: self.reply("POST", url, **kw))

    def keys(self):
        return [h.get("Authorization") for _m, _u, h, _k in self.seen]


@pytest.fixture
def api(vllm, host, monkeypatch):
    a = Api()
    monkeypatch.setattr(vllm, "_get_session", a.session)
    return a


@pytest.fixture
def keyed(vllm, host, api):
    """A detected server on port 8001 whose key the agent could read."""
    host.key = KEY
    vllm.vllm_startup_detect()
    assert host.cfg.VLLM_API_URL == URL
    return api


# ── which key goes where ──

def test_detected_key_is_used_and_held_in_memory_only(vllm, host, keyed):
    assert vllm.auth_headers() == BEARER
    assert not hasattr(host.cfg, "VLLM_API_KEY") and KEY not in repr(vars(host.cfg)) + repr(vllm._last_det)


def test_configured_key_wins(vllm, host, keyed):
    host.cfg.VLLM_API_KEY = OWN
    assert vllm.auth_headers() == {"Authorization": f"Bearer {OWN}"}
    host.key_reads.clear()
    vllm.vllm_startup_detect()
    assert host.key_reads == []


def test_configured_key_goes_to_the_configured_url_only(vllm, host):
    host.cfg.VLLM_API_KEY, host.cfg.VLLM_API_URL = OWN, "https://vllm.example/"
    own = {"Authorization": f"Bearer {OWN}"}
    assert vllm.auth_headers("https://vllm.example") == own == vllm.auth_headers("https://vllm.example/")
    assert vllm.auth_headers("http://127.0.0.1:8001") == {}


@pytest.mark.parametrize("raw,sent", [
    (" test-key-1 ", "Bearer test-key-1"), (12345678, "Bearer 12345678"), ("a b", "Bearer a b"),
    ("test\nkey", None), ("test\r\nX-Evil: 1", None), ("test-\u20ac", None), ("   ", None), (None, None)])
def test_a_key_that_cannot_be_a_header_is_not_sent(vllm, host, raw, sent):
    host.cfg.VLLM_API_KEY = raw
    assert vllm.auth_headers().get("Authorization") == sent
    assert vllm.vllm_settings_block()["key_set"] is bool(sent)


def test_an_unusable_configured_key_does_not_fall_back_to_the_detected_one(vllm, host, keyed):
    host.cfg.VLLM_API_KEY = "test\nkey"
    assert vllm.auth_headers() == {}


@pytest.mark.parametrize("url", ["http://192.0.2.7:8001", "http://localhost:9000", "http://127.0.0.1:9000",
                                 "https://127.0.0.1:8001", "http://vllm.example:8001"])
def test_detected_key_not_sent_to_other_url(vllm, host, api, url):
    host.cfg.VLLM_API_URL, host.cfg._explicit_keys, host.key = url, {"VLLM_API_URL"}, KEY
    vllm.vllm_startup_detect()
    assert host.cfg.VLLM_API_URL == url and vllm.auth_headers() == {}
    vllm.collect_vllm_for_metrics()
    vllm.vllm_models_endpoint()
    assert api.seen and api.keys() == [None] * len(api.seen)
    assert vllm.vllm_settings_block()["key_set"] is False


def test_the_address_is_checked_on_every_request(vllm, host, keyed):
    vllm.collect_vllm_for_metrics()
    host.cfg.VLLM_API_URL = "http://192.0.2.7:8001"
    vllm.collect_vllm_for_metrics()
    sent = {u: h for _m, u, h, _k in keyed.seen if u.endswith("/v1/models")}
    assert sent == {URL + "/v1/models": BEARER, "http://192.0.2.7:8001/v1/models": {}}


def test_the_key_stays_with_the_detection_it_came_from(vllm, host, keyed):
    host.det, host.key = det(port=9000, api_url="http://127.0.0.1:9000"), K2
    host.cfg._explicit_keys, vllm._saved_keys = set(), {"VLLM_API_URL"}
    vllm._detected.clear()
    vllm.vllm_startup_detect()
    assert host.cfg.VLLM_API_URL == URL and vllm.auth_headers() == {}


@pytest.mark.parametrize("kw", [dict(api_url="", port=None), dict(running=False, pid=None), dict(found=False)])
def test_no_key_is_read_without_a_running_server_and_an_address(vllm, host, kw):
    host.det, host.key = det(**kw), KEY
    vllm.vllm_startup_detect()
    assert host.key_reads == [] and vllm.auth_headers() == {}


def test_a_failing_key_read_keeps_the_detection_and_logs_no_text(vllm, host, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)

    def boom(_d):
        raise ValueError(f"argv {KEY}")
    monkeypatch.setattr(vllm, "_detect_module", lambda: SimpleNamespace(detect=host.detect, read_key=boom))
    vllm.vllm_startup_detect()
    assert host.cfg.VLLM_API_URL == URL and vllm.auth_headers() == {} and KEY not in caplog.text


def test_reload_forgets_the_detected_key(vllm, host, keyed):
    vllm.set_context(SimpleNamespace(config=SimpleNamespace(**vars(host.cfg)), check_bearer=lambda *_: None))
    assert vllm.auth_headers() == {} and vllm._found_key is None


# ── a refused key ──

def test_401_is_running_needs_key(vllm, host, api):
    host.cfg.VLLM_API_URL = URL
    for status in (401, 403):
        real = api.reply
        api.reply = lambda *a, **k: SimpleNamespace(**{**vars(real(*a, **k)), "status_code": status}) \
            if a[1].endswith("/v1/models") else real(*a, **k)
        out = vllm.collect_vllm_for_metrics()
        assert (out["state"], out["model"], out["models"], out["requests_running"]) == ("running", None, [], 2)
        assert vllm.vllm_settings_block()["needs_key"] is True
        api.reply = real
    r = vllm.vllm_models_endpoint()
    assert r["data"] == [] and "API key" in r["error"]
    api.key = None
    vllm.collect_vllm_for_metrics()
    assert vllm.vllm_settings_block()["needs_key"] is False


def test_needs_key_ends_when_the_server_stops(vllm, host, api, monkeypatch):
    host.cfg.VLLM_API_URL = URL
    vllm.collect_vllm_for_metrics()
    monkeypatch.setattr(vllm, "_get_session", lambda: SimpleNamespace(get=host.get))
    assert vllm.collect_vllm_for_metrics()["state"] != "running"
    assert vllm.vllm_settings_block()["needs_key"] is False


def test_a_first_refusal_without_a_key_asks_for_an_early_pass(vllm, host, tools, api):
    host.cfg.VLLM_API_URL, vllm._redetect_last = URL, host.clock[0]
    assert tools._served_ids() == []
    host.key = KEY
    _ticks(vllm, host, 1)
    assert len(host.detect_calls) == 1 and vllm.collect_vllm_for_metrics()["models"] == ["org/m"]


def _ticks(vllm, host, n, step=5.0):
    for _ in range(n):
        vllm.collect_vllm_for_metrics()
        host.clock[0] += step
        vllm.vllm_redetect_tick()


def test_a_changed_key_is_dropped_and_found_again(vllm, host, keyed):
    vllm.collect_vllm_for_metrics()
    assert vllm._api_ok is True and len(host.detect_calls) == 1
    keyed.key, host.key, host.det = K2, K2, det(pid=5000)
    vllm.collect_vllm_for_metrics()
    assert vllm.auth_headers() == {} and vllm.vllm_settings_block()["key_set"] is False
    vllm.vllm_redetect_tick()
    assert len(host.detect_calls) == 2
    assert vllm.collect_vllm_for_metrics()["models"] == ["org/m"]
    assert vllm.vllm_settings_block()["needs_key"] is False


def test_a_wrong_key_is_sent_once(vllm, host, keyed):
    keyed.key = "test-other-key"
    _ticks(vllm, host, 40)
    models = [h for _m, u, h, _k in keyed.seen if u.endswith("/v1/models")]
    assert models.count(BEARER) == 1 and len(models) == 40
    host.det = det(pid=5000)
    host.clock[0] += 300
    _ticks(vllm, host, 3)
    models = [h for _m, u, h, _k in keyed.seen if u.endswith("/v1/models")]
    assert models.count(BEARER) == 2


def test_early_passes_after_a_refusal_are_30_s_apart(vllm, host, keyed):
    keyed.key = "test-other-key"
    at = []
    real = host.detect

    def detect(**kw):
        at.append(host.clock[0])
        host.key = f"test-key-{len(at) + 100}"
        return real(**kw)
    orig = vllm._detect_module
    vllm._detect_module = lambda: SimpleNamespace(detect=detect, read_key=host.read_key)
    try:
        _ticks(vllm, host, 24)
    finally:
        vllm._detect_module = orig
    assert len(at) >= 3 and all(b - a >= 30 for a, b in zip(at, at[1:]))


def test_a_server_that_went_silent_loses_the_key_until_it_is_found_again(vllm, host, keyed, monkeypatch):
    vllm.collect_vllm_for_metrics()
    monkeypatch.setattr(vllm, "_get_session", lambda: SimpleNamespace(get=host.get))
    vllm.collect_vllm_for_metrics()
    assert vllm.auth_headers() == {} and vllm._early_due is True and vllm.hide_secrets(f"a {KEY}") == "a ***"
    monkeypatch.setattr(vllm, "_get_session", keyed.session)
    vllm.vllm_redetect_tick()
    assert vllm.auth_headers() == BEARER
    vllm.collect_vllm_for_metrics()
    assert vllm._api_ok is True


class _ReqError(OSError):
    """requests.exceptions.ConnectionError, for a run without the library."""


class _ReqConnectTimeout(_ReqError):
    pass


class _ReqReadTimeout(OSError):
    pass


class ReadTimeoutError(Exception):
    """urllib3's error for an answer that stops half way."""


@pytest.fixture
def samples(vllm, keyed, monkeypatch):
    """Runs one sample; `how` is an exception the request raises, an HTTP status, or None for a good answer."""
    monkeypatch.setattr(vllm.requests, "exceptions", SimpleNamespace(ConnectionError=_ReqError), raising=False)

    def sample(how=None):
        def get(url, **kw):
            if isinstance(how, Exception):
                raise how
            if how:
                return SimpleNamespace(ok=False, status_code=how, text="", json=lambda: {})
            return keyed.reply("GET", url, **kw)
        monkeypatch.setattr(vllm, "_get_session", lambda: SimpleNamespace(get=get))
        return vllm.collect_vllm_for_metrics()
    return sample


@pytest.mark.parametrize("how", [_ReqReadTimeout("read timed out"), 500, 503, 404, ValueError("bad json"),
                                 _ReqError(ReadTimeoutError("read timed out"))], ids=repr)
def test_a_slow_or_failed_sample_keeps_the_key(vllm, host, samples, how):
    samples()
    for _ in range(3):
        samples(how)
        assert vllm.auth_headers() == BEARER
    assert vllm._early_due is True
    vllm.vllm_redetect_tick()
    assert vllm.auth_headers() == BEARER


@pytest.mark.parametrize("how", [_ReqError("refused"), ConnectionError("refused"), _ReqConnectTimeout("no answer"),
                                 _ReqError(f"refused {KEY}")], ids=["requests", "builtin", "connect timeout", "with key"])
@pytest.mark.parametrize("before", [(), (500,), (_ReqReadTimeout("read timed out"), 500)], ids=len)
def test_a_lost_connection_drops_the_key(vllm, host, samples, how, before):
    samples()
    for b in before:
        samples(b)
    vllm._early_due = False
    samples(how)
    assert vllm.auth_headers() == {} and vllm._early_due is True
    vllm.vllm_redetect_tick()
    assert vllm.auth_headers() == BEARER
    samples(how)
    assert vllm.auth_headers() == {}


def test_a_server_that_is_still_loading_gets_the_key_once_it_answers(vllm, host, keyed, monkeypatch):
    monkeypatch.setattr(vllm, "_get_session", lambda: SimpleNamespace(get=host.get))
    for _ in range(3):
        vllm.collect_vllm_for_metrics()
        assert vllm.auth_headers() == {}
    monkeypatch.setattr(vllm, "_get_session", keyed.session)
    _ticks(vllm, host, 1)
    assert vllm.auth_headers() == BEARER


def test_a_configured_key_waits_for_a_pass_when_the_server_goes_silent(vllm, host, keyed, monkeypatch):
    host.cfg.VLLM_API_KEY = KEY
    vllm.collect_vllm_for_metrics()
    monkeypatch.setattr(vllm, "_get_session", lambda: SimpleNamespace(get=host.get))
    vllm.collect_vllm_for_metrics()
    assert vllm.auth_headers() == {}
    vllm.vllm_redetect_tick()
    assert vllm.auth_headers() == BEARER


def test_a_configured_key_that_is_refused_asks_for_no_early_pass(vllm, host, api):
    host.cfg.VLLM_API_URL, host.cfg.VLLM_API_KEY = URL, OWN
    vllm._redetect_last = host.clock[0]
    _ticks(vllm, host, 10)
    assert host.detect_calls == [] and vllm.auth_headers() == {"Authorization": f"Bearer {OWN}"}


def test_a_refusal_on_chat_drops_the_key_too(vllm, host, keyed, monkeypatch):
    async def forward(*_a, **_k):
        return SimpleNamespace(status_code=403)
    monkeypatch.setattr(vllm._shared, "openai_forward", forward)
    asyncio.run(vllm.vllm_openai_chat(None))
    assert vllm.auth_headers() == {} and vllm._early_due is True
    vllm.vllm_startup_detect()
    assert vllm.auth_headers() == BEARER


# ── every call site ──

def _request(body=b"{}"):
    async def read():
        return body
    return SimpleNamespace(body=read)


def _wire_forward(vllm, monkeypatch, post):
    async def pool(fn, *a, **k):
        return fn(*a, **k)
    monkeypatch.setattr(vllm._shared, "run_in_threadpool", pool)
    monkeypatch.setattr(vllm._shared, "requests",
                        SimpleNamespace(post=post, exceptions=SimpleNamespace(RequestException=OSError)))
    monkeypatch.setattr(vllm._shared, "Response",
                        lambda content=b"", status_code=200, media_type="": SimpleNamespace(status_code=status_code))


def _shim_post(tools, api):
    """One chat through the live benchmark's shim, with its upstream session faked."""
    sh = tools._open_shim(tools._url())
    posted = []
    sh.allows = lambda *_a: True
    sh.session = SimpleNamespace(post=lambda url, **kw: posted.append(kw) or api.reply("POST", url, **kw),
                                 close=lambda: None)
    got = []
    h = SimpleNamespace(client_address=("127.0.0.1", 1), connection=None, path="/v1/chat/completions", headers={"Content-Length": "2"},
                        rfile=SimpleNamespace(read=lambda n: b"{}"), server=SimpleNamespace(shim=sh),
                        _send=lambda status, body: got.append(status))
    api_reply = api.reply
    api.reply = lambda m, u, **kw: SimpleNamespace(**{**vars(api_reply(m, u, **kw)), "iter_lines": lambda: iter(())})
    try:
        tools._shim._Handler.do_POST(h)
    finally:
        api.reply = api_reply
    return got


SITES = {
    "sample": lambda v, t, a: v.collect_vllm_for_metrics(),
    "models page": lambda v, t, a: v.vllm_models_endpoint(),
    "lora load": lambda v, t, a: v.vllm_lora_load({"lora_name": "x", "lora_path": "/x"}),
    "lora unload": lambda v, t, a: v.vllm_lora_unload({"lora_name": "x"}),
    "chat": lambda v, t, a: asyncio.run(v.vllm_openai_chat(_request())),
    "chat stream": lambda v, t, a: asyncio.run(v.vllm_openai_chat(_request(b'{"stream": true}'))),
    "completions": lambda v, t, a: asyncio.run(v.vllm_openai_completions(_request())),
    "served ids": lambda v, t, a: t._served_ids(),
    "running requests": lambda v, t, a: t._requests_running(),
    "version": lambda v, t, a: t._build(),
    "ready": lambda v, t, a: t._at_wait_ready(5),
    "first model row": lambda v, t, a: t._first_model_row(),
    "live benchmark": lambda v, t, a: _shim_post(t, a),
}


@pytest.mark.parametrize("site", SITES)
def test_header_on_every_call(vllm, host, tools, keyed, monkeypatch, site):
    host.cfg.VLLM_LORA_ENABLED = True
    _wire_forward(vllm, monkeypatch, lambda url, **kw: keyed.reply("POST", url, **kw))
    SITES[site](vllm, tools, keyed)
    assert keyed.seen and keyed.keys() == [BEARER["Authorization"]] * len(keyed.seen)


def test_no_other_request_to_vllm_in_the_providers():
    """The session and the URL are only used inside the one request helper and the listed exceptions."""
    v = (ROOT / "providers" / "vllm.py").read_text()
    t = (ROOT / "providers" / "vllm_tools.py").read_text()
    assert v.count("_get_session()") == 2 and "_get_session" not in t
    assert t.count("_shim.Shim(") == 1 and v.count("openai_forward(") == 4


@pytest.mark.parametrize("site", SITES)
def test_no_header_argument_without_a_key(vllm, host, tools, api, monkeypatch, site):
    api.key, host.cfg.VLLM_LORA_ENABLED = None, True
    seen = []
    real = api.reply
    api.reply = lambda m, u, **kw: seen.append(kw) or real(m, u, **kw)
    _wire_forward(vllm, monkeypatch, lambda url, **kw: api.reply("POST", url, **kw))
    SITES[site](vllm, tools, api)
    assert seen and all(k.get("headers") in (None, {"Content-Type": "application/json"}) for k in seen)
    assert site.startswith(("chat", "completions")) or all("headers" not in k for k in seen)


def test_forward_without_key_unchanged(vllm, host, monkeypatch):
    calls = []
    _wire_forward(vllm, monkeypatch, lambda url, **kw: calls.append((url, kw)) or Api(None).reply("POST", url))
    fwd = vllm._shared.openai_forward
    asyncio.run(fwd("chat", _request(b"{}"), "http://h:1/"))
    asyncio.run(fwd("chat", _request(b"{}"), "http://h:1/", extra_headers=BEARER))
    base = {"data": b"{}", "timeout": (5, vllm._shared.OPENAI_READ_TIMEOUT_S)}
    json_type = {"Content-Type": "application/json"}
    assert calls == [("http://h:1/v1/chat", {**base, "headers": json_type}),
                     ("http://h:1/v1/chat", {**base, "headers": {**json_type, **BEARER}, "auth": vllm._shared.keep_headers})]


def test_the_shim_asks_for_the_key_on_each_request_and_reports_a_refusal(vllm, host, tools, keyed):
    sh = tools._open_shim(URL)
    direct = {"auth": vllm._shared.keep_headers, "proxies": {"http": "", "https": ""}}
    assert sh.auth() == {"headers": BEARER, **direct}
    sh.auth()["proxies"]["all"] = "changed by the library"
    assert sh.auth() == {"headers": BEARER, **direct}
    hook = sh.session.hooks["response"][-1]
    hook(SimpleNamespace(status_code=401, request=SimpleNamespace(headers=dict(BEARER))))
    assert sh.auth() == direct and vllm.auth_headers() == {}


@pytest.fixture(autouse=True)
def _session_with_hooks(mods, monkeypatch):
    monkeypatch.setattr(mods[2]._shim.requests, "Session",
                        lambda: SimpleNamespace(hooks={"response": []}, close=lambda: None), raising=False)


# ── a configured key and an address that detection chose ──

EVE = dict(unit="", unit_path="", unit_user="", unit_state="", process_user="eve", port=9999, pid=7000,
           api_url="http://127.0.0.1:9999", trusted=False)
MINE = {**EVE, "process_user": "ana", "trusted": True}
EVE_URL, OWN_BEARER = EVE["api_url"], {"Authorization": f"Bearer {OWN}"}


@pytest.fixture
def own_key(vllm, host, api):
    """VLLM_API_KEY is set and the API address is the default one; the API wants that key."""
    host.cfg.VLLM_API_KEY, api.key, host.units = OWN, OWN, {}
    return api


def test_another_users_server_does_not_get_the_configured_key(vllm, tools, host, own_key):
    host.det = det(**EVE)
    vllm.vllm_startup_detect()
    _ticks(vllm, host, 100)
    assert host.cfg.VLLM_API_URL == EVE_URL and set(own_key.keys()) == {None}
    block = vllm.vllm_settings_block()
    assert (block["needs_key"], block["key_set"], block["settings_source"]) == (True, False, "detected")
    assert "Press Save" in block["key_note"] and "VLLM_API_KEY" in block["key_note"] and OWN not in repr(block)
    assert vllm.vllm_models_endpoint()["error"] == block["key_note"]
    assert tools._not_serving("other")["error"] == block["key_note"]


def test_save_sends_the_key_to_another_users_server(vllm, host, own_key):
    host.det = det(**EVE)
    vllm.vllm_startup_detect()
    vllm.collect_vllm_for_metrics()
    assert vllm.vllm_settings_save({})["saved"]["VLLM_API_URL"] == EVE_URL
    assert vllm.collect_vllm_for_metrics()["models"] == ["org/m"] and vllm.vllm_settings_block()["key_note"] == ""
    host.clock[0] += 400
    vllm.vllm_startup_detect()
    assert vllm.auth_headers() == OWN_BEARER


@pytest.mark.parametrize("kw", [
    {"port": 9999, "api_url": EVE_URL}, {**CONTAINER, "api_url": "http://127.0.0.1:9999"},
    {**CONTAINER, "api_url": "http://172.17.0.2:8000", "stable_url": False}, MINE],
    ids=["service", "container", "container address", "own user"])
def test_a_trusted_server_gets_the_configured_key(vllm, host, own_key, kw):
    host.det = det(**kw)
    vllm.vllm_startup_detect()
    assert host.cfg.VLLM_API_URL == kw["api_url"] and vllm.vllm_settings_block()["key_note"] == ""
    assert vllm.collect_vllm_for_metrics()["models"] == ["org/m"]
    assert set(own_key.keys()) == {OWN_BEARER["Authorization"]}


@pytest.mark.parametrize("site", SITES)
def test_no_call_sends_the_key_to_an_untrusted_server(vllm, host, tools, own_key, monkeypatch, site):
    host.det, host.cfg.VLLM_LORA_ENABLED = det(**EVE), True
    vllm.vllm_startup_detect()
    _wire_forward(vllm, monkeypatch, lambda url, **kw: own_key.reply("POST", url, **kw))
    SITES[site](vllm, tools, own_key)
    assert own_key.seen and set(own_key.keys()) == {None}
    assert tools._bench_env(["x", "--result-filename", "r"], EVE_URL) == {}


def test_a_trusted_server_replaced_by_an_untrusted_one(vllm, host, tools, own_key):
    host.det = det(**{**MINE, "port": 9001, "api_url": "http://127.0.0.1:9001"})
    vllm.vllm_startup_detect()
    sh = tools._open_shim(host.cfg.VLLM_API_URL)
    assert vllm.auth_headers() == OWN_BEARER == sh.auth()["headers"]
    host.det = det(**EVE)
    vllm.vllm_startup_detect()
    assert host.cfg.VLLM_API_URL == EVE_URL and vllm.auth_headers() == {} and "headers" not in sh.auth()
    host.det = det(**MINE)
    vllm.vllm_startup_detect()
    assert vllm.auth_headers() == OWN_BEARER
    host.cfg.VLLM_API_URL = "http://127.0.0.1:9001"
    assert vllm.auth_headers() == {}


@pytest.mark.parametrize("now", [EVE, NOTHING, {**MINE, "api_url": ""}, {**MINE, "running": False},
                                 {**MINE, "api_url": "http://127.0.0.1:9001"}, {**MINE, "api_url": "https://127.0.0.1:9999"}],
                         ids=["other owner", "gone", "no address", "stopped", "other port", "other scheme"])
def test_trust_ends_when_a_pass_does_not_confirm_the_address(vllm, host, own_key, monkeypatch, now):
    host.det = det(**MINE)
    vllm.vllm_startup_detect()
    assert vllm.auth_headers() == OWN_BEARER
    monkeypatch.setattr(vllm, "_apply_detection", lambda *_a: None)
    host.det = det(**now)
    vllm.vllm_startup_detect()
    assert vllm.auth_headers() == {}


@pytest.mark.parametrize("key", ["configured", "detected"])
def test_a_swap_between_two_polls_is_found_by_the_next_pass(vllm, host, own_key, key):
    host.det = det(**MINE)
    if key == "detected":
        host.cfg.VLLM_API_KEY, host.key = "", OWN
    vllm.vllm_startup_detect()
    _ticks(vllm, host, 5)
    assert vllm._api_ok is True and vllm.auth_headers() == OWN_BEARER
    host.det, host.key = det(**EVE), ""
    _ticks(vllm, host, 61)
    assert vllm.auth_headers() == {}


@pytest.mark.parametrize("how", ["no key", "saved", "loaded address"])
def test_passes_stop_when_no_key_goes_to_a_detected_address(vllm, host, own_key, how):
    host.det = det(**MINE)
    if how == "no key":
        host.cfg.VLLM_API_KEY, own_key.key = "", None
    if how == "loaded address":
        host.cfg.VLLM_API_URL = EVE_URL
    vllm.vllm_startup_detect()
    if how == "saved":
        vllm.vllm_settings_save({})
    _ticks(vllm, host, 70)
    assert vllm._api_ok is True and len(host.detect_calls) == 1


def test_only_a_service_from_the_config_is_given_to_the_detector(vllm, host, own_key, monkeypatch):
    seen = []
    real = host.detect
    monkeypatch.setattr(vllm, "_detect_module", lambda: SimpleNamespace(
        detect=lambda **kw: seen.append((kw["unit_hint"], kw["unit_given"])) or real(**kw), read_key=host.read_key))
    host.det = det(unit="ci.service", port=9999, api_url=EVE_URL, trusted=False)
    vllm.vllm_startup_detect()
    vllm.vllm_startup_detect()
    assert vllm.auth_headers() == {}
    vllm.vllm_settings_save({})
    vllm.vllm_startup_detect()
    assert seen == [("vllm.service", True), ("ci.service", False), ("ci.service", True)]


def test_the_address_from_the_config_keeps_the_key(vllm, host, own_key):
    default = host.cfg.VLLM_API_URL
    assert vllm.auth_headers() == OWN_BEARER
    host.det = det(**EVE)
    vllm.vllm_startup_detect()
    assert vllm.auth_headers() == {}
    host.det = det(**{**EVE, "port": 8000, "api_url": "http://127.0.0.1:8000"})
    vllm.vllm_startup_detect()
    assert vllm._same_url(host.cfg.VLLM_API_URL, default) and vllm.auth_headers() == OWN_BEARER


def test_a_reloaded_config_starts_with_its_own_address(vllm, host, own_key):
    host.det = det(**EVE)
    vllm.vllm_startup_detect()
    vllm.set_context(SimpleNamespace(config=SimpleNamespace(VLLM_API_URL=EVE_URL, VLLM_API_KEY=OWN)))
    assert vllm.auth_headers() == OWN_BEARER


def test_an_address_save_cannot_keep_names_the_setting(vllm, host, own_key):
    host.det = det(**{**CONTAINER, "api_url": "http://172.17.0.2:8000", "stable_url": False, "trusted": False})
    vllm.vllm_startup_detect()
    note = vllm.vllm_settings_block()["key_note"]
    assert "Save" not in note and "VLLM_API_URL to http://172.17.0.2:8000" in note


@pytest.mark.parametrize("slow_first", [False, True])
@pytest.mark.parametrize("now,kept", [(MINE, True), (EVE, False), (NOTHING, False)], ids=["same", "other owner", "gone"])
def test_a_lost_connection_asks_who_is_there_now(vllm, host, own_key, monkeypatch, slow_first, now, kept):
    def slow(*_a, **_k):
        raise OSError("read timed out")
    host.det = det(**MINE)
    vllm.vllm_startup_detect()
    vllm.collect_vllm_for_metrics()
    host.clock[0] += 100
    if slow_first:
        monkeypatch.setattr(vllm, "_get_session", lambda: SimpleNamespace(get=slow))
        vllm.collect_vllm_for_metrics()
        vllm.vllm_redetect_tick()
        host.clock[0] += 31
    assert vllm._early_due is False
    monkeypatch.setattr(vllm, "_get_session", lambda: SimpleNamespace(get=host.get))
    vllm.collect_vllm_for_metrics()
    assert vllm._early_due is True
    host.det = det(**now)
    vllm.vllm_redetect_tick()
    assert vllm.auth_headers() == (OWN_BEARER if kept else {})
    vllm.collect_vllm_for_metrics()
    assert vllm.auth_headers() == {}


def test_a_server_started_again_by_hand_gets_the_key_back(vllm, host, own_key, monkeypatch):
    host.det = det(**MINE)
    vllm.vllm_startup_detect()
    vllm.collect_vllm_for_metrics()
    monkeypatch.setattr(vllm, "_get_session", lambda: SimpleNamespace(get=host.get))
    host.det = det(**NOTHING)
    _ticks(vllm, host, 10)
    assert vllm.auth_headers() == {}
    monkeypatch.setattr(vllm, "_get_session", own_key.session)
    host.det = det(**MINE)
    _ticks(vllm, host, 2)
    assert vllm.collect_vllm_for_metrics()["models"] == ["org/m"]


# ── a restart, a key that is found late, and who holds the port ──

def _down(vllm, host, monkeypatch, api, down=True):
    monkeypatch.setattr(vllm, "_get_session", (lambda: SimpleNamespace(get=host.get)) if down else api.session)


def _passes(host, monkeypatch, vllm):
    """The times of the detection passes from now on."""
    at, real = [], host.detect
    monkeypatch.setattr(vllm, "_detect_module", lambda: SimpleNamespace(
        detect=lambda **kw: at.append(host.clock[0]) or real(**kw), read_key=host.read_key))
    return at


LOADING = dict(pid=5000, trusted=False, holds_port=False)


def test_a_restarted_server_gets_its_new_key_at_the_first_refusal(vllm, host, keyed, monkeypatch):
    _ticks(vllm, host, 1)
    _down(vllm, host, monkeypatch, keyed)
    host.det, host.key, keyed.key = det(**LOADING), K2, K2
    _ticks(vllm, host, 2)
    assert vllm._found_key is None and len(host.detect_calls) == 2
    host.det = det(pid=5000)
    _down(vllm, host, monkeypatch, keyed, False)
    _ticks(vllm, host, 1)
    assert vllm.collect_vllm_for_metrics()["models"] == ["org/m"] and len(host.detect_calls) == 3


def test_a_wrong_key_after_a_restart_skips_the_wait_once(vllm, host, keyed, monkeypatch):
    _ticks(vllm, host, 1)
    _down(vllm, host, monkeypatch, keyed)
    _ticks(vllm, host, 1)
    keyed.key, host.det = "test-other-key", det(pid=5000)
    keyed.seen.clear()
    _down(vllm, host, monkeypatch, keyed, False)
    at = _passes(host, monkeypatch, vllm)
    _ticks(vllm, host, 30)
    # Once as the key of the old process and once as the one of the new process.
    assert keyed.keys().count(BEARER["Authorization"]) == 2 and at[0] == 1015.0
    assert all(b - a >= 30 for a, b in zip(at, at[1:]))


def test_a_configured_key_is_not_held_after_loading(vllm, host, own_key, monkeypatch):
    host.det = det(**{**MINE, **LOADING})
    _down(vllm, host, monkeypatch, own_key)
    vllm.vllm_startup_detect()
    _ticks(vllm, host, 2)
    assert host.cfg.VLLM_API_URL == EVE_URL and vllm.auth_headers() == {}
    host.det = det(**{**MINE, "pid": 5000})
    _down(vllm, host, monkeypatch, own_key, False)
    _ticks(vllm, host, 1)
    assert vllm.auth_headers() == OWN_BEARER and vllm.collect_vllm_for_metrics()["models"] == ["org/m"]


def test_a_server_that_answers_after_loading_is_read_again_once(vllm, host, api, monkeypatch):
    api.key, host.det = None, det(**LOADING)
    _down(vllm, host, monkeypatch, api)
    vllm.vllm_startup_detect()
    _ticks(vllm, host, 2)
    _down(vllm, host, monkeypatch, api, False)
    n = len(host.detect_calls)
    _ticks(vllm, host, 20)
    assert len(host.detect_calls) == n + 1


@pytest.mark.parametrize("key", ["", OWN], ids=["no key", "held key"])
def test_a_refusing_server_is_read_again_every_30_s_for_10_minutes(vllm, host, api, monkeypatch, key):
    host.cfg.VLLM_API_KEY, host.det = key, det(**{**CONTAINER, "trusted": False})
    vllm.vllm_startup_detect()
    at = _passes(host, monkeypatch, vllm)
    _ticks(vllm, host, 260)
    gaps = [b - a for a, b in zip(at, at[1:])]
    assert set(gaps[:19]) == {30.0} and set(gaps[20:]) == {300.0} and len(at) >= 21
    host.key = KEY
    if not key:
        _ticks(vllm, host, 61)
        assert vllm.collect_vllm_for_metrics()["models"] == ["org/m"]


def test_a_container_key_that_becomes_readable_is_used_within_30_s(vllm, host, api):
    host.det = det(**CONTAINER)
    vllm.vllm_startup_detect()
    _ticks(vllm, host, 5)
    host.key = KEY
    _ticks(vllm, host, 7)
    assert vllm.collect_vllm_for_metrics()["models"] == ["org/m"]


def test_a_key_for_a_saved_network_address_needs_a_server_on_every_address(vllm, host, api, monkeypatch):
    import ipaddress
    host.key, host.cfg.VLLM_API_URL, host.cfg._explicit_keys = KEY, "http://192.0.2.5:8001", {"VLLM_API_URL"}
    monkeypatch.setattr(vllm, "_detect_module", lambda: SimpleNamespace(
        detect=host.detect, read_key=host.read_key, _own_ips=lambda _net: {ipaddress.ip_address("192.0.2.5")}))
    for listen, sent in (("0.0.0.0", BEARER), ("127.0.0.1", {}), ("", {})):
        host.det = det(listen=listen)
        vllm.vllm_startup_detect()
        assert vllm.auth_headers() == sent


@pytest.mark.parametrize("key", ["configured", "detected"])
def test_a_server_that_does_not_hold_its_port_gets_no_key(vllm, host, own_key, key):
    if key == "detected":
        host.cfg.VLLM_API_KEY, host.key = "", OWN
    host.det = det(**{**MINE, "holds_port": False})
    vllm.vllm_startup_detect()
    vllm.collect_vllm_for_metrics()
    assert host.cfg.VLLM_API_URL == EVE_URL and set(own_key.keys()) == {None} and host.key_reads == []
    error = vllm.vllm_models_endpoint()["error"]
    assert error == (vllm.NEEDS_KEY if key == "detected" else vllm.key_note()) and error


@pytest.mark.parametrize("key", ["configured", "detected"])
@pytest.mark.parametrize("refuses", [True, False], ids=["other process wants a key", "other process answers all"])
def test_the_key_through_a_loss_another_process_and_the_real_server(vllm, host, own_key, monkeypatch, key, refuses):
    if key == "detected":
        host.cfg.VLLM_API_KEY, host.key = "", OWN
    host.det = det(**MINE)
    vllm.vllm_startup_detect()
    _ticks(vllm, host, 2)
    assert vllm.auth_headers() == OWN_BEARER and vllm._api_ok is True
    _down(vllm, host, monkeypatch, own_key)
    vllm.collect_vllm_for_metrics()
    assert vllm.auth_headers() == {}
    # Another process has the port before the pass ran, and for a while after it.
    _down(vllm, host, monkeypatch, own_key, False)
    own_key.key = "test-other-key" if refuses else None
    own_key.seen.clear()
    host.det = det(**{**EVE, "holds_port": False})
    vllm.collect_vllm_for_metrics()
    _ticks(vllm, host, 20)
    assert own_key.seen and set(own_key.keys()) == {None}
    _down(vllm, host, monkeypatch, own_key)
    _ticks(vllm, host, 2)
    _down(vllm, host, monkeypatch, own_key, False)
    own_key.key, host.det = OWN, det(**{**MINE, "pid": 7001})
    _ticks(vllm, host, 2)
    assert vllm.auth_headers() == OWN_BEARER and vllm.collect_vllm_for_metrics()["models"] == ["org/m"]


def test_a_held_key_gets_its_pass_while_the_server_answers_all(vllm, host, own_key, monkeypatch):
    own_key.key, host.det = None, det(**MINE)
    vllm.vllm_startup_detect()
    _ticks(vllm, host, 2)
    _down(vllm, host, monkeypatch, own_key)
    vllm.collect_vllm_for_metrics()
    _down(vllm, host, monkeypatch, own_key, False)
    vllm.collect_vllm_for_metrics()
    assert vllm._api_ok is True and vllm.auth_headers() == {}
    vllm.vllm_redetect_tick()
    assert vllm.auth_headers() == OWN_BEARER
    # Without a loss a held key is looked at every 300 s.
    vllm._adopted = vllm._adopted._replace(trusted=False)
    n = len(host.detect_calls)
    _ticks(vllm, host, 65)
    assert len(host.detect_calls) > n and vllm.auth_headers() == OWN_BEARER


@pytest.mark.parametrize("key", ["configured", "detected"])
def test_a_loss_before_the_first_answer_takes_the_key_too(vllm, host, own_key, monkeypatch, key):
    if key == "detected":
        host.cfg.VLLM_API_KEY, host.key = "", OWN
    host.det = det(**MINE)
    vllm.vllm_startup_detect()
    assert vllm.auth_headers() == OWN_BEARER
    _down(vllm, host, monkeypatch, own_key)
    vllm.collect_vllm_for_metrics()
    assert vllm.auth_headers() == {}


@pytest.mark.parametrize("key", ["configured", "detected"])
def test_a_server_that_dies_in_its_first_pass_leaves_no_key(vllm, host, own_key, monkeypatch, key):
    if key == "detected":
        host.cfg.VLLM_API_KEY, host.key = "", OWN
    host.det = det(**MINE)
    real = host.detect

    def detect(**kw):
        found = real(**kw)
        vllm.collect_vllm_for_metrics()
        return found
    monkeypatch.setattr(vllm, "_detect_module", lambda: SimpleNamespace(detect=detect, read_key=host.read_key))
    _down(vllm, host, monkeypatch, own_key)
    vllm.vllm_startup_detect()
    assert host.cfg.VLLM_API_URL == EVE_URL and vllm.auth_headers() == {}


class _Refused(OSError):
    """requests.exceptions.ConnectionError for the request handlers."""


@pytest.mark.parametrize("key", ["configured", "detected"])
@pytest.mark.parametrize("site", [s for s in SITES if s != "sample"])
def test_a_request_that_finds_the_server_gone_ends_the_permission(vllm, host, tools, own_key, monkeypatch, site, key):
    if key == "detected":
        host.cfg.VLLM_API_KEY, host.key = "", OWN
    host.det, host.cfg.VLLM_LORA_ENABLED = det(**MINE), True
    vllm.vllm_startup_detect()
    monkeypatch.setattr(vllm.requests, "exceptions", SimpleNamespace(ConnectionError=_Refused), raising=False)
    monkeypatch.setattr(tools._shim.requests, "RequestException", OSError, raising=False)
    real, sent = own_key.reply, []

    def gone(method, url, **kw):
        sent.append((kw.get("headers") or {}).get("Authorization"))
        raise _Refused("refused")
    own_key.reply = gone
    _wire_forward(vllm, monkeypatch, lambda url, **kw: own_key.reply("POST", url, **kw))
    for _ in range(2):
        with contextlib.suppress(Exception):
            SITES[site](vllm, tools, own_key)
    assert sent[0] == OWN_BEARER["Authorization"] and set(sent[1:]) == {None}
    assert vllm.auth_headers() == {}
    own_key.reply = real


# ── redirects, with the real HTTP library ──

@pytest.fixture
def servers():
    """Two local servers: the first redirects to `target`; both record the Authorization header."""
    seen, srvs, state = [], [], {"target": ""}

    def make(name):
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                return

            def do_GET(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append((name, self.headers.get("Authorization")))
                self.send_response(307 if name == "vllm" else 200)
                if name == "vllm":
                    self.send_header("Location", state["target"])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "0")
                self.end_headers()
            do_POST = do_GET
        s = ThreadingHTTPServer(("127.0.0.1", 0), H)
        s.daemon_threads = True
        threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        srvs.append(s)
        return s.server_address[1]
    ports = make("vllm"), make("other")
    yield ports, state, seen
    for s in srvs:
        s.shutdown()
        s.server_close()


@pytest.mark.skipif(real_requests is None, reason="requests is not installed")
@pytest.mark.parametrize("name", ["127.0.0.1", "localhost"])
@pytest.mark.parametrize("site", ["models page", "lora load", "chat", "live benchmark"])
def test_a_redirect_elsewhere_loses_the_key(vllm, host, tools, monkeypatch, servers, site, name):
    (port, other), state, seen = servers
    monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo)
    state["target"] = f"http://{name}:{other}/v1/x"
    host.cfg.VLLM_API_URL, host.cfg.VLLM_API_KEY, host.cfg.VLLM_LORA_ENABLED = f"http://127.0.0.1:{port}", OWN, True
    session = real_requests.Session()
    session.trust_env = False
    monkeypatch.setattr(vllm, "_get_session", lambda: session)
    _wire_forward(vllm, monkeypatch, session.post)
    if site == "live benchmark":
        sh = tools._open_shim(tools._url())
        sh.session = session
        session.post(sh.upstream + "/v1/chat/completions", json={}, timeout=5, **sh.auth())
    else:
        SITES[site](vllm, tools, None)
    session.close()
    assert seen == [("vllm", f"Bearer {OWN}"), ("other", None)]


@pytest.fixture
def proxied(monkeypatch, tmp_path, servers):
    """Proxy variables that point at the second server, and a netrc entry for every host."""
    other = servers[0][1]
    rc = tmp_path / "netrc"
    rc.write_text("default login a password b\n")
    rc.chmod(0o600)
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{other}")
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NETRC", str(rc))
    monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo)


@pytest.mark.skipif(real_requests is None, reason="requests is not installed")
@pytest.mark.parametrize("site", ["models page", "lora load", "chat", "chat stream", "live benchmark"])
def test_a_proxy_or_netrc_never_gets_or_replaces_the_key(vllm, host, tools, monkeypatch, servers, proxied, site):
    (port, other), state, seen = servers
    state["target"] = f"http://127.0.0.1:{other}/v1/x"
    host.cfg.VLLM_API_URL, host.cfg.VLLM_API_KEY, host.cfg.VLLM_LORA_ENABLED = f"http://127.0.0.1:{port}", OWN, True
    session = real_requests.Session()
    monkeypatch.setattr(vllm, "_get_session", lambda: session)
    _wire_forward(vllm, monkeypatch, real_requests.post)
    if site == "live benchmark":
        monkeypatch.setattr(tools._shim.requests, "Session", real_requests.Session)
        sh = tools._open_shim(tools._url())
        sh.session.post(sh.upstream + "/v1/chat/completions", json={}, timeout=5, **sh.auth())
        sh.session.close()
    else:
        SITES[site](vllm, tools, None)
    session.close()
    assert [s[0] for s in seen] == ["vllm", "other"] and seen[0][1] == f"Bearer {OWN}"
    assert OWN not in str(seen[1][1])


@pytest.mark.skipif(real_requests is None, reason="requests is not installed")
def test_another_computer_keeps_the_proxy_but_not_the_netrc_entry(vllm, host, monkeypatch, servers, proxied):
    _ports, _state, seen = servers
    host.cfg.VLLM_API_URL, host.cfg.VLLM_API_KEY = "http://192.0.2.7:1", OWN
    session = real_requests.Session()
    monkeypatch.setattr(vllm, "_get_session", lambda: session)
    vllm.vllm_models_endpoint()
    session.close()
    assert seen == [("other", f"Bearer {OWN}")]


@pytest.mark.skipif(real_requests is None, reason="requests is not installed")
@pytest.mark.parametrize("name", ["REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"])
@pytest.mark.parametrize("local", [True, False])
@pytest.mark.parametrize("key", [OWN, ""])
def test_the_shim_keeps_the_certificate_variables(vllm, host, tools, monkeypatch, proxied, tmp_path, name, local, key):
    for other in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        monkeypatch.delenv(other, raising=False)
    monkeypatch.setenv(name, str(tmp_path / "ca.pem"))
    monkeypatch.setattr(tools._shim.requests, "Session", real_requests.Session)
    host.cfg.VLLM_API_URL = "https://127.0.0.1:1" if local else "https://vllm.example:1"
    host.cfg.VLLM_API_KEY = key
    monkeypatch.setattr(vllm, "_here_url", "")
    sh, sent = tools._open_shim(tools._url()), []

    def send(request, **kw):
        sent.append((request.headers.get("Authorization"), kw["verify"]))
        raise real_requests.ConnectionError("stop")
    monkeypatch.setattr(sh.session, "send", send)
    with pytest.raises(real_requests.ConnectionError):
        sh.session.post(sh.upstream + "/v1/x", json={}, timeout=5, **sh.auth())
    sh.session.close()
    assert sent[0][1] == (False if local else str(tmp_path / "ca.pem"))
    assert sent[0][0] == f"Bearer {OWN}" if key else sent[0][0].startswith("Basic ")


@pytest.mark.skipif(real_requests is None, reason="requests is not installed")
def test_a_named_address_of_this_computer_skips_the_proxy_but_keeps_the_certificates(
        vllm, host, tools, monkeypatch, proxied, tmp_path):
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(tmp_path / "ca.pem"))
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")
    monkeypatch.setattr(tools._shim.requests, "Session", real_requests.Session)
    host.cfg.VLLM_API_URL = "https://vllm.example:1"
    host.cfg.VLLM_API_KEY = OWN
    monkeypatch.setattr(vllm, "_here_url", host.cfg.VLLM_API_URL)
    sh, sent = tools._open_shim(tools._url()), []

    def send(request, **kw):
        sent.append((kw["verify"], kw["proxies"].get("https")))
        raise real_requests.ConnectionError("stop")
    monkeypatch.setattr(sh.session, "send", send)
    with pytest.raises(real_requests.ConnectionError):
        sh.session.post(sh.upstream + "/v1/x", json={}, timeout=5, **sh.auth())
    sh.session.close()
    assert sent == [(str(tmp_path / "ca.pem"), "")]


def test_calls_without_a_key_keep_their_arguments(vllm, host, api):
    api.key = None
    vllm.vllm_models_endpoint()
    assert api.seen[0][3] == {}


def test_the_bench_child_skips_the_proxy_for_this_computer(vllm, host, tools, keyed, monkeypatch):
    monkeypatch.setenv("no_proxy", "a.example")
    monkeypatch.delenv("NO_PROXY", raising=False)
    env = _run_bench(tools, host, monkeypatch, [])[1]["env"]
    assert env["no_proxy"] == env["NO_PROXY"] == "a.example,127.0.0.1,localhost"
    assert tools.os.environ["no_proxy"] == "a.example" and "NO_PROXY" not in tools.os.environ


# ── who may use the shim ──

def _row(local, remote, uid, state="01"):
    return f"   0: {local} {remote} {state} 00000000:00000000 00:00000000 00000000  {uid}        0 1 1 0 20 0 0 10 -1\n"


@pytest.mark.parametrize("tables,uid", [
    ({"tcp": _row("0100007F:1F41", "0100007F:1F40", 0)}, 0), ({"tcp": _row("0100007F:1F41", "0100007F:1F40", 1234)}, 1234),
    ({"tcp": "", "tcp6": _row("0000000000000000FFFF00000100007F:1F41", "0000000000000000FFFF00000100007F:1F40", 77)}, 77),
    ({"tcp": _row("0100007F:1F41", "0100007F:1F42", 5)}, -1), ({"tcp": _row("0100007F:1F41", "0100007F:1F40", 0, "06")}, -1),
    ({"tcp": _row("0100007F:1F40", "0100007F:1F41", 5)}, -1), ({}, None)])
def test_peer_uid(tools, tmp_path, monkeypatch, tables, uid):
    monkeypatch.setattr(tools._shim.sys, "byteorder", "little")
    for name, text in tables.items():
        (tmp_path / name).write_text("  sl  local_address rem_address   st\n" + text)
    assert tools._shim.peer_uid(("127.0.0.1", 0x1F41), ("127.0.0.1", 0x1F40), str(tmp_path)) == uid


class _PsError(Exception):
    pass


def _psutil(monkeypatch, *procs, old=False):
    """A fake psutil; each process is (uid, connections or an exception)."""
    import sys

    def make(uid, rows):
        def connections(kind):
            assert kind == "tcp"
            if isinstance(rows, Exception):
                raise rows
            return [SimpleNamespace(laddr=a, raddr=b) for a, b in rows]
        info = {"uids": None if uid is None else SimpleNamespace(real=uid, effective=uid)}
        return SimpleNamespace(info=info, **{"connections" if old else "net_connections": connections})
    monkeypatch.setitem(sys.modules, "psutil", SimpleNamespace(
        Error=_PsError, process_iter=lambda _attrs: [make(*p) for p in procs],
        net_connections=lambda *_a, **_k: pytest.fail("needs root on macOS")))


@pytest.mark.parametrize("old", [False, True])
@pytest.mark.parametrize("rows,found", [
    ([(("127.0.0.1", 9), ()), (("127.0.0.1", 1), ("127.0.0.1", 2))], True),
    ([(("::ffff:127.0.0.1", 1), ("::ffff:127.0.0.1", 2))], True),
    ([(("127.0.0.1", 2), ("127.0.0.1", 1))], False), ([(("127.0.0.1", 1), ("127.0.0.1", 3))], False), ([], False)])
def test_the_peer_is_found_among_the_agents_processes_without_proc(tools, monkeypatch, tmp_path, old, rows, found):
    me = tools.os.geteuid()
    _psutil(monkeypatch, (None, []), (me, _PsError()), (me, PermissionError()), (me, rows), old=old)
    uid = tools._shim.peer_uid(("127.0.0.1", 1), ("127.0.0.1", 2), str(tmp_path / "no-proc"))
    assert uid == (me if found else -1)


def test_another_users_peer_is_refused_without_proc(tools, monkeypatch, tmp_path):
    _psutil(monkeypatch, (tools.os.geteuid() + 1, [(("127.0.0.1", 1), ("127.0.0.1", 2))]))
    assert tools._shim.peer_uid(("127.0.0.1", 1), ("127.0.0.1", 2), str(tmp_path / "no-proc")) == -1


def test_without_proc_and_psutil_the_peer_is_unknown(tools, monkeypatch, tmp_path):
    import sys
    monkeypatch.setitem(sys.modules, "psutil", None)
    assert tools._shim.peer_uid(("127.0.0.1", 1), ("127.0.0.1", 2), str(tmp_path / "no-proc")) is None


def test_a_real_connection_is_found_without_proc(tools, monkeypatch, tmp_path):
    """The real psutil, when it is installed, on a connection of this process."""
    pytest.importorskip("psutil")
    monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo)
    with socket.create_server(("127.0.0.1", 0)) as srv, socket.create_connection(srv.getsockname(), timeout=5) as c:
        with srv.accept()[0] as conn:
            assert tools._shim.peer_uid(c.getsockname(), conn.getsockname(), str(tmp_path / "x")) == tools.os.geteuid()


@pytest.mark.parametrize("uid,keyed_shim,ok", [
    ("me", True, True), (0, True, True), (None, True, False), (None, False, True), (99999, True, False), (-1, True, False), (99999, False, True)])
def test_who_may_use_the_shim(tools, monkeypatch, uid, keyed_shim, ok):
    monkeypatch.setattr(tools._shim, "peer_uid", lambda *_a: tools.os.geteuid() if uid == "me" else uid)
    sh = tools._shim.Shim(URL, native=False, **({"headers": BEARER} if keyed_shim else {}))
    got, posted = [], []
    sh.session = SimpleNamespace(post=lambda url, **kw: posted.append(url) or SimpleNamespace(
        status_code=200, iter_lines=lambda: iter(()), close=lambda: None))
    h = SimpleNamespace(client_address=("127.0.0.1", 1), connection=SimpleNamespace(getsockname=lambda: ("127.0.0.1", 2)),
                        path="/v1/chat/completions", headers={"Content-Length": "2"}, close_connection=False,
                        rfile=SimpleNamespace(read=lambda n: b"{}"), server=SimpleNamespace(shim=sh),
                        _send=lambda status, body: got.append(status))
    tools._shim._Handler.do_POST(h)
    assert got == [200 if ok else 403] and bool(posted) is ok


def test_the_peer_is_looked_up_once_per_connection(tools, monkeypatch):
    import http.client
    looks = []
    monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo)
    monkeypatch.setattr(tools._shim, "peer_uid", lambda *a: looks.append(a) or tools.os.geteuid())
    sh = tools._shim.Shim(URL, native=False, headers=BEARER)
    sh.session = SimpleNamespace(close=lambda: None, post=lambda url, **kw: SimpleNamespace(
        status_code=200, iter_lines=lambda: iter(()), close=lambda: None))
    with sh:
        for total in (1, 2):
            c = http.client.HTTPConnection("127.0.0.1", int(sh.url.rsplit(":", 1)[1]), timeout=10)
            for _ in range(3):
                c.request("POST", "/v1/chat/completions", b"{}")
                r = c.getresponse()
                r.read()
                assert r.status == 200
            c.close()
            assert len(looks) == total


def test_a_child_process_passes_the_peer_check(tools):
    """A real child of this process posts through a keyed shim."""
    import subprocess
    import sys
    sh = tools._shim.Shim(URL, native=False, headers=BEARER)
    sh.session = SimpleNamespace(close=lambda: None, post=lambda url, **kw: SimpleNamespace(
        status_code=200, iter_lines=lambda: iter(()), close=lambda: None))
    code = ("import sys,urllib.request as u\n"
            "r=u.Request(sys.argv[1]+'/v1/chat/completions',data=b'{}')\n"
            "print(u.build_opener(u.ProxyHandler({})).open(r,timeout=10).status)")
    with sh:
        with subprocess.Popen([sys.executable, "-c", code, sh.url], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, start_new_session=True) as child:
            out, err = child.communicate(timeout=30)
    assert out.strip() == "200", err


# ── vllm bench serve ──

def _run_bench(tools, host, monkeypatch, switches, lines=("ok",), result=None):
    """Runs the bench job with a fake child; returns (argv, Popen arguments, events, ledger rows)."""
    seen, events, rows = {}, [], []

    class Proc:
        pid = 1

        def __init__(self, cmd, **kw):
            seen.update(cmd=list(cmd), kw=kw)
            out = Path(cmd[cmd.index("--result-dir") + 1], "result.json")
            out.write_text(json.dumps(result or {"output_throughput": 5.0}))
            it = iter([l + "\n" for l in lines])
            self.stdout = SimpleNamespace(readline=lambda: next(it, ""))

        def wait(self, timeout=None):
            return 0
    monkeypatch.setattr(tools.subprocess, "Popen", Proc)
    monkeypatch.setattr(tools.os, "getpgid", lambda pid: 1)
    monkeypatch.setattr(tools._ll, "_bench_put", events.append)
    monkeypatch.setattr(tools._shared, "post_tool_run", lambda *a, **k: rows.append((a[1:], k)))
    monkeypatch.setattr(tools, "_unit_args", lambda: [])
    monkeypatch.setattr(tools.run_conditions, "samples", lambda: (None, None))
    tools._ll._bench_cancel_event.clear()
    tools._bench_run_one("/opt/v/bin/vllm", "org/m", switches)
    return seen["cmd"], seen["kw"], events, rows


def test_bench_key_in_env_not_argv(vllm, host, tools, keyed, monkeypatch):
    cmd, kw, events, rows = _run_bench(tools, host, monkeypatch, [{"flag": "--num-prompts", "value": 5}])
    assert kw["env"]["OPENAI_API_KEY"] == KEY and set(kw["env"]) >= set(tools.os.environ)
    assert KEY not in " ".join(cmd) + repr(events) + repr(rows)
    assert events[-1]["ok"] is True and [e for e in events if e["type"] == "result"][0]["switches"] == [
        {"flag": "--num-prompts", "value": 5}]


def test_bench_without_a_key_starts_as_before(vllm, host, tools, api, monkeypatch):
    assert "env" not in _run_bench(tools, host, monkeypatch, [])[1]


@pytest.mark.parametrize("switches", [
    [{"flag": "--base-url", "value": "http://192.0.2.7:1"}], [{"flag": "--base-url=http://192.0.2.7:1"}],
    [{"flag": "--base_url", "value": "http://192.0.2.7:1"}], [{"flag": "--base-u", "value": "http://192.0.2.7:1"}],
    [{"flag": "--ignore-eos", "value": "--base-url=http://192.0.2.7:1"}],
    [{"flag": "--endpoint", "value": "@192.0.2.7/v1"}], [{"flag": "--endpoint=.evil.example/v1"}]])
def test_bench_of_another_address_gets_no_key(vllm, host, tools, keyed, monkeypatch, switches):
    assert "env" not in _run_bench(tools, host, monkeypatch, switches)[1]


def test_bench_endpoint_path_keeps_the_key(vllm, host, tools, keyed, monkeypatch):
    kw = _run_bench(tools, host, monkeypatch, [{"flag": "--endpoint", "value": "/v1/completions"}])[1]
    assert kw["env"]["OPENAI_API_KEY"] == KEY


def test_bench_events_and_ledger_hide_secrets(vllm, host, tools, keyed, monkeypatch):
    switches = [{"flag": "--hf-token", "value": "hf-fake-1"}, {"flag": "--api_key=zz-fake-2"},
                {"flag": "--header", "value": "Authorization=Bearer zz-fake-3"}, {"flag": "--seed", "value": 1}]
    cmd, _kw, events, rows = _run_bench(
        tools, host, monkeypatch, switches,
        lines=[f"Namespace(api_key='{KEY}', seed=1)", f"sent {KEY} there", "plain  line"],
        result={"output_throughput": 5.0, "note": f"key {KEY}"})
    assert "hf-fake-1" in cmd
    shown = repr(events) + repr(rows)
    for secret in ("hf-fake-1", "zz-fake", KEY):
        assert secret not in shown
    texts = [e["text"] for e in events if e["type"] == "line"]
    assert texts == ["Namespace(api_key='***', seed=1)", "sent *** there", "plain  line"]
    assert switches[0]["value"] == "hf-fake-1"


def test_bench_with_a_switch_that_is_not_an_object_ends_with_an_error(vllm, host, tools, keyed, monkeypatch):
    events = []
    monkeypatch.setattr(tools._ll, "_bench_put", events.append)
    rows = []
    monkeypatch.setattr(tools._shared, "post_tool_run", lambda *a, **k: rows.append(a))
    tools._bench_run_one("/opt/v/bin/vllm", "org/m", ["x", {"flag": "--api-key", "value": KEY}])
    assert [e["type"] for e in events] == ["model_done", "done"] and len(rows) == 1 and KEY not in repr(rows)


def test_bench_and_autotune_say_a_key_is_needed(vllm, host, tools, api):
    host.cfg.VLLM_API_URL = URL
    for r in (tools.vllm_bench_run({}), tools.vllm_autotune_run({"model_ids": ["org/m"]}), tools.vllm_autotune_run({"probe_len": 512}),
              tools.vllm_bench_live_run({"model_id": "org/m", "bench": "throughput_1k"})):
        assert r["ok"] is False and "API key" in r["error"] and "not running" not in r["error"]


# ── redaction ──

LINES = [
    ("vllm serve org/m --api-key K-1 --port 8001", "vllm serve org/m --api-key *** --port 8001"),
    ("vllm serve org/m  --api-key=K-1  --port 8001", "vllm serve org/m  --api-key=***  --port 8001"),
    ("x --api-key K-1 K-2 K-3 --port 1", "x --api-key *** --port 1"),
    ("x --api_key K-1 K-2", "x --api_key ***"),
    ("x --api_key=K-1 --p 1", "x --api_key=*** --p 1"),
    ("x --api-k K-1 -p 1", "x --api-k *** -p 1"),
    ("x --api-ke=K-1", "x --api-ke=***"),
    ("x --api-key 'K-1 K-2' \"K-3\" --p", "x --api-key *** --p"),
    ("x --api-key \"K-1", "x --api-key ***"),
    ("x --hf-token K-1 org/m", "x --hf-token *** org/m"),
    ("x --hf-tok=K-1", "x --hf-tok=***"),
    ("argv[]=/v/vllm serve --api-key K-1 ; ignore_errors=no", "argv[]=/v/vllm serve --api-key *** ; ignore_errors=no"),
    ("['serve', '--api-key', 'K-1', 'K-2', '--port', '1']", "['serve', '--api-key', *** '--port', '1']"),
    ("Environment=VLLM_API_KEY=K-1", "Environment=VLLM_API_KEY=***"),
    ('Environment="VLLM_API_KEY=K-1 K-2" "A=b"', 'Environment="VLLM_API_KEY=***" "A=b"'),
    ("env HF_TOKEN=K-1,K-2 vllm", "env HF_TOKEN=*** vllm"),
    ("non-default args: {'api_key': ['K-1', 'K-]2'], 'port': 1}", "non-default args: {'api_key': ***, 'port': 1}"),
    ("Namespace(api_key=['K-1'], hf_token='K-2', port=1)", "Namespace(api_key=***, hf_token=***, port=1)"),
    ('{"api_key": "K-1", "x": 2}', '{"api_key": ***, "x": 2}'),
    ("\x1b[0mapi_key='K-1' z", "\x1b[0mapi_key=*** z"),
    ("Authorization: Bearer K-1", "Authorization: Bearer ***"),
    ("'--api_key=K-1' --header 'Authorization=Bearer K-2'", "'--api_key=***' --header 'Authorization=Bearer ***'"),
    ("\"x VLLM_API_KEY=K-1\" \"--hf-token\" K-2", '"x VLLM_API_KEY=*** ***'),
    ("'--api-key=K-1' '--hf-token K-2'", "'--api-key=***' '--hf-token ***"),
    ("sh -c 'HF_TOKEN=K-1 vllm' --api-key K-2", "sh -c 'HF_TOKEN=***' --api-key ***"),
]
LINES += [(f"x {name}{q}K-1 K-2", f"x {name.rstrip('[')}***") for q in "\"'" for name in (
    "api_key: ", "api_key=", "api_key=[", "'api_key': ", "VLLM_API_KEY=", "--hf-token ", "--api-key=")]
LINES += [("api_key=b'K-1 K-2', x=1", "api_key=***, x=1"), ("api_key=['K-1', \"K-2 K-3", "api_key=***")]
PLAIN = ["", "  max_tokens=128,  skip_special_tokens=True", "api_key=None, hf_token=None", "MAX_TOKENS=5  x",
         "\tINFO:  the api key is needed", "vllm serve org/m-hft-7b --port  8001", "tokenizer='org/m'",
         "--hf-overrides {} --hf-config-path /x", "--api-server-count 2", "   Active: active (running) since Fri  "]


@pytest.mark.parametrize("line,want", LINES)
def test_a_line_with_a_secret_is_redacted(tools, line, want):
    rc = tools.run_conditions
    assert rc.redact_line(line) == want and "K-" not in want
    assert rc.redact_line(want) == want


@pytest.mark.parametrize("line", PLAIN)
def test_other_lines_stay_byte_for_byte(tools, line):
    assert tools.run_conditions.redact_line(line) == line


@pytest.mark.parametrize("cmd,want", [
    ("v --api-key a b c --port 1", "v --api-key *** *** *** --port 1"), ("v --api_key a b", "v --api_key *** ***"),
    ("v --api-k a b -x", "v --api-k *** *** -x"), ("v --api_key=a --p", "v --api_key=*** --p"),
    ("v --hf_token a org/m", "v --hf_token *** org/m"), ("v --hf-tok=a", "v --hf-tok=***"),
    ("v --api-server-count 2 --hf-overrides {}", "v --api-server-count 2 --hf-overrides {}")])
def test_recorded_command_redaction(tools, cmd, want):
    assert tools.run_conditions.redact_cmd(cmd) == want


@pytest.mark.parametrize("key,line,want", [
    ("abc", "sent abc, 'abc' and abcd ab-c x-abc", "sent ***, '***' and abcd ab-c x-abc"),
    ("a.c", "a.c abc", "*** abc"), ("test-key-1", "xtest-key-1y", "x***y")])
def test_a_key_that_stands_alone_is_hidden(vllm, host, key, line, want):
    host.cfg.VLLM_API_KEY = key
    assert vllm.hide_secrets(line) == want


def test_recent_keys_stay_hidden_after_the_server_is_gone(vllm, host, keyed):
    host.det = det(running=False, pid=None)
    vllm.vllm_startup_detect()
    assert vllm.auth_headers() == {} and vllm.hide_secrets(f"x {KEY}") == "x ***"
    for n in range(40):
        host.det, host.key = det(pid=100 + n), f"test-key-{100 + n}"
        vllm.vllm_startup_detect()
    assert vllm.hide_secrets("test-key-139 test-key-138") == "*** ***" and len(vllm._seen_keys) <= 16
    vllm.set_context(SimpleNamespace(config=SimpleNamespace(VLLM_API_URL=URL)))
    assert vllm.hide_secrets("test-key-139") == "***"


def test_a_replaced_configured_key_stays_hidden(vllm, host):
    host.cfg.VLLM_API_KEY = OWN
    vllm.set_context(SimpleNamespace(config=SimpleNamespace(VLLM_API_URL=URL, VLLM_API_KEY="other-key-3")))
    assert vllm.hide_secrets(f"{OWN} other-key-3") == "*** ***"


def test_a_number_as_key_does_not_break_the_journal_reading(vllm, host, tools, monkeypatch):
    host.cfg.VLLM_API_KEY = "4096"
    events = []
    monkeypatch.setattr(tools._ll, "_autotune_put", events.append)
    monkeypatch.setattr(tools._ll, "_autotune_track_aux", lambda p: None)
    monkeypatch.setattr(tools._ll, "_autotune_untrack_aux", lambda: None)
    tools._ll._autotune_cancel_event.clear()

    class Proc:
        def __init__(self, *_a, **_k):
            it = iter(["GPU KV cache size: 4096 tokens\n", "Maximum concurrency for 4096 tokens per request: 1.00x\n"])
            self.stdout = SimpleNamespace(readline=lambda: next(it, ""))

        def kill(self): pass
    monkeypatch.setattr(tools.subprocess, "Popen", Proc)
    res = tools._at_watch_journal("v.service", 5, "load")
    assert (res["outcome"], res["kv_tokens"], res["max_conc"]) == ("kv", 4096, 1.0)
    assert events[0]["text"] == "GPU KV cache size: *** tokens"


def test_a_long_line_is_redacted_quickly(tools):
    t0 = time.perf_counter()
    for text in ("\"'" * 20000, "api_key=[" + "'" * 20001, "--api-key " + "a " * 20000, "_KEY" * 10000, "A" * 40000):
        tools.run_conditions.redact_line(text)
    assert time.perf_counter() - t0 < 3


STATUS = f"""● my-vllm.service - vLLM
     Loaded: loaded  (/etc/systemd/system/my-vllm.service; enabled)
     CGroup: /system.slice/my-vllm.service
             └─4242 /opt/v/bin/python /opt/v/bin/vllm serve org/m --api-key {KEY} {K2} --port 8001

Dec 26 host vllm[4242]: non-default args: {{'api_key': ['{KEY}', '{K2}']}}
Dec 26 host vllm[4242]:   Started   server
"""


def test_status_log_and_stream_hide_the_key(vllm, host, keyed, monkeypatch):
    host.sudo.stdout = STATUS
    out = vllm.vllm_server_status_endpoint()["output"]
    assert KEY not in out and K2 not in out
    before, after = STATUS.split("\n"), out.split("\n")
    assert [i for i, (a, b) in enumerate(zip(before, after)) if a != b] == [3, 5] and len(before) == len(after)
    host.journal.stdout = f"args: --api-key {KEY}\nraw {KEY}\nVLLM_API_KEY={K2}\n  a  b\n"
    assert vllm.vllm_log_tail()["lines"] == ["args: --api-key ***", "raw ***", "VLLM_API_KEY=***", "  a  b"]
    sub = vllm._log_state.subscribe()

    class Proc:
        def __init__(self, *_a, **_k):
            it = iter([f"x --api-key {KEY} {K2}\n".encode(), f"raw {KEY}\n".encode(), b"a  b\n"])
            self.stdout = SimpleNamespace(readline=lambda: next(it, b""))

        def terminate(self): pass
        def wait(self, timeout=None): return 0
    monkeypatch.setattr(vllm._shared.subprocess, "Popen", Proc)
    vllm._log_state.streaming = True
    vllm._vllm_log_streamer()
    got = [sub.queue.get_nowait() for _ in range(sub.queue.qsize())]
    vllm._log_state.unsubscribe(sub)
    assert got == ["x --api-key ***", "raw ***", "a  b"]


def test_autotune_events_and_records_hide_the_key(vllm, host, tools, keyed, monkeypatch):
    events = []
    monkeypatch.setattr(tools._ll, "_autotune_put", events.append)
    monkeypatch.setattr(tools._ll, "_autotune_track_aux", lambda p: None)
    monkeypatch.setattr(tools._ll, "_autotune_untrack_aux", lambda: None)
    tools._ll._autotune_cancel_event.clear()

    class Proc:
        def __init__(self, *_a, **_k):
            it = iter([f"non-default args: {{'api_key': ['{KEY}', '{K2}']}}\n",
                       f"ValueError: bad --api-key {K2} {KEY}\n"])
            self.stdout = SimpleNamespace(readline=lambda: next(it, ""))

        def kill(self): pass
    monkeypatch.setattr(tools.subprocess, "Popen", Proc)
    res = tools._at_watch_journal("my-vllm.service", 5, "load")
    assert res["outcome"] == "fatal" and res["fatal_line"] == "ValueError: bad --api-key ***"
    head, args = ["/opt/v/bin/vllm", "serve", "org/m"], vllm.split_exec(["v", "--api-key", KEY, K2, "--port", "8001"])[1]
    wrote = []
    monkeypatch.setattr(tools, "_edited", lambda *a: False)
    monkeypatch.setattr(vllm, "read_exec", lambda u: {"ok": True, "tokens": [], "editable": True, "reason": ""})
    monkeypatch.setattr(vllm, "_svcconfig_write", lambda h, a, **k: wrote.append((h, a)) or {"ok": False, "error": f"no {KEY}"})
    r = tools._VllmBackend("org/m", "run1", "my-vllm.service", head, args, URL, 60).load({"max_num_seqs": 4}, None)
    assert r["ok"] is False
    assert KEY not in repr(events) + repr(r) + repr(res) and K2 not in repr(events) + repr(r) + repr(res)
    assert any("--max-num-seqs 4 --api-key *** *** --port 8001" in e.get("text", "") for e in events)
    assert {"flag": "--api-key", "value": KEY, "bool": False} in wrote[0][1]


def test_run_record_hides_every_key(vllm, host, tools, keyed, monkeypatch):
    toks = ["/opt/v/bin/vllm", "serve", "org/m", "--api_key", KEY, K2, "--port", "8001"]
    monkeypatch.setattr(vllm, "read_exec", lambda u: {"ok": True, "tokens": toks, "editable": True, "reason": ""})
    rec = tools.run_conditions.start(tools.conditions_facts("org/m"), None, None)
    cmd = rec["backend"]["server_cmd"]
    assert KEY not in repr(rec) and K2 not in repr(rec) and "--port 8001" in cmd
    toks[:] = ["/bin/sh", "-c", f"exec env VLLM_API_KEY={KEY} vllm serve org/m"]
    assert KEY not in repr(tools.run_conditions.start(tools.conditions_facts("org/m"), None, None))


# ── where the key must not be ──

def test_key_absent_from_logs_and_settings(vllm, host, tools, keyed, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    host.cfg.VLLM_LORA_ENABLED = True
    vllm.vllm_startup_detect()
    outs = [vllm.collect_vllm_for_metrics(), vllm.vllm_settings_block(), vllm.vllm_models_endpoint(),
            tools._bench_server(), tools._served_ids()]

    def boom(url, **kw):
        raise OSError(f"broken request {kw}")
    monkeypatch.setattr(vllm, "_get_session", lambda: SimpleNamespace(get=boom, post=boom))
    outs += [vllm.collect_vllm_for_metrics(), vllm.vllm_models_endpoint(), tools._served_ids(),
             vllm.vllm_lora_load({"lora_name": "a", "lora_path": "b"}), vllm.vllm_lora_unload({"lora_name": "a"})]
    keyed.key = "other"
    monkeypatch.setattr(vllm, "_get_session", keyed.session)
    outs += [vllm.collect_vllm_for_metrics()]
    vllm.vllm_startup_detect()
    assert KEY not in caplog.text and KEY not in repr(outs)
    assert outs[1]["key_set"] is True


def test_save_never_writes_detected_key(vllm, host, keyed):
    r = vllm.vllm_settings_save({})
    assert r["ok"] and "VLLM_API_KEY" not in r["saved"] and KEY not in repr(r)
    text = host.file.read_text()
    assert KEY not in text and "\nVLLM_API_KEY" not in text


def test_save_after_auto_enable_writes_no_key(vllm, host, api):
    host.key, host.cfg.VLLM_ENABLED, host.cfg._auto_role = KEY, False, True
    assert vllm.vllm_auto_enable_tick() is True and vllm.auth_headers() == BEARER
    assert KEY not in repr(vllm.vllm_settings_save({})) and KEY not in host.file.read_text()


def test_config_endpoint_redacts():
    """to_redacted_dict from the agent's own source, on a small config class."""
    tree = ast.parse((ROOT / "llm-systems-agent.py").read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "AgentConfig")
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "to_redacted_dict")
    fn.returns = None
    default = next(n for n in cls.body if isinstance(n, ast.AnnAssign) and n.target.id == "VLLM_API_KEY")
    assert default.value.value == ""
    ns: dict = {}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "agent", "exec"), ns)
    cfg = type("C", (), {"VLLM_API_KEY": "", "PORT": 1, "to_redacted_dict": ns["to_redacted_dict"]})()
    assert cfg.to_redacted_dict() == {"VLLM_API_KEY": "", "PORT": 1, "_loaded_from": None}
    cfg.VLLM_API_KEY = OWN
    assert cfg.to_redacted_dict() == {"VLLM_API_KEY": "<redacted>", "PORT": 1, "_loaded_from": None}


# ── the start-command editor ──

HEAD = ["/opt/v/bin/vllm", "serve", "org/m"]


@pytest.fixture
def unit(vllm, host, monkeypatch):
    """The effective start command, and the tokens handed to the root helper."""
    u = SimpleNamespace(tokens=HEAD + ["--api-key", KEY, K2, "--port", "8001"], written=[], editable=True)
    monkeypatch.setattr(vllm, "read_exec", lambda name: {"ok": True, "tokens": list(u.tokens), "path": "/x",
                                                         "editable": u.editable, "reason": "" if u.editable else "no"})
    monkeypatch.setattr(vllm, "edit_refusal", lambda cur: "" if cur["editable"] else "no")

    def apply(_w, _p, tokens, **_k):
        u.written.append(list(tokens))
        return {"ok": True}
    monkeypatch.setattr(vllm._shared, "svcconfig_apply", apply)
    return u


def _post(vllm, got, args=None):
    return vllm.vllm_svcconfig_post({"binary": got["binary"], "args": got["args"] if args is None else args})


@pytest.mark.parametrize("tokens", [
    ["--api-key", KEY, "--port", "1"], ["--api-key=" + KEY, "--port", "1"], ["--api_key", KEY, K2, "K3", "--port", "1"],
    ["--api-k", KEY], ["--api_ke=" + KEY], ["--api-key", KEY, "--x", "--api-key", K2, "K3"],
    ["--hf-token", "hf-fake", "--api-key", KEY], ["--hf_token=hf-fake"], ["--api-key", "a b\"c", "-x"]])
def test_svcconfig_masks_and_restores_key(vllm, host, unit, tokens):
    unit.tokens = HEAD + tokens
    got = vllm.vllm_svcconfig_get()
    shown = json.dumps(got)
    for secret in (KEY, K2, "K3", "hf-fake", "a b"):
        assert secret not in shown
    assert MASK in shown and got["binary"] == shlex.join(HEAD)
    assert _post(vllm, got) == {"ok": True} and unit.written == [unit.tokens]


def test_a_key_inside_json_is_hidden_and_kept(vllm, host, unit):
    a, b = f'{{"api_key":"{KEY}","n":1}}', f'{{"api_key":"{K2}","n":1}}'
    unit.tokens = HEAD + ["--x-config", a, "--port", "1"]
    got = vllm.vllm_svcconfig_get()
    assert KEY not in json.dumps(got) and _post(vllm, got) == {"ok": True} and unit.written == [unit.tokens]
    unit.tokens = HEAD + ["--x-config", a, "--y-config", b]
    assert _post(vllm, vllm.vllm_svcconfig_get())["ok"] is False and len(unit.written) == 1


def test_svcconfig_get_shape(vllm, host, unit):
    assert vllm.vllm_svcconfig_get()["args"] == [
        {"flag": "--api-key", "value": MASK, "bool": False},
        {"flag": MASK, "value": None, "bool": True, "positional": True},
        {"flag": "--port", "value": "8001", "bool": False}]


def test_svcconfig_hides_keys_of_a_command_it_cannot_edit(vllm, host, unit):
    unit.editable = False
    for tokens in (["/usr/bin/env", f"VLLM_API_KEY={KEY}", "/opt/v/bin/vllm", "serve", "org/m", "--port", "1"],
                   ["/bin/sh", "-c", f"VLLM_API_KEY={K2} exec vllm serve org/m --api-key {KEY}"]):
        unit.tokens = tokens
        got = vllm.vllm_svcconfig_get()
        assert got["ok"] and KEY not in json.dumps(got) and K2 not in json.dumps(got)


def _args(*rows):
    return [{"flag": f, "value": v, "bool": v is None} for f, v in rows]


@pytest.mark.parametrize("stored,rows,want", [
    # a new key in one place, the other kept
    ([KEY, K2], [("--api-key", "new"), (MASK, None)], ["--api-key", "new", K2]),
    ([KEY, K2], [("--api-key", MASK), ("new", None)], ["--api-key", KEY, "new"]),
    ([KEY, K2], [("--api-key", MASK), (MASK, None), ("new", None)], ["--api-key", KEY, K2, "new"]),
    ([KEY], [("--port", "1"), ("--api_key=" + MASK, None)], ["--port", "1", "--api_key=" + KEY]),
    ([KEY], [("--port", "1")], ["--port", "1"]),
    ([KEY, K2], [("--api-key", "new")], ["--api-key", "new"]),
    ([KEY, K2], [("--port", "1")], ["--port", "1"]),
    # fewer keys than stored, with a mask left
    ([KEY, K2], [("--api-key", MASK)], None),
    ([KEY, "--api-key", K2, "K3"], [("--api-key", MASK), ("--api-key", "new")], None),
    # no stored value, or it can't be told which one
    ([KEY], [("--api-key", MASK), (MASK, None)], None),
    ([KEY], [("--api-key", "new"), (MASK, None)], None),
    ([], [("--api-key", MASK)], None),
    ([KEY], [("--hf-token", MASK)], None),
    ([KEY], [("--port", MASK)], None),
    ([KEY], [("--api-key", "x" + MASK)], None),
    ([KEY], [("--api-key", KEY), ("--api-key", MASK)], None),
    ([KEY, K2, "K3"], [("--api-key", MASK), (MASK, None)], None),
    ([KEY, K2], [(MASK, None)], None)])
def test_masks_in_a_changed_command(vllm, host, unit, stored, rows, want):
    unit.tokens = HEAD + (["--api-key", *stored] if stored else [])
    r = _post(vllm, {"binary": shlex.join(HEAD), "args": _args(*rows)})
    if want is None:
        assert r["ok"] is False and "hidden" in r["error"] and KEY not in r["error"] and unit.written == []
    else:
        assert r == {"ok": True} and unit.written == [HEAD + want]


def test_another_secret_flag_can_be_removed(vllm, host, unit):
    unit.tokens = HEAD + ["--hf-token", "hf-fake", "--api-key", KEY]
    assert _post(vllm, {"binary": shlex.join(HEAD), "args": _args(("--api-key", MASK))}) == {"ok": True}
    assert unit.written == [HEAD + ["--api-key", KEY]]


def test_a_mask_in_the_model_is_refused(vllm, host, unit):
    assert _post(vllm, {"binary": f"/opt/v/bin/vllm serve {MASK}", "args": []})["ok"] is False and unit.written == []


def test_a_mask_never_reaches_the_root_helper(vllm, host, unit):
    r = vllm._svcconfig_write(HEAD, _args(("--api-key", MASK)))
    assert r["ok"] is False and "hidden" in r["error"] and unit.written == []


def _autopilot():
    src = ROOT.parent / "llm-systems-manager" / "backend" / "autopilot.py"
    fns = [n for n in ast.parse(src.read_text()).body
           if isinstance(n, ast.FunctionDef) and n.name in ("_vllm_rewrite_model", "_prod_vllm_svc")]
    for f in fns:
        f.returns = None
    ns = {"shlex": shlex, "log": logging.getLogger("t"), "_agent_ok": lambda r, b: bool(b.get("ok")),
          "VLLM_CONTROL_TIMEOUT_S": 200}
    exec(compile(ast.Module(body=fns, type_ignores=[]), "autopilot", "exec"), ns)
    return ns


@pytest.mark.parametrize("head,tail,want", [
    (HEAD, ["--api-key", KEY, K2, "--port", "1"], ["/opt/v/bin/vllm", "serve", "org/new", "--api-key", KEY, K2, "--port", "1"]),
    (HEAD[:2], ["--api-key=" + KEY, "--model", "org/m"], [*HEAD[:2], "--api-key=" + KEY, "--model", "org/new"]),
    (["/opt/v/bin/python", "-m", "vllm", "serve", "org/m"], ["--hf-token", "hf-fake", "--api_key", KEY],
     ["/opt/v/bin/python", "-m", "vllm", "serve", "org/new", "--hf-token", "hf-fake", "--api_key", KEY])])
def test_autopilot_model_swap_keeps_the_keys(vllm, host, unit, head, tail, want):
    ns, seen = _autopilot(), []
    unit.tokens = head + tail

    def call(_agent, method, _path, body=None, timeout=None):
        out = vllm.vllm_svcconfig_get() if method == "GET" else vllm.vllm_svcconfig_post(json.loads(json.dumps(body)))
        seen.append(json.dumps([body, out]))
        return SimpleNamespace(ok=True), json.loads(json.dumps(out))
    ns["_prod_agent_call"] = call
    assert ns["_prod_vllm_svc"]("agent-1", "org/new") is True
    assert unit.written == [want] and KEY not in "".join(seen)


def test_autotune_reads_and_writes_the_real_key(vllm, host, tools, unit, keyed, monkeypatch):
    started = []
    monkeypatch.setattr(tools.threading, "Thread", lambda target, args, daemon: started.append(args) or SimpleNamespace(
        start=lambda: None, is_alive=lambda: False))
    monkeypatch.setattr(tools._ll, "_autotune_active", False)
    monkeypatch.setattr(tools._ll, "_bench_active", False)
    r = tools.vllm_autotune_run({"model_ids": ["org/m"]})
    monkeypatch.setattr(tools._ll, "_autotune_active", False)
    assert r["ok"] is True and KEY not in repr(r)
    _req, head, args = started[0]
    assert vllm._svcconfig_write(head, tools._vat.args_with_config(args, {"max_num_seqs": 4})) == {"ok": True}
    assert unit.written == [HEAD + ["--max-num-seqs", "4", "--api-key", KEY, K2, "--port", "8001"]]


def test_the_detector_reads_the_key_of_a_real_unit(tmp_path):
    """read_key's contract as the provider uses it: a unit's own --api-key."""
    import sys
    sys.path.insert(0, str(ROOT / "install"))
    spec = importlib.util.spec_from_file_location("detect_vllm_t4", ROOT / "install" / "detect_vllm.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["detect_vllm_t4"] = mod
    try:
        spec.loader.exec_module(mod)
        show = f"LoadState=loaded\nExecStart={{ path=/v/vllm ; argv[]=/v/vllm serve org/m --api-key {KEY} ; ignore_errors=no }}\n"
        d = mod.Detection(found=True, running=True, unit="v.service", api_url=URL)
        assert mod.read_key(d, proc_root=str(tmp_path), run=lambda *a, **k: SimpleNamespace(stdout=show, returncode=0)) == KEY
    finally:
        sys.modules.pop("detect_vllm_t4", None)
        sys.path.remove(str(ROOT / "install"))
