"""#1566: after a lost connection the server is checked again: what the page says until then, and how requests wait for it."""
from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from types import SimpleNamespace

import pytest

from tests._vllm_host import NOTHING, det, host, mods, vllm
from tests.test_vllm_api_key import (
    EVE, LOADING, MINE, OWN, OWN_BEARER, _down, _request, _session_with_hooks, _ticks, _wire_forward, api, own_key, tools)

# The fixtures that this file's tests take by name.
__all__ = ["host", "mods", "vllm", "api", "own_key", "tools", "_session_with_hooks"]

WAIT = 10
LOADS = {**MINE, **LOADING, "identified": False}
STOPPED = {**MINE, "running": False, "pid": None, "holds_port": False, "identified": False, "unit": "my-vllm.service", "unit_state": "inactive"}
KEYS = pytest.mark.parametrize("key", ["configured", "detected"])


@pytest.fixture
def known(vllm, host, own_key, request):
    """A server that a pass gave the key to, and that answered. The key is the configured one unless a test says so."""
    params = getattr(getattr(request.node, "callspec", None), "params", {})
    if params.get("key") == "detected":
        host.cfg.VLLM_API_KEY, host.key = "", OWN
    host.det = det(**MINE)
    vllm.vllm_startup_detect()
    _ticks(vllm, host, 2)
    assert vllm.auth_headers() == OWN_BEARER and vllm.key_note() == "" and not vllm.rechecking()
    return own_key


def _reset(vllm):
    vllm.note_error(ConnectionResetError())


@contextlib.contextmanager
def _hung_pass(vllm, host):
    """A pass that has been running for so long that no request waits for it."""
    assert vllm._take_pass()
    vllm._pass_since = host.clock[0] - 100
    try:
        yield
    finally:
        vllm._pass_lock.release()


def _texts(vllm, tools):
    """The texts of the page, the models endpoint and each refusal."""
    refused = [tools.vllm_bench_run({}), tools.vllm_autotune_run({"model_ids": ["org/m"]}), tools.vllm_autotune_run({"probe_len": 512}),
               tools.vllm_bench_live_run({"model_id": "org/m", "bench": "throughput_1k"})]
    assert not any(r["ok"] for r in refused)
    return {vllm.vllm_settings_block()["key_note"] or vllm.NEEDS_KEY, vllm.vllm_models_endpoint()["error"], *(r["error"] for r in refused)}


def _today(vllm, key):
    return "Press Save" in vllm.key_note() if key == "configured" else vllm.key_note() == ""


@KEYS
@pytest.mark.parametrize("loading", [0, 100], ids=["one reset", "a slow restart"])
def test_nothing_asks_for_save_or_a_key_before_the_check(vllm, host, tools, known, monkeypatch, key, loading):
    _reset(vllm)
    if loading:
        host.det = det(**LOADS)
        _down(vllm, host, monkeypatch, known)
        _ticks(vllm, host, loading)
        _down(vllm, host, monkeypatch, known, False)
    with _hung_pass(vllm, host):
        vllm.collect_vllm_for_metrics()
        assert vllm._needs_key is True and _texts(vllm, tools) == {vllm.RECHECKING}
        assert vllm.vllm_settings_block()["rechecking"] is True
    host.det = det(**MINE)
    vllm.vllm_redetect_tick()
    assert vllm.auth_headers() == OWN_BEARER and vllm.key_note() == ""
    assert vllm.collect_vllm_for_metrics()["models"] == ["org/m"] and "rechecking" not in vllm.vllm_settings_block()


@KEYS
@pytest.mark.parametrize("now", [EVE, {**EVE, "holds_port": False, "identified": False}, NOTHING], ids=["other owner", "not vLLM", "nothing"])
def test_the_usual_texts_return_when_the_check_does_not_confirm(vllm, host, tools, known, key, now):
    _reset(vllm)
    host.det, host.key = det(**now), ""
    vllm.collect_vllm_for_metrics()
    assert vllm.key_note() == vllm.RECHECKING
    vllm.vllm_redetect_tick()
    assert vllm.auth_headers() == {} and not vllm.rechecking() and _today(vllm, key)
    vllm.collect_vllm_for_metrics()
    assert vllm.RECHECKING not in _texts(vllm, tools) and known.keys()[-1] is None


