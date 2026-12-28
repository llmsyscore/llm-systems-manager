"""#1421: start, stop and restart of the detected vLLM service, refusals with a reason, and the service log."""
from __future__ import annotations

import os
import pwd
from types import SimpleNamespace

import pytest

from tests._vllm_host import CONTAINER, DIRECT, NOTHING, det, host, mods, vllm

# The fixtures that this file's tests take by name.
__all__ = ["host", "mods", "vllm"]

SCRIPT = "/srv/run-vllm.sh"
ACTIONS = ("start", "stop", "restart")


def _act(vllm, action):
    return getattr(vllm, f"vllm_server_{action}_endpoint")()


def _save(vllm):
    return vllm.vllm_svcconfig_post({"binary": "/opt/v/bin/vllm serve org/m", "args": [{"flag": "--port", "value": "8011"}]})


def _sudo(host):
    return [r for r in host.runs if r[0] == "sudo"]


@pytest.mark.parametrize("action", ACTIONS)
def test_start_uses_v3_helper_with_detected_unit(vllm, host, action):
    vllm.vllm_startup_detect()
    assert _act(vllm, action)["ok"] is True
    assert host.ops == [(vllm._SVCCONFIG_WRAPPER, action, "my-vllm.service")] and _sudo(host) == []


@pytest.mark.parametrize("baked", ["vllm.service", "vllm"])
def test_v2_helper_falls_back_to_sudo_rule(vllm, host, baked):
    host.helper, host.baked, host.cfg.VLLM_SYSTEMD_UNIT = 2, baked, baked
    host.units = {"vllm.service": ("inactive", DIRECT)}
    assert _act(vllm, "start") == {"ok": True, "error": None}
    assert host.ops == [] and _sudo(host) == [["sudo", "-n", "/usr/bin/systemctl", "start", baked]]


def test_v3_refusal_is_shown_when_the_sudo_rule_is_missing(vllm, host):
    vllm.vllm_startup_detect()
    host.op_result = {"ok": False, "error": "helper says no"}
    host.sudo = SimpleNamespace(returncode=1, stdout="", stderr="sudo: a password is required")
    assert _act(vllm, "start") == {"ok": False, "error": "helper says no"}


@pytest.mark.parametrize("helper", [2, 3])
def test_container_refuses_start_stop(vllm, host, helper):
    host.helper, host.det = helper, det(**CONTAINER)
    vllm.vllm_startup_detect()
    for action in ACTIONS:
        r = _act(vllm, action)
        assert r["ok"] is False and "container" in r["error"]
    assert host.ops == [] and _sudo(host) == []


def test_container_started_by_a_service_is_refused(vllm, host):
    host.det = det(container=True, launch="direct")
    vllm.vllm_startup_detect()
    assert vllm.control_state()["controllable"] is False and "container" in vllm.control_state()["reason"]


@pytest.mark.parametrize("unit", ["", "vllm.service"])
def test_granted_service_that_starts_a_container_stays_controllable(vllm, host, unit):
    host.baked, host.units = "vllm.service", {"vllm.service": ("active", SCRIPT)}
    host.det = det(**{**CONTAINER, "unit": unit})
    vllm.vllm_startup_detect()
    host.op_result = {"ok": False, "error": "not a vllm unit"}
    assert vllm.control_state() == {"controllable": True, "reason": ""}
    assert _act(vllm, "stop")["ok"] is True and _sudo(host)[0][-2:] == ["stop", "vllm.service"]
    assert vllm.vllm_log_tail() == {"ok": True, "lines": ["l1"]}
    assert host.runs[-1][:3] == ["journalctl", "-u", "vllm.service"]


@pytest.mark.parametrize("state,refused", [("inactive", True), ("failed", True), ("activating", False), ("active", False)])
def test_granted_service_beside_a_container(vllm, host, state, refused):
    host.baked, host.units, host.det = "vllm.service", {"vllm.service": (state, SCRIPT)}, det(**CONTAINER)
    vllm.vllm_startup_detect()
    assert vllm.control_state() == {"controllable": not refused, "reason": vllm._IN_CONTAINER if refused else ""}


