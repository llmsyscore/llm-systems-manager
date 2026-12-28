"""#1421: vLLM run-time detection, auto-enable, server state, the settings block and the start-up probe."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import socket
import sys
import threading
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests._vllm_host import CONTAINER, DIRECT, NOTHING, det, host, mods, vllm

# The fixtures that this file's tests take by name.
__all__ = ["host", "mods", "vllm"]

_AGENT_PY = Path(__file__).resolve().parents[1] / "llm-systems-agent.py"
_SRC = _AGENT_PY.read_text()
BLOCK_KEYS = {"settings_source", "api_url", "unit", "unit_state", "model", "container", "controllable",
              "control_reason", "needs_key", "key_set", "key_note", "config_file", "unit_user", "agent_user", "helper_update",
              "root_update_cmd", "install_type", "start_failing"}


# ── settings taken from the detected server ──

def test_startup_detect_applies_port_and_unit_in_memory(vllm, host):
    before = host.file.read_text()
    vllm.vllm_startup_detect()
    assert host.detect_calls == [(8000, "vllm.service")]
    assert (host.cfg.VLLM_API_URL, host.cfg.VLLM_SYSTEMD_UNIT) == ("http://127.0.0.1:8001", "my-vllm.service")
    assert vllm.vllm_settings_block()["settings_source"] == "detected"
    assert host.file.read_text() == before


def test_detected_values_follow_the_server_until_saved(vllm, host):
    vllm.vllm_startup_detect()
    host.det = det(port=8002, api_url="http://127.0.0.1:8002")
    vllm.vllm_startup_detect()
    assert host.cfg.VLLM_API_URL == "http://127.0.0.1:8002"


def test_saved_values_kept(vllm, host):
    host.cfg.VLLM_API_URL, host.cfg.VLLM_SYSTEMD_UNIT = "http://127.0.0.1:9000", "own.service"
    host.units["own.service"] = ("inactive", "/srv/run.sh")
    vllm.vllm_startup_detect()
    assert (host.cfg.VLLM_API_URL, host.cfg.VLLM_SYSTEMD_UNIT) == ("http://127.0.0.1:9000", "own.service")
    assert vllm._detected == {} and vllm.vllm_settings_block()["settings_source"] == "saved"


def test_saved_unit_not_loaded_is_replaced(vllm, host):
    host.cfg.VLLM_API_URL, host.cfg.VLLM_SYSTEMD_UNIT = "http://127.0.0.1:9000", "gone.service"
    vllm.vllm_startup_detect()
    assert (host.cfg.VLLM_API_URL, host.cfg.VLLM_SYSTEMD_UNIT) == ("http://127.0.0.1:9000", "my-vllm.service")


def test_saved_unit_kept_when_systemd_does_not_answer(vllm, host, mods, monkeypatch):
    host.cfg.VLLM_SYSTEMD_UNIT = "own.service"
    monkeypatch.setattr(mods[0], "_unit_show", lambda unit, force=False: mods[0]._empty_unit_info())
    vllm.vllm_startup_detect()
    assert host.cfg.VLLM_SYSTEMD_UNIT == "own.service"


def test_loaded_default_unit_kept_beside_another_stopped_one(vllm, host):
    host.units["vllm.service"] = ("inactive", "/srv/run.sh")
    host.det = det(running=False, pid=None, unit_state="inactive")
    vllm.vllm_startup_detect()
    assert (host.cfg.VLLM_API_URL, host.cfg.VLLM_SYSTEMD_UNIT) == ("http://localhost:8000", "vllm.service")


def test_address_and_service_are_never_taken_from_two_servers(vllm, host):
    host.cfg.VLLM_SYSTEMD_UNIT = "a.service"
    host.units["a.service"] = ("inactive", DIRECT)
    vllm.vllm_startup_detect()
    assert (host.cfg.VLLM_SYSTEMD_UNIT, host.cfg.VLLM_API_URL) == ("a.service", "http://localhost:8000")
    assert vllm._detected == {} and vllm.vllm_settings_block()["model"] == ""


@pytest.mark.parametrize("active,taken", [("inactive", False), ("failed", False), ("active", True)])
def test_server_outside_any_service_beside_a_loaded_one(vllm, host, active, taken):
    host.cfg.VLLM_SYSTEMD_UNIT = "a.service"
    host.units["a.service"] = (active, "/srv/run.sh")
    host.det = det(**{**CONTAINER, "container": False})
    vllm.vllm_startup_detect()
    assert host.cfg.VLLM_API_URL == ("http://127.0.0.1:8001" if taken else "http://localhost:8000")


# What a pass takes (U the detected service, A its address, - nothing) for the detected server:
# the configured service, another service, a container, a process without a service.
_TAKEN = {
    ("default", "inactive"): ("A", "UA", "A", "A"),
    ("default", "active"): ("A", "UA", "A", "A"),
    ("default", "not loaded"): ("A", "UA", "A", "A"),
    ("saved", "inactive"): ("A", "-", "-", "-"),
    ("saved", "active"): ("A", "-", "A", "A"),
    ("saved", "not loaded"): ("A", "UA", "A", "A"),
}
_SERVERS = ("same unit", "other unit", "container", "no unit")


@pytest.mark.parametrize("url", ["http://localhost:8000", "http://127.0.0.1:9000", "http://192.0.2.7:8001"])
@pytest.mark.parametrize("unit,state,server,taken", [
    (*key, server, taken) for key, row in _TAKEN.items() for server, taken in zip(_SERVERS, row)])
def test_what_a_detection_takes(vllm, host, unit, state, server, taken, url):
    name = "vllm.service" if unit == "default" else "own.service"
    host.cfg.VLLM_API_URL, host.cfg.VLLM_SYSTEMD_UNIT = url, name
    if state != "not loaded":
        host.units[name] = (state, DIRECT)
    host.det = det(needs_key=True, **{
        "same unit": dict(unit=name, running=state == "active"), "other unit": {}, "container": CONTAINER,
        "no unit": {**CONTAINER, "container": False}}[server])
    vllm.vllm_startup_detect()
    url_open, remote = url.endswith(":8000"), "192.0.2.7" in url
    takes_unit, takes_url = "U" in taken and not remote, "A" in taken and url_open
    assert host.cfg.VLLM_SYSTEMD_UNIT == ("my-vllm.service" if takes_unit else name)
    assert host.cfg.VLLM_API_URL == ("http://127.0.0.1:8001" if takes_url else url)
    block = vllm.vllm_settings_block()
    assert (block["model"], block["needs_key"]) == (("org/m", True) if takes_url else ("", False))
    assert block["container"] is (takes_url and server == "container")


def test_container_beside_an_old_stopped_service(vllm, host):
    host.units = {"vllm.service": ("inactive", DIRECT)}
    host.det, host.models = det(**CONTAINER), ["org/live"]
    vllm.vllm_startup_detect()
    assert host.cfg.VLLM_API_URL == "http://127.0.0.1:8001"
    assert vllm.collect_vllm_for_metrics()["state"] == "running"
    block = vllm.vllm_settings_block()
    assert (block["container"], block["controllable"], block["control_reason"]) == (True, False, vllm._IN_CONTAINER)


@pytest.mark.parametrize("url,api_url,listen,same", [
    ("http://127.0.0.1:8001", "http://127.0.0.1:8001", "", True), ("http://LocalHost:8001/", "http://127.0.0.1:8001", "", True),
    ("http://[::1]:8001", "http://127.0.0.1:8001", "", False), ("http://172.17.0.2:8000", "http://172.17.0.2:8000", "", True),
    ("http://127.0.0.1", "http://127.0.0.1:80", "", True), ("http://127.0.0.1:8002", "http://127.0.0.1:8001", "0.0.0.0", False),
    ("https://127.0.0.1:8001", "http://127.0.0.1:8001", "0.0.0.0", False),
    ("http://[::1]:8001", "http://127.0.0.1:8001", "0.0.0.0", False), ("http://[::1]:8001", "http://127.0.0.1:8001", "::", True),
    ("http://127.0.0.1:8001", "http://[::1]:8001", "", False), ("http://127.0.0.1:8001", "http://[::1]:8001", "::1", False),
    ("http://localhost:8001", "http://[::1]:8001", "::", True), ("http://127.0.0.2:8001", "http://127.0.0.1:8001", "", False),
    ("http://192.0.2.5:8001", "http://127.0.0.1:8001", "", False),
    ("http://192.0.2.5:8001", "http://127.0.0.1:8001", "127.0.0.1", False),
    ("http://192.0.2.5:8001", "http://127.0.0.1:8001", "0.0.0.0", True),
    ("http://127.0.0.1:8001", "http://192.0.2.5:8001", "", False),
    ("http://[fd00::5]:8001", "http://127.0.0.1:8001", "0.0.0.0", False),
    ("http://[fd00::5]:8001", "http://127.0.0.1:8001", "::", True),
    ("http://192.0.2.6:8001", "http://127.0.0.1:8001", "0.0.0.0", False),
    ("http://thisbox:8001", "http://127.0.0.1:8001", "0.0.0.0", False),
    ("http://0.0.0.0:8001", "http://127.0.0.1:8001", "0.0.0.0", False),
    ("", "", "", False), ("http://127.0.0.1:8001", "", "", False), ("", "http://127.0.0.1:8001", "", False),
    ("http://127.0.0.1:x", "http://127.0.0.1:x", "", False), ("http://[::1:8001", "http://[::1:8001", "", False)])
def test_where_a_detected_key_may_go(vllm, host, monkeypatch, url, api_url, listen, same):
    _own(monkeypatch, vllm, "192.0.2.5", "fd00::5")
    monkeypatch.setattr(vllm, "_here_url", "http://thisbox:8001")
    assert vllm.same_server(url, {"api_url": api_url, "listen": listen}) is same


@pytest.mark.parametrize("kw,listen", [
    ({"host": "0.0.0.0"}, "0.0.0.0"), ({"host": "::"}, "::"), ({}, ""), ({"host": "127.0.0.1"}, "127.0.0.1"),
    ({**CONTAINER, "host": "0.0.0.0"}, ""), ({"listen": "0.0.0.0"}, "0.0.0.0"), ({"listen": "::", "host": "127.0.0.1"}, "::")])
def test_the_detection_keeps_a_listening_address_it_knows(vllm, host, kw, listen):
    host.det = det(**kw)
    vllm.vllm_startup_detect()
    assert vllm._last_det["listen"] == listen


def test_no_facts_no_server(vllm, host):
    assert vllm.same_server("http://127.0.0.1:8001", {}) is False


@pytest.mark.parametrize("name", ["thisbox", "alias.example", "0.0.0.0"])
def test_this_computers_own_name_shows_the_facts(vllm, host, monkeypatch, name):
    _names(monkeypatch, {"alias.example": "127.0.1.1"})
    host.cfg.VLLM_API_URL, host.det = f"http://{name}:8001", det(**CONTAINER, needs_key=True)
    vllm.vllm_startup_detect()
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: pytest.fail("no lookup per request"))
    block = vllm.vllm_settings_block()
    assert (block["container"], block["model"], block["needs_key"]) == (True, "org/m", True)
    assert block["control_reason"] == vllm._IN_CONTAINER


# ── a container beside an old service ──

SILENT = {**CONTAINER, "api_url": "", "port": None, "stable_url": False}


@pytest.mark.parametrize("kw", [CONTAINER, SILENT])
@pytest.mark.parametrize("running,state", [(True, "starting"), (False, "down")])
def test_loading_container_beside_an_old_service_is_not_stopped(vllm, host, kw, running, state):
    host.units, host.det = {"vllm.service": ("inactive", DIRECT)}, det(**{**kw, "running": running})
    vllm.vllm_startup_detect()
    assert vllm.collect_vllm_for_metrics()["state"] == state
    block = vllm.vllm_settings_block()
    assert (block["container"], block["control_reason"]) == (True, vllm._IN_CONTAINER)


@pytest.mark.parametrize("first", ["http://127.0.0.1:8001", "http://172.17.0.2:8000"])
def test_address_stays_while_the_container_loads(vllm, host, first):
    host.units = {"vllm.service": ("inactive", DIRECT)}
    host.det = det(**{**CONTAINER, "api_url": first, "stable_url": "172" not in first})
    vllm.vllm_startup_detect()
    host.det = det(**SILENT)
    vllm.vllm_startup_detect()
    assert host.cfg.VLLM_API_URL == first
    assert vllm.collect_vllm_for_metrics()["state"] == "starting"
    assert vllm.control_state()["reason"] == vllm._IN_CONTAINER


def test_active_service_beside_a_silent_container_follows_the_service(vllm, host):
    host.units, host.det = {"vllm.service": ("active", DIRECT)}, det(**SILENT)
    vllm.vllm_startup_detect()
    assert vllm.collect_vllm_for_metrics()["state"] == "starting" and vllm.control_state()["controllable"] is True


@pytest.mark.parametrize("kw", [CONTAINER, SILENT], ids=["answers", "loading"])
@pytest.mark.parametrize("state", ["inactive", "failed"])
def test_a_saved_stopped_service_keeps_the_page_beside_a_container(vllm, host, kw, state):
    host.cfg.VLLM_SYSTEMD_UNIT, host.cfg._explicit_keys = "vllm.service", {"VLLM_SYSTEMD_UNIT"}
    host.units, host.det = {"vllm.service": (state, DIRECT)}, det(**kw)
    vllm.vllm_startup_detect()
    assert host.cfg.VLLM_API_URL == "http://localhost:8000" and vllm.collect_vllm_for_metrics()["state"] == "stopped"
    block = vllm.vllm_settings_block()
    assert (block["container"], block["controllable"], block["unit"]) == (False, True, "vllm.service")
    assert vllm.vllm_server_start_endpoint()["ok"] is True


# ── the API stops answering ──

def _tick(vllm, host, at, up):
    host.clock[0], host.models = at, ["org/m"] if up else None
    vllm.collect_vllm_for_metrics()
    vllm.vllm_redetect_tick()
    return len(host.detect_calls)


def test_a_lost_api_detects_again_at_once(vllm, host):
    vllm.vllm_startup_detect()
    assert [_tick(vllm, host, at, up) for at, up in ((1005.0, True), (1010.0, False), (1015.0, False), (1100.0, False))] \
        == [1, 2, 2, 2]


def test_an_api_that_flaps_gets_one_early_pass_per_30_s(vllm, host):
    vllm.vllm_startup_detect()
    counts = [_tick(vllm, host, 1000.0 + 5 * i, i % 2 == 0) for i in range(1, 21)]
    assert counts[-1] <= 1 + 4 and counts[0] == 1 and counts[2] == 2


def test_an_api_lost_during_the_wait_is_checked_after_it(vllm, host):
    vllm.vllm_startup_detect()
    seen = [_tick(vllm, host, at, up) for at, up in (
        (1005.0, True), (1010.0, False), (1015.0, True), (1020.0, False), (1035.0, False), (1040.0, False), (1100.0, False))]
    assert seen == [1, 2, 2, 2, 2, 3, 3]


@pytest.mark.parametrize("url,unit,shown", [
    ("http://127.0.0.1:9000", "my-vllm.service", True), ("http://192.0.2.7:9000", "my-vllm.service", False),
    ("http://127.0.0.1:9000", "own.service", False)])
def test_facts_without_an_address_need_the_service_and_a_local_url(vllm, host, url, unit, shown):
    host.cfg.VLLM_API_URL, host.cfg.VLLM_SYSTEMD_UNIT = url, unit
    host.units["own.service"] = ("inactive", DIRECT)
    host.det = det(api_url="", port=None, stable_url=False, needs_key=True)
    vllm.vllm_startup_detect()
    block = vllm.vllm_settings_block()
    assert (block["model"], block["needs_key"]) == (("org/m", True) if shown else ("", False))


@pytest.mark.parametrize("how", ["config file", "just saved"])
def test_a_saved_value_equal_to_the_default_is_kept(vllm, host, how):
    host.units["vllm.service"] = ("active", DIRECT)
    if how == "config file":
        host.cfg._explicit_keys = {"VLLM_API_URL", "VLLM_SYSTEMD_UNIT"}
    else:
        vllm.mark_auto_enabled()
        host.det = det(unit="vllm.service", port=8000, api_url="http://127.0.0.1:8000")
        vllm.vllm_startup_detect()
        assert set(vllm.vllm_settings_save({})["saved"]) == {"VLLM_API_URL", "VLLM_SYSTEMD_UNIT", "VLLM_ENABLED"}
    host.det = det()
    vllm.vllm_startup_detect()
    assert (host.cfg.VLLM_API_URL, host.cfg.VLLM_SYSTEMD_UNIT) == ("http://localhost:8000", "vllm.service")
    assert vllm.vllm_settings_block()["settings_source"] == "saved"
    host.det = det(unit="vllm.service")
    vllm.vllm_startup_detect()
    assert host.cfg.VLLM_API_URL == "http://localhost:8000"


def test_address_that_changes_only_in_stability(vllm, host):
    host.det = det(**CONTAINER, stable_url=False)
    vllm.vllm_startup_detect()
    assert vllm._detected == {} and vllm._unstable_url == "http://127.0.0.1:8001"
    host.det = det(**CONTAINER)
    vllm.vllm_startup_detect()
    assert vllm._detected == {"VLLM_API_URL": "http://127.0.0.1:8001"} and vllm._unstable_url == ""
    host.det = det(**CONTAINER, stable_url=False)
    vllm.vllm_startup_detect()
    assert vllm._detected == {} and vllm._unstable_url == "http://127.0.0.1:8001"


def test_a_new_config_starts_detection_again(vllm, host):
    vllm.vllm_startup_detect()
    fresh = SimpleNamespace(**{**vars(host.cfg), "VLLM_API_URL": "http://localhost:8000", "VLLM_SYSTEMD_UNIT": "vllm.service"})
    vllm.set_context(SimpleNamespace(config=fresh, check_bearer=lambda *_: None))
    assert vllm._detected == {}
    vllm.vllm_redetect_tick()
    assert len(host.detect_calls) == 2 and fresh.VLLM_API_URL == "http://127.0.0.1:8001"


def test_two_detection_passes_never_overlap(vllm, host, monkeypatch):
    def detect(port_hint=None, unit_hint="", **_kw):
        host.detect_calls.append(1)
        if len(host.detect_calls) > 1:
            return host.det
        t = threading.Thread(target=vllm.vllm_startup_detect)
        t.start()
        t.join(5)
        assert not t.is_alive()
        return host.det
    monkeypatch.setattr(vllm, "_detect_module", lambda: SimpleNamespace(detect=detect))
    vllm.vllm_startup_detect()
    assert len(host.detect_calls) == 1 and host.cfg.VLLM_API_URL == "http://127.0.0.1:8001"


def _names(monkeypatch, table):
    def look_up(host, *_a, **_k):
        if host not in table:
            raise socket.gaierror("unknown")
        return [(0, 0, 0, "", (table[host], 0))]
    monkeypatch.setattr(socket, "getaddrinfo", look_up)
    monkeypatch.setattr(socket, "gethostname", lambda: "thisbox")


@pytest.mark.parametrize("name", ["192.0.2.7", "gpu.example", "nowhere.example"])
@pytest.mark.parametrize("unit", ["vllm.service", "gone.service"])
def test_no_local_service_beside_an_address_on_another_computer(vllm, host, monkeypatch, name, unit):
    _names(monkeypatch, {"gpu.example": "192.0.2.7"})
    host.cfg.VLLM_API_URL, host.cfg.VLLM_SYSTEMD_UNIT = f"http://{name}:8000", unit
    vllm.vllm_startup_detect()
    assert host.cfg.VLLM_SYSTEMD_UNIT == unit and vllm._detected == {}
    block = vllm.vllm_settings_block()
    assert (block["unit"], block["controllable"], block["control_reason"]) == ("", False, vllm._NO_UNIT)
    assert (block["model"], block["container"], block["settings_source"]) == ("", False, "saved")
    assert vllm.vllm_server_stop_endpoint() == {"ok": False, "error": vllm._NO_UNIT}
    assert host.ops == [] and host.runs == []


@pytest.mark.parametrize("name", ["thisbox", "alias.example", "127.0.0.1"])
def test_a_name_of_this_computer_is_not_another_computer(vllm, host, monkeypatch, name):
    _names(monkeypatch, {"alias.example": "127.0.1.1"})
    host.cfg.VLLM_API_URL = f"http://{name}:8001"
    vllm.vllm_startup_detect()
    assert host.cfg.VLLM_SYSTEMD_UNIT == "my-vllm.service"


@pytest.mark.parametrize("unit", ["vllm.service", "own.service"])
def test_a_loaded_configured_service_works_beside_a_remote_address(vllm, host, unit):
    host.cfg.VLLM_API_URL, host.cfg.VLLM_SYSTEMD_UNIT = "http://192.0.2.7:8000", unit
    host.units = {unit: ("inactive", DIRECT)}
    host.det = det(unit=unit, running=False)
    vllm.vllm_startup_detect()
    assert (host.cfg.VLLM_API_URL, host.cfg.VLLM_SYSTEMD_UNIT) == ("http://192.0.2.7:8000", unit)
    assert vllm.vllm_server_start_endpoint()["ok"] is True and host.ops[0][1:] == ("start", unit)


def test_unit_name_without_suffix_is_the_same_service(vllm, host):
    host.cfg.VLLM_SYSTEMD_UNIT = "my-vllm"
    vllm.vllm_startup_detect()
    assert host.cfg.VLLM_SYSTEMD_UNIT == "my-vllm" and vllm.vllm_settings_block()["unit"] == "my-vllm.service"


def test_detector_error_is_contained(vllm, host, monkeypatch):
    def boom():
        raise ImportError("no detector")
    monkeypatch.setattr(vllm, "_detect_module", boom)
    vllm.vllm_startup_detect()
    assert host.cfg.VLLM_API_URL == "http://localhost:8000"


def test_disabled_provider_is_not_detected(vllm, host):
    host.cfg.VLLM_ENABLED = False
    vllm.vllm_startup_detect()
    assert host.detect_calls == []


def test_redetect_every_300s(vllm, host):
    vllm.vllm_startup_detect()
    for at, count in ((1100.0, 1), (1299.0, 1), (1300.0, 2), (1301.0, 2)):
        host.clock[0] = at
        vllm.vllm_redetect_tick()
        assert len(host.detect_calls) == count, at


def test_redetect_stops_while_the_api_answers(vllm, host, monkeypatch):
    vllm.vllm_startup_detect()
    monkeypatch.setattr(vllm, "_api_ok", True)
    host.clock[0] = 1301.0
    vllm.vllm_redetect_tick()
    assert len(host.detect_calls) == 1


def test_facts_read_once_for_a_server_that_started_later(vllm, host, monkeypatch):
    host.det = det(**NOTHING)
    vllm.vllm_startup_detect()
    host.det = det(unit="", port=8000, api_url="http://127.0.0.1:8000", needs_key=True)
    monkeypatch.setattr(vllm, "_api_ok", True)
    for at in (1301.0, 1700.0):
        host.clock[0] = at
        vllm.vllm_redetect_tick()
    assert len(host.detect_calls) == 2 and vllm.vllm_settings_block()["needs_key"] is True


def test_redetect_goes_on_while_the_server_is_a_container(vllm, host, monkeypatch):
    host.det = det(**CONTAINER)
    vllm.vllm_startup_detect()
    monkeypatch.setattr(vllm, "_api_ok", True)
    assert vllm.vllm_settings_block()["container"] is True
    host.det, host.clock[0] = det(), 1301.0
    vllm.vllm_redetect_tick()
    block = vllm.vllm_settings_block()
    assert (block["container"], block["unit"], block["controllable"]) == (False, "my-vllm.service", True)


# ── auto-enable ──

def _auto(host, **kw):
    host.cfg.VLLM_ENABLED, host.cfg._auto_role, host.cfg.AGENT_ROLE = False, True, "system_only"
    for k, v in kw.items():
        setattr(host.cfg, k, v)


def test_auto_enable_sets_role(vllm, host):
    _auto(host)
    assert vllm.vllm_auto_enable_tick() is True
    assert host.cfg.VLLM_ENABLED is True and host.cfg.AGENT_ROLE == "vllm_host"
    assert host.cfg.VLLM_API_URL == "http://127.0.0.1:8001"
    assert vllm.vllm_settings_block()["settings_source"] == "detected"


@pytest.mark.parametrize("flag,role", [("LLAMA_ENABLED", "llama_host"), ("LMS_ENABLED", "lms_host")])
def test_auto_enable_with_llama_sets_mixed(vllm, host, flag, role):
    _auto(host, **{flag: True, "AGENT_ROLE": role})
    assert vllm.vllm_auto_enable_tick() is True and host.cfg.AGENT_ROLE == "mixed"


def test_auto_enable_skipped_when_role_fixed(vllm, host):
    _auto(host, _auto_role=False)
    assert vllm.vllm_auto_enable_tick() is False
    assert host.cfg.VLLM_ENABLED is False and host.detect_calls == []


def test_autodetect_false_respected(vllm, host):
    _auto(host, VLLM_AUTODETECT=False)
    assert vllm.vllm_auto_enable_tick() is False
    assert host.cfg.VLLM_ENABLED is False and host.detect_calls == []


def test_auto_enable_nothing_found(vllm, host):
    _auto(host)
    host.det = det(**NOTHING)
    assert vllm.vllm_auto_enable_tick() is False and vllm.vllm_auto_enable_tick() is False
    assert host.cfg.VLLM_ENABLED is False and len(host.detect_calls) == 1


def test_auto_enable_finds_the_configured_unit_by_name(vllm, host):
    _auto(host)
    host.det = det(**NOTHING)
    host.units = {"vllm.service": ("inactive", "/srv/run.sh")}
    assert vllm.vllm_auto_enable_tick() is True and host.cfg.VLLM_SYSTEMD_UNIT == "vllm.service"


def test_auto_enable_by_name_when_the_detector_fails(vllm, host, monkeypatch):
    _auto(host)

    def boom():
        raise ImportError("no detector")
    monkeypatch.setattr(vllm, "_detect_module", boom)
    host.units = {}
    assert vllm.vllm_auto_enable_tick() is False
    host.units, host.clock[0] = {"vllm.service": ("inactive", "/srv/run.sh")}, 1301.0
    assert vllm.vllm_auto_enable_tick() is True and host.cfg.AGENT_ROLE == "vllm_host"


# ── server state ──

def _collect(vllm):
    return vllm.collect_vllm_for_metrics()


def test_active_unit_without_api_is_starting(vllm, host):
    vllm.vllm_startup_detect()
    out = _collect(vllm)
    assert out["state"] == "starting" and out["port"] == 8001


@pytest.mark.parametrize("active", ["inactive", "failed"])
def test_inactive_unit_is_stopped(vllm, host, active):
    host.units["my-vllm.service"] = (active, DIRECT)
    vllm.vllm_startup_detect()
    assert _collect(vllm)["state"] == "stopped"
    assert vllm.vllm_settings_block()["unit_state"] == active


def test_answering_api_is_running_and_no_unit_is_down(vllm, host):
    assert _collect(vllm)["state"] == "down"
    host.models = ["org/live"]
    assert _collect(vllm)["state"] == "running"
    assert vllm.vllm_settings_block()["model"] == "org/live"


def test_starting_is_checked_against_fresh_facts(vllm, host, mods, monkeypatch):
    host.cfg.VLLM_SYSTEMD_UNIT = "my-vllm.service"
    stale = host.show("my-vllm.service")

    def show(unit, force=False):
        return {**stale, "active_state": "failed" if force else "active"}
    monkeypatch.setattr(mods[0], "_unit_show", show)
    assert _collect(vllm)["state"] == "stopped"


def test_a_silent_server_asks_systemd_every_10_s(vllm, host, mods, monkeypatch):
    host.cfg.VLLM_SYSTEMD_UNIT = "my-vllm.service"
    fresh, held = [], {}

    def show(unit, force=False):
        if force or not held:
            held.update(host.show(unit))
            fresh.append(host.clock[0])
        return dict(held)
    monkeypatch.setattr(mods[0], "_unit_show", show)
    for _ in range(6):
        assert _collect(vllm)["state"] == "starting"
        host.clock[0] += 5
    assert fresh in ([1000.0, 1010.0, 1020.0], [1000.0, 1000.0, 1010.0, 1020.0])
    host.units["my-vllm.service"] = ("inactive", DIRECT)
    host.clock[0] = 1026.0
    assert _collect(vllm)["state"] == "starting"
    host.clock[0] = 1031.0
    assert _collect(vllm)["state"] == "stopped"
    host.units["my-vllm.service"] = ("active", DIRECT)
    host.clock[0] = 1041.0
    assert _collect(vllm)["state"] == "starting"


def _failing(vllm, host, restarts):
    """One collector pass 11 s later with this restart count: what the settings block says."""
    host.restarts = restarts
    host.clock[0] += 11
    assert _collect(vllm)["state"] in ("starting", "stopping", "stopped", "running")
    return vllm.vllm_settings_block()["start_failing"]


def test_a_service_that_keeps_restarting_is_failing(vllm, host):
    host.cfg.VLLM_SYSTEMD_UNIT = "my-vllm.service"
    assert [_failing(vllm, host, n) for n in ("0", "1", "2", "7")] == [False, False, True, True]
    assert _failing(vllm, host, "") is True


def test_earlier_restarts_do_not_count_as_failing(vllm, host):
    host.cfg.VLLM_SYSTEMD_UNIT = "my-vllm.service"
    assert [_failing(vllm, host, n) for n in ("5", "5", "6")] == [False] * 3
    assert _failing(vllm, host, "7") is True
    assert _failing(vllm, host, "0") is False


@pytest.mark.parametrize("ended", ["answers", "stops", "control", "edit"])
def test_failing_ends_with_an_answer_a_stop_or_an_action(vllm, host, ended, monkeypatch):
    host.cfg.VLLM_SYSTEMD_UNIT = "my-vllm.service"
    assert [_failing(vllm, host, n) for n in ("0", "4")] == [False, True]
    if ended == "answers":
        host.models = ["org/m"]
        assert _failing(vllm, host, "4") is False
        host.models = None
    elif ended == "stops":
        host.units["my-vllm.service"] = ("inactive", DIRECT)
        assert _failing(vllm, host, "4") is False
        host.units["my-vllm.service"] = ("active", DIRECT)
    elif ended == "control":
        assert vllm.vllm_server_restart_endpoint()["ok"] is True
    else:
        monkeypatch.setattr(vllm, "edit_refusal", lambda cur: "")
        monkeypatch.setattr(vllm, "_svcconfig_write", lambda *_a, **_k: {"ok": True})
        assert vllm.vllm_svcconfig_post({"binary": "/opt/v/bin/vllm serve org/m", "restart": True}) == {"ok": True}
    assert vllm.vllm_settings_block()["start_failing"] is False
    assert _failing(vllm, host, "4") is False


def test_a_restart_count_that_cannot_be_read_changes_nothing(vllm, host, monkeypatch):
    host.cfg.VLLM_SYSTEMD_UNIT = "my-vllm.service"

    def missing(*_a, **_k):
        raise FileNotFoundError("systemctl")
    monkeypatch.setattr(vllm.subprocess, "run", missing)
    assert _failing(vllm, host, "9") is False


def test_a_server_on_its_way_down_keeps_the_count(vllm, host):
    host.cfg.VLLM_SYSTEMD_UNIT = "my-vllm.service"
    assert [_failing(vllm, host, n) for n in ("0", "2")] == [False, True]
    host.units["my-vllm.service"] = ("deactivating", DIRECT)
    assert _failing(vllm, host, "2") is True


def test_a_slow_stop_is_stopping_until_it_ends(vllm, host, monkeypatch):
    host.cfg.VLLM_SYSTEMD_UNIT = "my-vllm.service"
    assert _collect(vllm)["state"] == "starting"
    seen = []

    def stop(*_a, **_k):
        host.units["my-vllm.service"] = ("deactivating", DIRECT)
        seen.append(_collect(vllm)["state"])
        host.models = ["org/m"]
        seen.append(_collect(vllm)["state"])
        host.models = None
        host.units["my-vllm.service"] = ("inactive", DIRECT)
        return {"ok": True}
    monkeypatch.setattr(vllm._shared, "svcconfig_op", stop)
    assert vllm.vllm_server_stop_endpoint()["ok"] is True
    assert seen == ["stopping", "running"] and _collect(vllm)["state"] == "stopped"
    assert vllm.vllm_settings_block()["unit_state"] == "inactive"


@pytest.mark.parametrize("how", ["stop", "save and restart"])
def test_no_old_word_while_the_agent_acts(vllm, host, mods, monkeypatch, how):
    host.cfg.VLLM_SYSTEMD_UNIT, cache, seen = "my-vllm.service", {}, []

    def show(unit, force=False):
        if force or not cache:
            cache.update(host.show(unit))
        return dict(cache)
    monkeypatch.setattr(mods[0], "_unit_show", show)
    monkeypatch.setattr(mods[0], "_unit_info_invalidate", cache.clear)

    def act(*_a, **_k):
        for state in ("active", "deactivating"):
            host.units["my-vllm.service"] = (state, DIRECT)
            seen.append(_collect(vllm)["state"])
        host.units["my-vllm.service"] = ("inactive", DIRECT)
        return {"ok": True}
    monkeypatch.setattr(vllm._shared, "svcconfig_op", act)
    monkeypatch.setattr(vllm._shared, "svcconfig_apply", act)
    if how == "stop":
        assert vllm.vllm_server_stop_endpoint()["ok"] is True
    else:
        assert vllm._svcconfig_write(["/opt/v/bin/vllm", "serve", "org/m"], [], restart=True)["ok"] is True
    assert seen == ["starting", "stopping"] and _collect(vllm)["state"] == "stopped" and vllm._actions == 0


def test_an_action_during_the_count_wins(vllm, host, monkeypatch):
    host.cfg.VLLM_SYSTEMD_UNIT = "my-vllm.service"
    assert _failing(vllm, host, "0") is False

    def count(_unit):
        vllm._unit_info_invalidate()
        return 9
    monkeypatch.setattr(vllm, "_restart_count", count)
    assert _failing(vllm, host, "9") is False


def test_a_helper_that_times_out_is_not_tried_again_with_sudo(vllm, host):
    host.cfg.VLLM_SYSTEMD_UNIT = "my-vllm.service"
    host.op_result = {"ok": False, "error": "Write failed: timed out; see the agent log", "timed_out": True}
    out = vllm.vllm_server_stop_endpoint()
    assert out == {"ok": False, "error": "vLLM did not stop within 180 seconds. See the server log."}
    assert not [r for r in host.runs if r[0] == "sudo"]


def test_a_wrapper_timeout_is_marked(vllm, host, monkeypatch):
    def slow(argv, **kw):
        raise vllm.subprocess.TimeoutExpired(argv, kw["timeout"])
    monkeypatch.setattr(vllm._shared.subprocess, "run", slow)
    assert vllm._shared._run_wrapper("/w", b"", 5)["timed_out"] is True


def test_save_with_a_restart_waits_as_long(vllm, host, monkeypatch):
    host.cfg.VLLM_SYSTEMD_UNIT = "my-vllm.service"
    monkeypatch.setattr(vllm._shared, "_run_wrapper", lambda *_a: {"ok": True, "error": None})
    assert vllm._svcconfig_write(["/opt/v/bin/vllm", "serve", "org/m"], [], restart=True) == {"ok": True}
    assert host.waits == [vllm.RESTART_TIMEOUT_S]


@pytest.mark.parametrize("helper", [3, 2])
@pytest.mark.parametrize("slow_part", ["apply", "restart"])
def test_a_save_whose_restart_is_late_says_it_was_saved(vllm, host, monkeypatch, helper, slow_part):
    host.cfg.VLLM_SYSTEMD_UNIT, host.helper = "my-vllm.service", helper
    late = {"ok": False, "error": "Write failed: timed out; see the agent log", "timed_out": True}
    monkeypatch.setattr(vllm, "edit_refusal", lambda cur: "")
    monkeypatch.setattr(vllm._shared, "_run_wrapper", lambda *_a: late if slow_part == "apply" else {"ok": True, "error": None})
    host.op_result = late

    def slow(argv, **kw):
        raise vllm.subprocess.TimeoutExpired(argv, 180)
    monkeypatch.setattr(vllm._shared.subprocess, "run", slow)
    out = vllm.vllm_svcconfig_post({"binary": "/opt/v/bin/vllm serve org/m", "restart": True})
    assert out == (late if slow_part == "apply" else {
        "ok": False, "error": "The start command was saved, but vLLM did not restart within 180 seconds. See the server log."})


def test_control_waits_out_a_server_that_is_still_loading(vllm, host):
    host.cfg.VLLM_SYSTEMD_UNIT = "my-vllm.service"
    for act in (vllm.vllm_server_start_endpoint, vllm.vllm_server_stop_endpoint, vllm.vllm_server_restart_endpoint):
        assert act()["ok"] is True
    assert host.waits == [vllm.RESTART_TIMEOUT_S] * 3 and vllm.RESTART_TIMEOUT_S > 90


def test_the_certificate_warning_is_turned_off_once(vllm, host, monkeypatch):
    calls = []
    monkeypatch.setattr(vllm.warnings, "filterwarnings", lambda *a, **k: calls.append(a))
    vllm._quiet_certificate_warning.cache_clear()
    for _ in range(3):
        assert vllm.tls_args("https://127.0.0.1:8000") == {"verify": False}
    vllm._quiet_certificate_warning.cache_clear()
    assert len(calls) == 1


@pytest.mark.parametrize("url,port", [("http://h:8123/", 8123), ("http://h", 80), ("https://h", 443)])
def test_port_is_a_number(vllm, host, url, port):
    host.cfg.VLLM_API_URL = url
    assert _collect(vllm)["port"] == port


# ── settings block ──

def test_settings_block_has_no_numbers(vllm, host):
    vllm.vllm_startup_detect()
    block = vllm.vllm_settings_block()
    assert set(block) == BLOCK_KEYS
    assert all(type(v) in (str, bool) for v in block.values())
    assert block["unit"] == "my-vllm.service" and block["unit_state"] == "active" and block["model"] == "org/m"
    assert block["unit_user"] == "ana" and block["agent_user"] == "ana"
    assert block["controllable"] is True and block["control_reason"] == "" and block["helper_update"] is False
    assert block["install_type"] == "script" and block["key_set"] is False


def test_settings_block_without_any_server(vllm, host):
    host.det = det(**NOTHING)
    vllm.vllm_startup_detect()
    block = vllm.vllm_settings_block()
    assert (block["settings_source"], block["unit"], block["unit_state"]) == ("default", "", "none")
    assert block["controllable"] is False and block["needs_key"] is False


def test_facts_of_another_server_are_not_shown(vllm, host):
    host.cfg.VLLM_API_URL, host.cfg.VLLM_SYSTEMD_UNIT = "http://127.0.0.1:9000", "own.service"
    host.units["own.service"] = ("inactive", DIRECT)
    host.det = det(**CONTAINER, needs_key=True)
    vllm.vllm_startup_detect()
    block = vllm.vllm_settings_block()
    assert (block["container"], block["needs_key"], block["model"]) == (False, False, "")
    assert block["controllable"] is True


def test_container_on_its_own_address_is_shown(vllm, host):
    host.det = det(**CONTAINER, stable_url=False, api_url="http://172.17.0.2:8000", port=8000)
    vllm.vllm_startup_detect()
    block = vllm.vllm_settings_block()
    assert block["api_url"] == "http://172.17.0.2:8000" and block["container"] is True
    host.det = det(**CONTAINER, stable_url=False, api_url="http://172.17.0.3:8000", port=8000)
    vllm.vllm_startup_detect()
    assert host.cfg.VLLM_API_URL == "http://172.17.0.3:8000"


@pytest.mark.parametrize("answered", [True, False])
def test_containers_that_cannot_be_told_apart_are_shown_normally(vllm, host, answered):
    host.cfg.VLLM_API_URL = "http://127.0.0.1:9000"
    host.det = det(**{**CONTAINER, "pid": None, "process_user": "", "model": "", "launch": "", "config_file": "",
                      "port": 9000 if answered else None, "api_url": "http://127.0.0.1:9000" if answered else "",
                      "stable_url": answered})
    vllm.vllm_startup_detect()
    assert host.detect_calls == [(9000, "vllm.service")] and host.cfg.VLLM_API_URL == "http://127.0.0.1:9000"
    host.models = ["org/live"] if answered else None
    out, block = _collect(vllm), vllm.vllm_settings_block()
    assert (out["state"], out["port"]) == ("running" if answered else "starting", 9000)
    assert all(type(v) in (str, bool) for v in block.values())
    assert (block["container"], block["unit"], block["unit_state"]) == (True, "", "none")
    assert block["model"] == ("org/live" if answered else "") and "container" in block["control_reason"]
    assert (block["settings_source"], block["controllable"]) == ("saved", False)
    assert vllm.vllm_log_tail()["error"] == "Container logs are not available here."


def test_auto_enable_with_containers_that_cannot_be_told_apart(vllm, host):
    _auto(host)
    host.det = det(**{**CONTAINER, "pid": None, "model": "", "launch": "", "port": None, "api_url": "", "stable_url": False})
    assert vllm.vllm_auto_enable_tick() is True
    assert (host.cfg.VLLM_API_URL, host.cfg.AGENT_ROLE) == ("http://localhost:8000", "vllm_host")
    assert vllm.vllm_settings_block()["container"] is True


def test_real_detector_module_is_importable(vllm):
    module = vllm._detect_module()
    assert module.__name__ == "detect_vllm" and module.Detection().found is False


@pytest.mark.parametrize("kind", ["script", "package", "binary"])
def test_install_type(vllm, host, mods, monkeypatch, kind):
    llama = mods[0]
    if kind == "package":
        inst = Path(host.cfg.AGENT_INSTALL_DIR)
        inst.mkdir()
        (inst / llama._PKG_STATE_MARKER).write_text("")
    if kind == "binary":
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(llama, "_SVCCONFIG_WRAPPER", "/nonexistent/helper")
    block = vllm.vllm_settings_block()
    assert block["install_type"] == kind and block["root_update_cmd"] == llama._root_update_cmd()


# ── https to this computer ──

@pytest.mark.parametrize("url,skip", [
    ("https://127.0.0.1:8000", True), ("https://localhost:8000", True), ("https://[::1]:8000", True),
    ("https://192.0.2.10:8000", False), ("https://vllm.example:8000", False), ("http://127.0.0.1:8000", False)])
def test_certificate_only_skipped_on_this_computer(vllm, host, url, skip):
    host.cfg.VLLM_API_URL, host.models = url, ["m"]
    _collect(vllm)
    vllm.vllm_models_endpoint()
    assert len(host.got) == 3 and all(kw == ({"verify": False} if skip else {}) for _u, kw in host.got)


def _own(monkeypatch, vllm, *ips):  # noqa: F811
    nets = []
    module = SimpleNamespace(_own_ips=lambda net: nets.append(net) or {ipaddress.ip_address(i) for i in ips})
    monkeypatch.setattr(vllm, "_detect_module", lambda: module)
    return nets


def test_only_an_address_of_this_computer_counts_as_local(vllm, host, monkeypatch):
    class AnyBind:
        """A socket on a host with ip_nonlocal_bind=1: every bind works."""
        def __init__(self, *_a): pass
        def __enter__(self): return self
        def __exit__(self, *_a): return None
        def bind(self, _at): return None
    monkeypatch.setattr(socket, "socket", AnyBind)
    nets = _own(monkeypatch, vllm, "192.0.2.5", "fd00::5")
    assert [vllm.tls_args(f"https://{h}:8000") for h in ("192.0.2.5", "[fd00::5]")] == [{"verify": False}] * 2
    assert [vllm.tls_args(f"https://{h}:8000") for h in ("192.0.2.6", "[fd00::6]", "0.0.0.0")] == [{}] * 3
    assert set(nets) == {"/proc/net"}
    other = det(port=8080, api_url="http://127.0.0.1:8080")
    assert vllm.owns_url(other, "http://192.0.2.5:8080") and not vllm.owns_url(other, "http://192.0.2.6:8080")


@pytest.mark.parametrize("known", ["none", "error"])
def test_unknown_addresses_are_verified(vllm, host, monkeypatch, known):
    if known == "none":
        _own(monkeypatch, vllm)
    assert vllm.tls_args("https://192.0.2.5:8000") == {}
    assert vllm.tls_args("https://127.0.0.1:8000") == {"verify": False}


@pytest.mark.parametrize("url,skip", [("https://127.0.0.1:8000", True), ("https://vllm.example:8000", False)])
def test_chat_and_the_timings_shim_follow_the_same_rule(vllm, host, mods, monkeypatch, url, skip):
    host.cfg.VLLM_API_URL, sent = url, []

    async def forward(sub, request, api_url, **kw):
        sent.append(kw)
    monkeypatch.setattr(vllm._shared, "openai_forward", forward)
    asyncio.run(vllm.vllm_openai_chat(None))
    assert sent == [{"verify": False} if skip else {}]
    shim = SimpleNamespace(session=SimpleNamespace(verify=True))
    monkeypatch.setattr(mods[2]._shim, "Shim", lambda *a, **k: shim)
    assert mods[2]._open_shim(url).session.verify is (not skip)


# ── start-up probe in the agent ──

def _probe(monkeypatch, vllm, found=None, http=(), units=(), llama="", lms="", identify=None, **cfg):  # noqa: F811
    """Runs _probe_and_autoconfigure with fake sightings; returns the config it filled."""
    body = "".join(re.search(rf"^def {name}\(.*?(?=^\S)", _SRC, re.M | re.S).group(0) for name in (
        "_probe_vllm_detector", "_vllm_answers", "_vllm_identified", "_mark_vllm_auto_enabled", "_probe_and_autoconfigure"))
    calls, marks = [], []

    def detect(port_hint=None, unit_hint="", **_kw):
        calls.append((port_hint, unit_hint))
        return found or det(**NOTHING)
    fake = types.ModuleType("providers.vllm")
    fake.api_port, fake.owns_url, fake.identified_at = vllm.api_port, vllm.owns_url, vllm.identified_at
    asked = []

    def ask(port, **kw):
        asked.append((port, kw))
        if identify is None:
            raise OSError("no answer")
        return identify
    fake._detect_module = lambda: SimpleNamespace(detect=detect, _identify=ask)
    monkeypatch.setattr(vllm, "_detect_module", fake._detect_module)
    fake.mark_auto_enabled = lambda: marks.append("vllm")
    pkg = types.ModuleType("providers")
    pkg.vllm = fake
    monkeypatch.setitem(sys.modules, "providers", pkg)
    monkeypatch.setitem(sys.modules, "providers.vllm", fake)
    c = SimpleNamespace(
        AGENT_OS="linux", AGENT_USER="", AGENT_ROLE="auto", LLAMA_ENABLED=False, LLAMA_API_URL="http://localhost:8080",
        LLAMA_LOG_FILE="", LLAMA_SYSTEMD_UNIT="llama_server.service", LMS_ENABLED=False, LMS_CMD="",
        LMS_API_URL="http://localhost:1234", VLLM_ENABLED=False, VLLM_AUTODETECT=True,
        VLLM_API_URL="http://localhost:8000", VLLM_SYSTEMD_UNIT="vllm.service", OPENCLAW_AGENTS_DIR="",
        OPENCLAW_ENABLED=False, IMGGEN_PORT=1, IMGGEN_ENABLED=False, PERF_TARGET_AWAKE="a", PERF_TARGET_SLEEP="b")
    for k, v in cfg.items():
        setattr(c, k, v)
    no_files = SimpleNamespace(isfile=lambda p: False, isdir=lambda p: False, join="/".join, expanduser=lambda p: p)
    ns = {"os": SimpleNamespace(path=no_files), "pwd": None, "psutil": SimpleNamespace(process_iter=lambda a: []),
          "_probe_http": lambda url, timeout=1.5: (any(url.startswith(h) for h in http), "x"),
          "_probe_systemd_unit": lambda name: (name in units, "inactive"),
          "_probe_llama_detector": lambda cfg: llama, "_probe_lms_detector": lambda cfg: lms,
          "_mark_lms_auto_enabled": lambda: marks.append("lms")}
    exec(compile("from __future__ import annotations\n" + body, str(_AGENT_PY), "exec"), ns)
    ns["_probe_and_autoconfigure"](c)
    c.calls, c.marks, c.asked = calls, marks, asked
    return c


def test_port_8080_vllm_is_not_llama(vllm, monkeypatch):
    c = _probe(monkeypatch, vllm, det(port=8080, api_url="http://127.0.0.1:8080"), http=["http://localhost:8080"])
    assert (c.LLAMA_ENABLED, c.VLLM_ENABLED, c.AGENT_ROLE) == (False, True, "vllm_host")
    assert c.marks == ["vllm"]


def test_port_1234_vllm_is_not_lmstudio(vllm, monkeypatch):
    c = _probe(monkeypatch, vllm, det(port=1234, api_url="http://127.0.0.1:1234"), http=["http://localhost:1234"])
    assert (c.LMS_ENABLED, c.VLLM_ENABLED, c.AGENT_ROLE) == (False, True, "vllm_host")


def test_real_llama_still_found_beside_vllm(vllm, monkeypatch):
    on_8001 = _probe(monkeypatch, vllm, det(), http=["http://localhost:8080"])
    by_unit = _probe(monkeypatch, vllm, det(port=8080, api_url="http://127.0.0.1:8080"),
                     http=["http://localhost:8080"], units=["llama_server.service"])
    by_detector = _probe(monkeypatch, vllm, det(port=8080, api_url="http://127.0.0.1:8080"), llama="unit x")
    for c in (on_8001, by_unit, by_detector):
        assert (c.LLAMA_ENABLED, c.VLLM_ENABLED, c.AGENT_ROLE) == (True, True, "mixed")


@pytest.mark.parametrize("identify,claimed", [("open", False), ("key", False), ("", True), ("other", True), (None, True)])
def test_bare_answer_counts_unless_it_identifies_as_vllm(vllm, monkeypatch, identify, claimed):
    both = ["http://localhost:8080", "http://localhost:1234"]
    c = _probe(monkeypatch, vllm, det(**{**CONTAINER, "port": None, "api_url": ""}), http=both, identify=identify)
    assert (c.LLAMA_ENABLED, c.LMS_ENABLED) == (claimed, claimed)
    assert c.asked == [(port, {"address": "127.0.0.1", "tls": False}) for port in (8080, 1234)]


@pytest.mark.parametrize("url,where", [
    ("https://127.0.0.2:8080", {"address": "127.0.0.2", "tls": True}), ("http://[::1]:8080", {"address": "::1", "tls": False}),
    ("http://192.0.2.7:8080", None), ("http://gpu.example:8080", None)])
def test_identity_is_asked_only_on_this_computer(vllm, monkeypatch, url, where):
    c = _probe(monkeypatch, vllm, http=[url], identify="open", LLAMA_API_URL=url)
    assert c.asked == ([(8080, where)] if where else []) and c.LLAMA_ENABLED is (where is None)


def test_identity_is_not_asked_when_another_sign_is_there(vllm, monkeypatch):
    c = _probe(monkeypatch, vllm, http=["http://localhost:8080", "http://localhost:1234"], identify="open",
               units=["llama_server.service"], lms="port 1240")
    assert (c.LLAMA_ENABLED, c.LMS_ENABLED, c.asked) == (True, True, [])


def test_lms_cli_still_counts_when_vllm_has_its_port(vllm, monkeypatch):
    c = _probe(monkeypatch, vllm, det(port=1234, api_url="http://127.0.0.1:1234"), lms="port 1240")
    assert c.LMS_ENABLED is True and c.AGENT_ROLE == "mixed"


def test_llama_on_another_computer_still_counts(vllm, monkeypatch):
    c = _probe(monkeypatch, vllm, det(port=8080, api_url="http://127.0.0.1:8080"),
               http=["http://gpu.example:8080"], LLAMA_API_URL="http://gpu.example:8080")
    assert c.LLAMA_ENABLED is True


def test_stopped_vllm_does_not_own_a_port(vllm, monkeypatch):
    c = _probe(monkeypatch, vllm, det(running=False, port=8080, api_url="http://127.0.0.1:8080"),
               http=["http://localhost:8080"])
    assert c.LLAMA_ENABLED is True


def test_probe_finds_a_stopped_script_service_by_name(vllm, monkeypatch):
    c = _probe(monkeypatch, vllm, units=["vllm.service"])
    assert (c.VLLM_ENABLED, c.AGENT_ROLE) == (True, "vllm_host")


def test_probe_autodetect_false_respected(vllm, monkeypatch):
    c = _probe(monkeypatch, vllm, det(), units=["vllm.service"], VLLM_AUTODETECT=False)
    assert (c.VLLM_ENABLED, c.AGENT_ROLE, c.calls) == (False, "system_only", [])
    on = _probe(monkeypatch, vllm, det(port=8080, api_url="http://127.0.0.1:8080"), http=["http://localhost:8080"],
                VLLM_AUTODETECT=False, VLLM_ENABLED=True)
    assert (on.VLLM_ENABLED, on.LLAMA_ENABLED, on.AGENT_ROLE, on.marks) == (True, False, "vllm_host", [])


def test_config_remembers_which_values_were_set(monkeypatch, tmp_path):
    src = re.search(r"^class AgentConfig:.*?(?=^\S)", _SRC, re.M | re.S).group(0)
    (tmp_path / "agent_config.yaml").write_text(json.dumps(
        {"AGENT_ROLE": "system_only", "VLLM_SYSTEMD_UNIT": "vllm.service", "HF_CLI_PATH": "", "NOT_A_KEY": 1}))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LSA_VLLM_API_URL", "http://localhost:8000")
    ns = {"os": os, "sys": sys, "Path": Path, "socket": socket, "DEFAULT_INSTALL_DIR": str(tmp_path),
          "__file__": str(_AGENT_PY), "yaml": SimpleNamespace(safe_load=json.loads), "_DEPRECATED_CONFIG_KEYS": (), "_TRISTATE_COLLECT_KEYS": (),
          "_detect_user": lambda: "ana", "_detect_default_lms_cmd": lambda: "", "_detect_default_hf_cmd": lambda: "",
          "_default_log_file": lambda d: "x", "_env_override_value": lambda k, cur, raw, ref=None: raw}
    exec(compile("from __future__ import annotations\nfrom typing import Any\n" + src, str(_AGENT_PY), "exec"), ns)
    cfg = ns["AgentConfig"].load()
    assert {"VLLM_SYSTEMD_UNIT", "VLLM_API_URL", "AGENT_ROLE"} <= cfg._explicit_keys
    assert not {"HF_CLI_PATH", "NOT_A_KEY", "VLLM_ENABLED"} & cfg._explicit_keys


def test_agent_wiring():
    assert re.search(r"^    VLLM_AUTODETECT: bool = True", _SRC, re.M)
    tick = re.search(r"^def _collector_tick\(.*?(?=^\S)", _SRC, re.M | re.S).group(0)
    assert "vllm_auto_enable_tick()" in tick and "vllm_redetect_tick()" in tick
    life = re.search(r"^async def _lifespan\(.*?(?=^\S)", _SRC, re.M | re.S).group(0)
    assert "providers.vllm.vllm_startup_detect()" in life
    sample = re.search(r"^def _probe_and_reconcile\(.*?(?=^\S)", _SRC, re.M | re.S).group(0)
    assert 'v["settings"] = vllm_settings_block()' in sample