def test_a_server_the_pass_reached_ends_the_check_at_once(vllm, host, known):
    _reset(vllm)
    host.det = det(**EVE)
    vllm.vllm_redetect_tick()
    assert not vllm.rechecking() and "Press Save" in vllm.key_note()


@KEYS
@pytest.mark.parametrize("how", ["fails", "hangs"])
def test_a_pass_without_a_result_does_not_wait_for_good(vllm, host, known, monkeypatch, key, how):
    def boom(**_kw):
        raise OSError("no systemd")
    monkeypatch.setattr(vllm, "_detect_module", lambda: SimpleNamespace(detect=boom, read_key=host.read_key))
    _reset(vllm)
    start = host.clock[0]
    with _hung_pass(vllm, host) if how == "hangs" else contextlib.nullcontext():
        vllm.vllm_redetect_tick()
        vllm.collect_vllm_for_metrics()
        for after, waiting in ((59, True), (61, False)):
            host.clock[0] = start + after
            assert vllm.rechecking() is waiting and _today(vllm, key) is not waiting


def test_a_server_that_never_had_the_key_is_not_checked_again(vllm, host, own_key):
    host.det = det(**EVE)
    vllm.vllm_startup_detect()
    vllm.collect_vllm_for_metrics()
    _reset(vllm)
    assert not vllm.rechecking() and "Press Save" in vllm.key_note()


# ── a server that stays away, over simulated time ──

def _away(vllm, host, seconds):
    """Polls every 5 s; returns after how many seconds the check was last under way, 0.0 for never."""
    began, last = host.clock[0], 0.0
    while host.clock[0] - began < seconds:
        _ticks(vllm, host, 1)
        last = host.clock[0] - began if vllm.rechecking() else last
    return last


def _back(vllm, host, tools, known, monkeypatch, key):
    """The server answers again: its first refusal turns the check on, and the next pass gives the key back."""
    host.det = det(**{**MINE, "pid": 7001})
    _down(vllm, host, monkeypatch, known, False)
    vllm.collect_vllm_for_metrics()
    assert vllm._needs_key is True and vllm.key_note() == vllm.RECHECKING
    assert vllm.vllm_settings_block()["rechecking"] is True
    vllm.vllm_redetect_tick()
    assert vllm.auth_headers() == OWN_BEARER and vllm.key_note() == "" and vllm._permission_lost is False


@KEYS
@pytest.mark.parametrize("seen", [STOPPED, {**STOPPED, "unit_state": "failed"}, NOTHING], ids=["stopped", "failed", "nothing"])
def test_a_stopped_server_is_not_being_checked(vllm, host, tools, known, monkeypatch, key, seen):
    _reset(vllm)
    host.det = det(**seen)
    _down(vllm, host, monkeypatch, known)
    assert _away(vllm, host, 1800) == 0.0
    passes = len(host.detect_calls)
    assert vllm.request_headers(host.cfg.VLLM_API_URL) == {} and len(host.detect_calls) == passes
    assert "rechecking" not in vllm.vllm_settings_block() and vllm.key_note() != vllm.RECHECKING
    host.det = det(**LOADS)
    assert _away(vllm, host, 300) == 0.0
    _back(vllm, host, tools, known, monkeypatch, key)


@KEYS
def test_a_slow_restart_is_being_checked_until_it_is_up(vllm, host, tools, known, monkeypatch, key):
    _reset(vllm)
    host.det = det(**LOADS)
    _down(vllm, host, monkeypatch, known)
    assert _away(vllm, host, 300) == 300.0
    _back(vllm, host, tools, known, monkeypatch, key)


