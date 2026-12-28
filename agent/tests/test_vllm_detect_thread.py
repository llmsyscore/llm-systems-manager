"""#1566: the vLLM search runs in its own thread, one pass at a time, beside the metrics loop."""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from tests._vllm_host import host, mods, vllm

# The fixtures that this file's tests take by name.
__all__ = ["host", "mods", "vllm"]

KEY = "test-key-1"
MODELS = "/v1/models"
WAIT = 10


class Slow:
    """The real thread, with a detector that waits inside the pass until go is set."""

    def __init__(self, vllm, host, monkeypatch):  # noqa: F811
        self.entered, self.go, self.threads, self.host = threading.Event(), threading.Event(), [], host
        monkeypatch.setattr(vllm, "_in_background", host.in_background)
        monkeypatch.setattr(vllm, "_detect_module", lambda: SimpleNamespace(detect=self.detect, read_key=host.read_key))

    def detect(self, **kw):
        if threading.current_thread() is not threading.main_thread():
            self.threads.append(threading.current_thread())
        found = self.host.detect(**kw)
        self.entered.set()
        assert self.go.wait(WAIT)
        return found

    def finish(self):
        self.go.set()
        for t in self.threads:
            t.join(WAIT)
            assert not t.is_alive()


@pytest.fixture
def slow(vllm, host, monkeypatch):  # noqa: F811
    s = Slow(vllm, host, monkeypatch)
    yield s
    s.finish()


def _started(vllm, slow):  # noqa: F811
    vllm.vllm_redetect_tick()
    assert slow.entered.wait(WAIT)


def test_a_pass_does_not_block_the_tick_and_runs_alone(vllm, host, slow, monkeypatch):  # noqa: F811
    _started(vllm, slow)
    host.clock[0] += 1000
    more = []
    monkeypatch.setattr(vllm, "_in_background", more.append)
    for _ in range(5):
        vllm.vllm_redetect_tick()
    assert more == []
    vllm.vllm_startup_detect()
    assert len(host.detect_calls) == 1 and vllm._redetect_last == 1000.0
    assert host.cfg.VLLM_API_URL == "http://localhost:8000"
    slow.finish()
    assert [(t.name, t.daemon) for t in slow.threads] == [("vllm-detect", True)]
    assert host.cfg.VLLM_API_URL == "http://127.0.0.1:8001" and not vllm._pass_lock.locked()


def test_auto_enable_turns_vllm_on_from_the_thread(vllm, host, slow):  # noqa: F811
    host.cfg.VLLM_ENABLED, host.cfg._auto_role, host.cfg.AGENT_ROLE = False, True, "system_only"
    assert vllm.vllm_auto_enable_tick() is False and slow.entered.wait(WAIT)
    assert vllm.vllm_auto_enable_tick() is False and host.cfg.VLLM_ENABLED is False
    slow.finish()
    assert (host.cfg.VLLM_ENABLED, host.cfg.AGENT_ROLE) == (True, "vllm_host") and len(host.detect_calls) == 1
    assert host.cfg.VLLM_API_URL == "http://127.0.0.1:8001"


@pytest.mark.parametrize("flag,role", [("LLAMA_ENABLED", "llama_host"), ("LMS_ENABLED", "lms_host")])
@pytest.mark.parametrize("last", ["vllm", "other"])
def test_two_providers_turned_on_at_once_are_mixed(vllm, host, flag, role, last):  # noqa: F811
    """llama.cpp or LM Studio read the old role, and either one writes its own role last."""
    host.cfg.VLLM_ENABLED, host.cfg._auto_role = True, True
    setattr(host.cfg, flag, True)
    host.cfg.AGENT_ROLE = "vllm_host" if last == "vllm" else role
    assert vllm.vllm_auto_enable_tick() is False and host.cfg.AGENT_ROLE == "mixed" and host.detect_calls == []


@pytest.mark.parametrize("auto,other", [(False, True), (True, False)])
def test_the_role_stays_when_it_was_set_or_vllm_is_alone(vllm, host, auto, other):  # noqa: F811
    host.cfg.VLLM_ENABLED, host.cfg._auto_role, host.cfg.LLAMA_ENABLED = True, auto, other
    host.cfg.AGENT_ROLE = "vllm_host"
    vllm.vllm_auto_enable_tick()
    assert host.cfg.AGENT_ROLE == "vllm_host"


@pytest.mark.parametrize("enabled", [True, False])
def test_a_config_replaced_during_a_pass_is_not_written(vllm, host, slow, enabled):  # noqa: F811
    host.cfg.VLLM_ENABLED, host.cfg._auto_role, host.key = enabled, True, KEY
    (vllm.vllm_redetect_tick if enabled else vllm.vllm_auto_enable_tick)()
    assert slow.entered.wait(WAIT)
    before = dict(vars(host.cfg))
    fresh = SimpleNamespace(**before)
    vllm.set_context(SimpleNamespace(config=fresh, check_bearer=lambda *_: None))
    slow.finish()
    assert vars(fresh) == before == vars(host.cfg)
    assert (vllm._last_det, vllm._found_key, vllm._redetect_last, vllm._auto_enabled) == ({}, None, None, False)


def test_a_key_refused_during_a_pass_does_not_come_back(vllm, host, slow, monkeypatch):  # noqa: F811
    host.key = KEY
    slow.go.set()
    vllm.vllm_startup_detect()
    assert vllm.auth_headers() == {"Authorization": f"Bearer {KEY}"}
    slow.entered.clear(), slow.go.clear()
    host.clock[0] += 300
    _started(vllm, slow)
    vllm.note_answer(401, vllm.auth_headers(), MODELS)
    slow.finish()
    assert vllm._found_key is None and vllm._early_due is True


def test_a_connection_lost_during_a_pass_keeps_no_key_and_no_trust(vllm, host, slow, monkeypatch):  # noqa: F811
    host.key, host.models = KEY, ["org/m"]
    slow.go.set()
    vllm.vllm_startup_detect()
    vllm.collect_vllm_for_metrics()
    slow.entered.clear(), slow.go.clear()
    vllm._redetect_last = None
    monkeypatch.setattr(vllm, "_key_to_detected", lambda: True)
    _started(vllm, slow)
    host.models = None
    vllm.collect_vllm_for_metrics()
    slow.finish()
    assert vllm._found_key is None and vllm._adopted.trusted is False and vllm._early_due is True


def test_the_lock_is_free_while_the_detector_runs(vllm, host, slow):  # noqa: F811
    _started(vllm, slow)
    assert vllm._settings_lock.acquire(timeout=WAIT)
    vllm._settings_lock.release()


def test_a_detector_error_ends_the_pass(vllm, host, monkeypatch):  # noqa: F811
    seen = []

    def boom():
        seen.append(threading.current_thread())
        raise ImportError("no detector")
    monkeypatch.setattr(vllm, "_in_background", host.in_background)
    monkeypatch.setattr(vllm, "_detect_module", boom)
    vllm.vllm_redetect_tick()
    assert vllm._pass_lock.acquire(timeout=WAIT)
    vllm._pass_lock.release()
    assert len(seen) == 1 and vllm._redetect_last == 1000.0
