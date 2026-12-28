"""A fake host for the vLLM run-time tests (#1421): detector result, systemd facts, root helper, API and commands."""
from __future__ import annotations

import shutil
import socket
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests._vllm_tools_load import load

_EXAMPLE = Path(__file__).resolve().parents[1] / "agent_config.yaml.example"
DIRECT = "/opt/v/bin/vllm serve org/m --port 8001"
UNIT_BAKED = "/etc/systemd/system/"


def det(**kw):
    """A Detection of a running my-vllm.service on port 8001, with any field replaced."""
    d = dict(found=True, running=True, pid=4242, process_user="ana", unit="my-vllm.service",
             unit_path="/etc/systemd/system/my-vllm.service", unit_user="ana", unit_state="active", container=False,
             host="", port=8001, api_url="http://127.0.0.1:8001", stable_url=True, model="org/m", config_file="",
             needs_key=False, launch="direct", identified=True, trusted=True, listen="", holds_port=True, candidates=[4242])
    d.update(kw)
    return SimpleNamespace(**d)


NOTHING = dict(found=False, running=False, pid=None, process_user="", unit="", unit_path="", unit_user="",
               unit_state="", port=None, api_url="", stable_url=False, model="", launch="", identified=False, trusted=False,
               candidates=[])
CONTAINER = dict(unit="", unit_path="", unit_user="", unit_state="", container=True)


def no_dns(host, *_a, **_k):
    raise socket.gaierror("no name lookup in tests")


class Host:
    """What the fake computer has; tests change the attributes and read .calls."""

    def __init__(self, tmp_path):
        self.file = tmp_path / "agent_config.yaml"
        shutil.copy(_EXAMPLE, self.file)
        self.cfg = SimpleNamespace(
            VLLM_ENABLED=True, VLLM_AUTODETECT=True, VLLM_API_URL="http://localhost:8000",
            VLLM_SYSTEMD_UNIT="vllm.service", VLLM_LORA_ENABLED=False, VLLM_BENCH_BIN="",
            AGENT_USER="ana", AGENT_ROLE="vllm_host", AGENT_INSTALL_DIR=str(tmp_path / "inst"),
            LLAMA_ENABLED=False, LMS_ENABLED=False, _auto_role=False, _loaded_from=str(self.file))
        self.det = det()
        self.detect_calls: list = []
        self.units = {"my-vllm.service": ("active", DIRECT)}
        self.helper, self.baked = 3, ""
        self.runs: list = []
        self.ops: list = []
        self.op_result = {"ok": True, "error": None}
        self.sudo = SimpleNamespace(returncode=0, stdout="", stderr="")
        self.journal = SimpleNamespace(returncode=0, stdout="l1\n", stderr="")
        self.models: "list | None" = None
        self.key, self.key_reads = "", []
        self.clock = [1000.0]
        self.restarts = "0"
        self.waits: list = []
        self.got: list = []
        self.in_background = None

    def detect(self, port_hint=None, unit_hint="", **_kw):
        self.detect_calls.append((port_hint, unit_hint))
        return self.det

    def read_key(self, d):
        self.key_reads.append(d)
        return self.key

    def show(self, unit, force=False):
        active, cmd = self.units.get(unit, ("inactive", ""))
        known = unit in self.units
        return {"unit": unit, "unit_path": UNIT_BAKED + unit if known else "", "drop_ins": [],
                "unit_user": "ana" if known else "", "exec_start": cmd, "flags": [], "environment": {},
                "load_state": "loaded" if known else "not-found", "active_state": active,
                "systemctl_available": True}

    def run(self, argv, **_kw):
        if "NRestarts" in argv:
            return SimpleNamespace(returncode=0, stdout=f"{self.restarts}\n", stderr="")
        self.runs.append(list(argv))
        return self.journal if argv[0] == "journalctl" else self.sudo

    def op(self, wrapper, op, unit, timeout=30):
        self.ops.append((wrapper, op, unit))
        self.waits.append(timeout)
        return self.op_result

    def get(self, url, timeout=None, **kw):
        self.got.append((url, kw))
        if self.models is None:
            raise ConnectionError("refused")
        data = {"data": [{"id": m} for m in self.models]} if url.endswith("/v1/models") else {}
        return SimpleNamespace(ok=True, status_code=200, text="", json=lambda: data)


@pytest.fixture(scope="module")
def mods():
    llama, vllm, tools, restore = load()
    yield llama, vllm, tools
    restore()


@pytest.fixture
def vllm(mods):
    return mods[1]


@pytest.fixture
def host(mods, tmp_path, monkeypatch):
    llama, vllm, _tools = mods
    h = Host(tmp_path)
    ctx = SimpleNamespace(config=h.cfg, check_bearer=lambda *_: None, check_stream_auth=lambda *_: None)
    llama.set_context(ctx)
    vllm.set_context(ctx)
    for name, value in {"_detected": {}, "_last_det": {}, "_unstable_url": "", "_saved_keys": set(), "_redetect_last": None,
                        "_here_url": "", "_early_due": False, "_early_last": None, "_after_loss": False, "_answered": False, "_recheck_since": None, "_recheck_first": 0.0, "_permission_lost": False, "_pass_since": 0.0, "_losses": 0, "_pass_losses": 0, "_refused_since": None,
                        "_auto_enabled": False, "_api_ok": None, "_served_model": "",
                        "_found_key": None, "_adopted": None, "_silent_seen": ("", 0.0), "_actions": 0, "_start_seen": ("", 0, False), "_refused_key": None, "_needs_key": None,
                        "_seen_keys": deque(maxlen=16)}.items():
        monkeypatch.setattr(vllm, name, value, raising=False)
    h.in_background = vllm._in_background
    monkeypatch.setattr(vllm, "_in_background", lambda run: run())
    monkeypatch.setattr(vllm, "_detect_module", lambda: SimpleNamespace(detect=h.detect, read_key=h.read_key))
    monkeypatch.setattr(vllm, "_get_session", lambda: SimpleNamespace(get=h.get, post=h.get))
    monkeypatch.setattr(llama, "_unit_show", h.show)
    monkeypatch.setattr(llama, "reconcile_now", lambda: None)
    monkeypatch.setattr(vllm._shared, "wrapper_version", lambda w: h.helper)
    monkeypatch.setattr(vllm._shared, "wrapper_baked_unit_path", lambda w: UNIT_BAKED + h.baked if h.baked else "")
    monkeypatch.setattr(vllm._shared, "svcconfig_op", h.op)
    monkeypatch.setattr(vllm.subprocess, "run", h.run)
    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    monkeypatch.setattr(vllm.time, "monotonic", lambda: h.clock[0])
    return h
