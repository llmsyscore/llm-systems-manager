"""#1421: POST /vllm/settings/save writes the detected vLLM settings to agent_config.yaml."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from tests._vllm_host import CONTAINER, NOTHING, det, host, mods, vllm

# The fixtures that this file's tests take by name.
__all__ = ["host", "mods", "vllm"]

WANT = {"VLLM_API_URL": "http://127.0.0.1:8001", "VLLM_SYSTEMD_UNIT": "my-vllm.service"}


def _auto(host):
    host.cfg.VLLM_ENABLED, host.cfg._auto_role, host.cfg.AGENT_ROLE = False, True, "system_only"


def _refused(reply):
    assert reply.status_code == 409
    assert json.loads(reply.body) == {"reason": "not-detected", "detail": "There are no detected settings to save."}


def test_save_writes_keys(vllm, host):
    vllm.vllm_startup_detect()
    assert vllm.vllm_settings_save({}) == {"ok": True, "saved": WANT, "settings_source": "saved"}
    lines = host.file.read_text().splitlines()
    assert 'VLLM_API_URL: "http://127.0.0.1:8001"' in lines and 'VLLM_SYSTEMD_UNIT: "my-vllm.service"' in lines
    host.det = det(port=8002, api_url="http://127.0.0.1:8002")
    vllm.vllm_startup_detect()
    assert host.cfg.VLLM_API_URL == "http://127.0.0.1:8001"


@pytest.mark.parametrize("how", ["manual", "tick", "startup"])
def test_save_writes_enabled_only_when_auto(vllm, host, how):
    if how == "tick":
        _auto(host)
        assert vllm.vllm_auto_enable_tick() is True
    else:
        if how == "startup":
            vllm.mark_auto_enabled()
        vllm.vllm_startup_detect()
    want = WANT if how == "manual" else {**WANT, "VLLM_ENABLED": True}
    assert vllm.vllm_settings_save({})["saved"] == want
    assert ("VLLM_ENABLED: true" in host.file.read_text().splitlines()) is (how != "manual")


def test_save_409(vllm, host):
    before = host.file.read_text()
    _refused(vllm.vllm_settings_save({}))
    vllm.vllm_startup_detect()
    vllm.vllm_settings_save({})
    after = host.file.read_text()
    _refused(vllm.vllm_settings_save({}))
    assert after != before and host.file.read_text() == after


def test_changing_address_is_never_saved(vllm, host):
    _auto(host)
    host.det = det(**CONTAINER, stable_url=False, api_url="http://172.17.0.2:8000", port=8000)
    assert vllm.vllm_auto_enable_tick() is True
    r = vllm.vllm_settings_save({})
    assert "VLLM_API_URL" not in r["saved"] and r["saved"]["VLLM_ENABLED"] is True
    assert "172.17.0.2" not in host.file.read_text()
    assert host.cfg.VLLM_API_URL == "http://172.17.0.2:8000"


def test_a_detection_during_save_is_not_lost(vllm, host, monkeypatch):
    vllm.vllm_startup_detect()
    write = vllm.llama_inventory.set_yaml_keys

    def slow(path, values):
        host.det = det(port=8002, api_url="http://127.0.0.1:8002")
        late.start()
        late.join(0.2)
        return write(path, values)
    late = threading.Thread(target=vllm.vllm_startup_detect)
    monkeypatch.setattr(vllm.llama_inventory, "set_yaml_keys", slow)
    assert vllm.vllm_settings_save({})["saved"] == WANT
    late.join(5)
    assert not late.is_alive()
    assert host.cfg.VLLM_API_URL == WANT["VLLM_API_URL"] and vllm._detected == {}


def test_save_does_not_wait_for_a_detection_pass(vllm, host, monkeypatch):
    vllm.vllm_startup_detect()
    replies = []

    def detect(**_kw):
        t = threading.Thread(target=lambda: replies.append(vllm.vllm_settings_save({})))
        t.start()
        t.join(5)
        return host.det
    monkeypatch.setattr(vllm, "_detect_module", lambda: SimpleNamespace(detect=detect))
    vllm.vllm_startup_detect()
    assert [r["saved"] for r in replies] == [WANT]


def test_an_address_nothing_confirmed_is_not_saved(vllm, host):
    _auto(host)
    host.det, host.units = det(**NOTHING), {"vllm.service": ("inactive", "/srv/run.sh")}
    assert vllm.vllm_auto_enable_tick() is True
    assert vllm.vllm_settings_save({})["saved"] == {"VLLM_SYSTEMD_UNIT": "vllm.service", "VLLM_ENABLED": True}
    _refused(vllm.vllm_settings_save({}))


def test_no_local_service_is_saved_beside_a_remote_address(vllm, host):
    _auto(host)
    host.cfg.VLLM_API_URL, host.cfg._explicit_keys = "http://192.0.2.7:8000", {"VLLM_API_URL"}
    assert vllm.vllm_auto_enable_tick() is True
    assert vllm.vllm_settings_save({})["saved"] == {"VLLM_ENABLED": True}
    assert host.cfg.VLLM_SYSTEMD_UNIT == "vllm.service"


@pytest.mark.parametrize("name,saved", [("192.0.2.7", False), ("gpu.example", False), ("127.0.0.1", True)])
def test_a_loaded_service_is_not_saved_beside_a_remote_address(vllm, host, name, saved):
    _auto(host)
    host.cfg.VLLM_API_URL, host.cfg._explicit_keys = f"http://{name}:9000", {"VLLM_API_URL"}
    host.units, host.det = {"vllm.service": ("active", "/srv/run.sh")}, det(unit="vllm.service")
    assert vllm.vllm_auto_enable_tick() is True
    want = {"VLLM_ENABLED": True, **({"VLLM_SYSTEMD_UNIT": "vllm.service"} if saved else {})}
    assert vllm.vllm_settings_save({})["saved"] == want


def test_the_host_lookup_runs_only_in_the_detection_and_without_the_lock(vllm, host, monkeypatch):
    held = []
    _auto(host)
    host.cfg.VLLM_API_URL, host.units = "http://gpu.example:9000", {"vllm.service": ("active", "/srv/run.sh")}
    host.det = det(**NOTHING)
    monkeypatch.setattr(vllm.socket, "getaddrinfo", lambda *_a, **_k: held.append(vllm._settings_lock.locked()) or [])
    assert vllm.vllm_auto_enable_tick() is True
    assert vllm.vllm_settings_save({})["saved"] == {"VLLM_ENABLED": True} and held == [False]


def test_nothing_to_save_when_only_the_changing_address_was_found(vllm, host):
    host.det = det(**CONTAINER, stable_url=False, api_url="http://172.17.0.2:8000", port=8000)
    vllm.vllm_startup_detect()
    assert vllm.vllm_settings_block()["settings_source"] == "default"
    _refused(vllm.vllm_settings_save({}))


def test_save_without_a_config_file_or_when_unwritable(vllm, host, monkeypatch):
    vllm.vllm_startup_detect()

    def boom(*_a):
        raise PermissionError("no")
    monkeypatch.setattr(vllm.llama_inventory, "set_yaml_keys", boom)
    r = vllm.vllm_settings_save({})
    assert r.status_code == 500 and "permission denied" in json.loads(r.body)["error"]
    host.cfg._loaded_from = None
    assert vllm.vllm_settings_save({}).status_code == 500
    assert vllm.vllm_settings_block()["settings_source"] == "detected"


def test_save_route_registered(vllm):
    assert ("POST", "/vllm/settings/save", vllm.vllm_settings_save) in vllm._ROUTES