def test_granted_service_can_start_again_once_its_container_is_gone(vllm, host):
    host.baked, host.units, host.det = "vllm.service", {"vllm.service": ("active", SCRIPT)}, det(**CONTAINER)
    vllm.vllm_startup_detect()
    assert _act(vllm, "stop")["ok"] is True
    host.units, host.det = {"vllm.service": ("inactive", SCRIPT)}, det(**NOTHING)
    host.clock[0] += 5
    vllm.vllm_redetect_tick()
    assert _act(vllm, "start")["ok"] is True


@pytest.mark.parametrize("helper", [0, 2, 3])
def test_wrapped_unit_with_old_grant_stays_controllable(vllm, host, helper):
    host.helper, host.baked = helper, "vllm.service"
    host.units = {"vllm.service": ("active", SCRIPT)}
    host.det = det(unit="vllm.service", launch="wrapped")
    vllm.vllm_startup_detect()
    host.op_result = {"ok": False, "error": "not a vllm unit"}
    assert vllm.control_state() == {"controllable": True, "reason": ""}
    assert _act(vllm, "stop")["ok"] is True
    assert _sudo(host) == [["sudo", "-n", "/usr/bin/systemctl", "stop", "vllm.service"]]


def test_wrapped_unit_without_grant_refused_with_reason(vllm, host):
    host.units = {"my-vllm.service": ("active", SCRIPT)}
    vllm.vllm_startup_detect()
    r = _act(vllm, "start")
    assert r["ok"] is False and "my-vllm.service" in r["error"] and "directly" in r["error"]
    assert "root update" not in r["error"] and vllm.vllm_settings_block()["helper_update"] is False
    assert host.ops == [] and _sudo(host) == []


@pytest.mark.parametrize("command", [DIRECT, SCRIPT])
@pytest.mark.parametrize("baked", ["", "other.service"])
def test_old_helper_without_grant_names_the_root_update(vllm, host, mods, command, baked):
    host.helper, host.baked = 2, baked
    host.units = {"my-vllm.service": ("active", command)}
    vllm.vllm_startup_detect()
    r = _act(vllm, "start")
    assert r["ok"] is False and mods[0]._root_update_cmd() in r["error"] and "install script" in r["error"]
    block = vllm.vllm_settings_block()
    assert (block["controllable"], block["helper_update"], block["control_reason"]) == (False, True, r["error"])
    assert _sudo(host) == []


@pytest.mark.parametrize("name", ["", "vllm.service"])
def test_no_unit_never_calls_systemctl(vllm, host, name):
    host.cfg.VLLM_SYSTEMD_UNIT, host.units, host.baked = name, {}, "vllm.service"
    for action in ACTIONS:
        r = _act(vllm, action)
        assert r["ok"] is False and "No vLLM service" in r["error"]
    assert host.ops == [] and host.runs == []
    assert vllm._vllm_systemctl("start")["ok"] is False or name
    if not name:
        assert vllm.vllm_server_status_endpoint()["ok"] is True and host.runs == []


@pytest.mark.parametrize("can_edit", [True, False])
def test_svcconfig_and_autotune_refuse_with_the_reason(vllm, host, mods, monkeypatch, can_edit):
    host.det, tools = det(**CONTAINER), mods[2]
    host.units = {"vllm.service": ("active", DIRECT)}
    vllm.vllm_startup_detect()
    want = {"ok": False, "error": vllm.control_state()["reason"]}
    editable = {"ok": True, "tokens": DIRECT.split(), "path": "x", "editable": can_edit, "reason": "" if can_edit else "x"}
    monkeypatch.setattr(vllm, "read_exec", lambda unit: editable)
    monkeypatch.setattr(tools, "_served_ids", lambda: ["org/m"])
    assert "container" in want["error"]
    assert vllm.vllm_svcconfig_post({"binary": "/opt/v/bin/vllm serve m", "args": []}) == want
    assert tools.vllm_autotune_run({"model_ids": ["org/m"]}) == want