@KEYS
@pytest.mark.parametrize("seen", [LOADS, {**STOPPED, "unit_state": "activating"}], ids=["loads", "waits for its restart"])
def test_a_crash_loop_is_being_checked_for_15_minutes_at_most(vllm, host, tools, known, monkeypatch, key, seen):
    _reset(vllm)
    host.det = det(**seen)
    _down(vllm, host, monkeypatch, known)
    assert 890 <= _away(vllm, host, 3600) <= vllm._RECHECK_MOST_S + 5
    _back(vllm, host, tools, known, monkeypatch, key)


def test_another_server_that_comes_up_instead_gets_the_usual_text(vllm, host, tools, known, monkeypatch):
    _reset(vllm)
    host.det = det(**STOPPED)
    _down(vllm, host, monkeypatch, known)
    _ticks(vllm, host, 100)
    host.det = det(**EVE)
    _down(vllm, host, monkeypatch, known, False)
    _ticks(vllm, host, 1)
    assert vllm.auth_headers() == {} and not vllm.rechecking() and "Press Save" in vllm.key_note()
    _ticks(vllm, host, 20)
    assert not vllm.rechecking()


def test_a_hung_pass_after_the_return_does_not_wait_for_good(vllm, host, tools, known, monkeypatch):
    _reset(vllm)
    host.det = det(**STOPPED)
    _down(vllm, host, monkeypatch, known)
    _ticks(vllm, host, 100)
    _down(vllm, host, monkeypatch, known, False)
    with _hung_pass(vllm, host):
        assert _away(vllm, host, 300) == 55.0


# ── requests ──

@KEYS
def test_a_benchmark_goes_on_with_the_key_after_one_reset(vllm, host, tools, known, monkeypatch, key):
    monkeypatch.setattr(tools._shim.requests, "RequestException", OSError, raising=False)
    sh, sent, got, passes = tools._open_shim(host.cfg.VLLM_API_URL), [], [], len(host.detect_calls)
    sh.allows = lambda *_a: True

    def post(_url, headers=None, **_kw):
        sent.append((headers or {}).get("Authorization"))
        if len(sent) in (2, 4):
            raise ConnectionResetError("reset")
        r = SimpleNamespace(status_code=200, request=SimpleNamespace(headers=headers or {}), iter_lines=lambda: iter(()), close=lambda: None)
        for hook in sh.session.hooks["response"]:
            hook(r)
        return r
    sh.session.post = post
    for _ in range(6):
        tools._shim._Handler.do_POST(SimpleNamespace(
            client_address=("127.0.0.1", 1), connection=None, path="/v1/chat/completions", headers={"Content-Length": "2"},
            rfile=SimpleNamespace(read=lambda n: b"{}"), server=SimpleNamespace(shim=sh), _send=lambda status, _body: got.append(status)))
    assert got == [200, 502, 200, 502, 200, 200] and set(sent) == {OWN_BEARER["Authorization"]}
    assert len(host.detect_calls) - passes == 2


def test_a_benchmark_that_starts_after_a_reset_has_the_key(vllm, host, tools, known):
    _reset(vllm)
    assert tools._open_shim(host.cfg.VLLM_API_URL).auth()["headers"] == OWN_BEARER
    _ticks(vllm, host, 1)
    _reset(vllm)
    assert tools._bench_env(["x", "--result-filename", "r"], host.cfg.VLLM_API_URL)["env"]["OPENAI_API_KEY"] == OWN


def test_chat_after_a_reset_has_the_key(vllm, host, known, monkeypatch):
    _wire_forward(vllm, monkeypatch, lambda url, **kw: known.reply("POST", url, **kw))
    _reset(vllm)
    assert asyncio.run(vllm.vllm_openai_chat(_request())).status_code == 200
    assert known.keys()[-1] == OWN_BEARER["Authorization"]