# ── service log ──

GRANT = f"sudo usermod -aG systemd-journal {pwd.getpwuid(os.geteuid()).pw_name}"


@pytest.mark.parametrize("answer", [
    dict(returncode=1, stdout="", stderr="No journal files were opened due to insufficient permissions."),
    dict(returncode=0, stdout="-- No entries --\n",
         stderr="Hint: You are currently not seeing messages from other users and the system.")])
def test_unreadable_journal_message(vllm, host, monkeypatch, answer):
    vllm.vllm_startup_detect()
    host.journal = SimpleNamespace(**answer)
    r = vllm.vllm_log_tail()
    assert r["ok"] is False and GRANT in r["error"] and "then restart the agent" in r["error"]
    lines = []
    monkeypatch.setattr(vllm._log_state, "publish", lines.append)
    monkeypatch.setattr(vllm._log_state, "pump", lambda argv, **k: lines.append(argv))
    vllm._vllm_log_streamer()
    assert lines[0] == r["error"] and lines[1][:3] == ["journalctl", "-u", "my-vllm.service"]


def test_readable_journal_follows_the_detected_unit(vllm, host):
    vllm.vllm_startup_detect()
    assert vllm.vllm_log_tail() == {"ok": True, "lines": ["l1"]}
    assert host.runs[-1][:3] == ["journalctl", "-u", "my-vllm.service"]


def test_no_service_has_no_log(vllm, host, monkeypatch):
    host.cfg.VLLM_SYSTEMD_UNIT, lines = "", []
    assert vllm.vllm_log_tail() == {"ok": False, "error": vllm._NO_UNIT}
    monkeypatch.setattr(vllm._log_state, "publish", lines.append)
    monkeypatch.setattr(vllm._log_state, "pump", lambda *a, **k: pytest.fail("no service to follow"))
    vllm._log_state.streaming = True
    vllm._vllm_log_streamer()
    assert lines == [vllm._NO_UNIT] and vllm._log_state.streaming is False and host.runs == []


def test_container_has_no_log(vllm, host, monkeypatch):
    host.det = det(**CONTAINER)
    vllm.vllm_startup_detect()
    text, lines = "Container logs are not available here.", []
    assert vllm.vllm_log_tail() == {"ok": False, "error": text}
    monkeypatch.setattr(vllm._log_state, "publish", lines.append)
    monkeypatch.setattr(vllm._log_state, "pump", lambda *a, **k: pytest.fail("no journal for a container"))
    vllm._log_state.streaming = True
    vllm._vllm_log_streamer()
    assert lines == [text] and vllm._log_state.streaming is False and host.runs == []


@pytest.mark.parametrize("act", [*ACTIONS, "save"])
def test_the_next_tick_searches_again_after_an_action(vllm, host, monkeypatch, act):
    host.det, host.units = det(running=False, unit_state="inactive"), {"my-vllm.service": ("inactive", DIRECT)}
    monkeypatch.setattr(vllm._shared, "svcconfig_apply", lambda *_a, **_k: {"ok": True})
    monkeypatch.setattr(vllm, "edit_refusal", lambda cur: "")
    vllm.vllm_startup_detect()
    host.det = det(port=8011, api_url="http://127.0.0.1:8011")
    vllm.vllm_redetect_tick()
    assert len(host.detect_calls) == 1 and host.cfg.VLLM_API_URL == "http://127.0.0.1:8001"
    assert (_save(vllm) if act == "save" else _act(vllm, act))["ok"] is True
    vllm.vllm_redetect_tick()
    assert len(host.detect_calls) == 2 and host.cfg.VLLM_API_URL == "http://127.0.0.1:8011"


def test_a_failed_start_keeps_the_search_schedule(vllm, host):
    vllm.vllm_startup_detect()
    host.op_result, host.sudo = {"ok": False, "error": "no"}, SimpleNamespace(returncode=1, stdout="", stderr="no")
    assert _act(vllm, "start")["ok"] is False
    vllm.vllm_redetect_tick()
    assert len(host.detect_calls) == 1