@KEYS
def test_an_unconfirmed_check_is_not_repeated_by_requests(vllm, host, known, key):
    _reset(vllm)
    host.det, passes = det(**LOADS), len(host.detect_calls)
    for _ in range(10):
        vllm.api_request("get", "/version", 3)
    assert len(host.detect_calls) == passes + 1 and set(known.keys()[-10:]) == {None}


def test_the_collector_and_the_page_never_wait(vllm, host, known, monkeypatch):
    _reset(vllm)
    monkeypatch.setattr(vllm, "_await_recheck", lambda: pytest.fail("the collector waited"))
    assert vllm.collect_vllm_for_metrics()["state"] == "running" and vllm.vllm_settings_block()["rechecking"] is True


class Thread:
    """The real pass thread, with a detector that waits until go is set or a short time has passed."""

    def __init__(self, vllm, host, monkeypatch):
        self.host, self.hold, self.entered, self.go, self.threads = host, WAIT, threading.Event(), threading.Event(), []
        monkeypatch.setattr(vllm, "_in_background", host.in_background)
        monkeypatch.setattr(vllm, "_detect_module", lambda: SimpleNamespace(detect=self.detect, read_key=host.read_key))

    def finish(self):
        self.go.set()
        for t in self.threads:
            t.join(WAIT)
            assert not t.is_alive()

    def detect(self, **kw):
        self.threads.append(threading.current_thread())
        found = self.host.detect(**kw)
        self.entered.set()
        self.go.wait(self.hold)
        return found


@pytest.fixture
def slow(vllm, host, known, monkeypatch):
    s = Thread(vllm, host, monkeypatch)
    yield s
    s.finish()


@KEYS
def test_ten_requests_at_once_share_one_pass(vllm, host, known, slow, key):
    slow.hold = 0.3
    _reset(vllm)
    passes, gate, seen = len(host.detect_calls), threading.Barrier(10), []

    def ask():
        gate.wait(WAIT)
        seen.append(vllm.request_headers(host.cfg.VLLM_API_URL))
    threads = [threading.Thread(target=ask, daemon=True) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(WAIT)
    assert seen == [OWN_BEARER] * 10 and len(host.detect_calls) == passes + 1


def test_a_pass_from_before_the_loss_is_followed_by_a_new_one(vllm, host, known, slow):
    slow.hold = 0.3
    passes = len(host.detect_calls)
    assert vllm._start_pass(vllm._detect_pass) is False and slow.entered.wait(WAIT)
    _reset(vllm)
    assert vllm.request_headers(host.cfg.VLLM_API_URL) == OWN_BEARER and len(host.detect_calls) == passes + 2


def test_requests_go_on_without_the_key_when_a_pass_hangs(vllm, host, known, slow, monkeypatch):
    slow.hold = 6 * WAIT
    monkeypatch.setattr(vllm, "_RECHECK_WAIT_S", 0.2)
    _reset(vllm)
    passes, began = len(host.detect_calls), time.perf_counter()
    for _ in range(3):
        assert vllm.request_headers(host.cfg.VLLM_API_URL) == {}
    host.clock[0] += 5
    for _ in range(300):
        assert vllm.request_headers(host.cfg.VLLM_API_URL) == {}
    assert time.perf_counter() - began < 3 * WAIT and len(host.detect_calls) == passes + 1


def test_the_event_loop_stays_free_while_chat_waits(vllm, host, known, slow, monkeypatch):
    _wire_forward(vllm, monkeypatch, lambda url, **kw: known.reply("POST", url, **kw))
    _reset(vllm)

    async def run():
        chat, turns = asyncio.ensure_future(vllm.vllm_openai_chat(_request())), 0
        while not slow.entered.is_set() or turns < 1000:
            assert not chat.done()
            turns += 1
            await asyncio.sleep(0)
        slow.go.set()
        return await chat
    assert asyncio.run(run()).status_code == 200 and known.keys()[-1] == OWN_BEARER["Authorization"]
