"""detect_vllm: process, unit and container detection driven by fake /proc trees."""
from __future__ import annotations

import contextlib
import http.server
import importlib.util
import io
import ipaddress
import json
import os
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

_INSTALL = Path(__file__).resolve().parent.parent / "install"
_spec = importlib.util.spec_from_file_location("detect_vllm", _INSTALL / "detect_vllm.py")
dv = importlib.util.module_from_spec(_spec)
sys.modules["detect_vllm"] = dv
_spec.loader.exec_module(dv)

VLLM = "/opt/venv/bin/vllm"
PY = "/opt/venv/bin/python3"
SESSION = "0::/user.slice/user-1000.slice/session-3.scope\n"
DOCKER = "0::/system.slice/docker-0123abc.scope\n"


def _svc(name):
    return f"0::/system.slice/{name}\n"


def _proc(root, pid, args, cgroup=SESSION, environ=None, uid=0, ppid=1):
    d = Path(root) / str(pid)
    d.mkdir(parents=True)
    (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in args) + b"\0")
    (d / "cgroup").write_text(cgroup)
    (d / "status").write_text(f"Name:\tx\nPPid:\t{ppid}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
    if dv._CONTAINER_RE.search(cgroup):
        _ip_table(root, pid, "127.0.0.1", "172.17.0.2")
    if environ:
        (d / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in environ.items()) + b"\0")


def _unit(cmd, state="active", user="ai", env="", env_files="", load="loaded"):
    return {"ExecStart": f"{{ path={cmd.split()[0]} ; argv[]={cmd} ; ignore_errors=no ; start_time=[n/a] }}",
            "User": user, "ActiveState": state, "LoadState": load, "Environment": env,
            "EnvironmentFiles": env_files, "FragmentPath": "/etc/systemd/system/x.service"}


def _run(units=None, calls=None):
    """Fake systemctl; list-unit-files names every unit, show prints one block per named unit."""
    units = units or {}

    def run(cmd, **kw):
        if calls is not None:
            calls.append(cmd)
        out = ""
        if cmd[1] == "list-unit-files":
            out = "tmpl@.service static -\n" + "".join(f"{n} enabled enabled\n" for n in units)
        elif cmd[1] == "show":
            blocks = []
            for name in [a for a in cmd[2:] if a.endswith(".service")]:
                props = units.get(name, {"LoadState": "not-found", "ActiveState": "inactive"})
                blocks.append("\n".join(f"{k}={v}" for k, v in dict(props, Id=name).items()))
            out = "\n\n".join(blocks) + "\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
    return run


def _detect(root, *args, units=None, answers=None, **kw):
    answers = answers or {}
    return dv.detect(*args, proc_root=str(root), run=_run(units), probe=lambda p, **_: answers.get(p, ""), **kw)


def test_vllm_serve_on_8000(tmp_path):
    _proc(tmp_path, 100, [PY, VLLM, "serve", "org/m"], _svc("vllm.service"))
    d = _detect(tmp_path, units={"vllm.service": _unit(f"{VLLM} serve org/m")}, answers={8000: "open"})
    assert (d.found, d.running, d.pid, d.port, d.model) == (True, True, 100, 8000, "org/m")
    assert (d.unit, d.unit_user, d.unit_state, d.launch) == ("vllm.service", "ai", "active", "direct")
    assert d.unit_path == "/etc/systemd/system/x.service"
    assert d.api_url == "http://127.0.0.1:8000"
    assert (d.container, d.needs_key, d.candidates) == (False, False, [100])


@pytest.mark.parametrize("form", [["--port", "8001"], ["--port=8001"]])
def test_port_forms(tmp_path, form):
    _proc(tmp_path, 100, [VLLM, "serve", "org/m", *form])
    d = _detect(tmp_path)
    assert (d.running, d.port, d.api_url) == (True, 8001, "http://127.0.0.1:8001")


@pytest.mark.parametrize("args,model", [
    (["org/m"], "org/m"),
    (["--model", "org/m"], "org/m"),
    (["--model=org/m", "--lora-modules", "a=b"], "org/m"),
    (["--port", "8001", "org/m"], "org/m"),
    (["--enable-auto-tool-choice", "org/m"], "org/m"),
    (["--port", "8001"], ""),
    (["--tokenizer", "org/tok"], ""),
])
def test_model_flag_and_positional(args, model):
    assert dv.launch_settings([VLLM, "serve", *args], {})["model"] == model


_SEVERAL = ["--api-key", "--served-model-name", "--lora-modules", "--logits-processors", "--ignore-patterns",
            "--collect-detailed-traces", "--cudagraph-capture-sizes", "--allowed-media-domains",
            "--masked-token-ids", "--numa-bind-nodes", "--numa-bind-cpus", "--device-ids", "--cpu-offload-params",
            "--offload-params", "--lora-target-modules", "--kv-cache-dtype-skip-layers"]


@pytest.mark.parametrize("flag", _SEVERAL)
def test_flags_with_several_values_take_every_word(flag):
    model = dv.launch_settings([VLLM, "serve", flag, "v1", "v2", "v3"], {})["model"]
    assert model == ("v1" if flag == "--served-model-name" else "")
    argv = [VLLM, "serve", f"{flag}=v1", "org/m"]
    assert dv.launch_settings(argv, {})["model"] == ("v1" if flag == "--served-model-name" else "org/m")


@pytest.mark.parametrize("args", [
    ["--middleware", "a.b", "org/m"], ["--middleware", "a.b", "--middleware", "c.d", "org/m"],
    ["--allowed-origins", '["*"]', "org/m"], ["--disable-access-log-for-endpoints", "/health", "org/m"],
    ["--api-key=k", "org/m"]])
def test_flags_with_one_value_leave_the_model(args):
    argv = [VLLM, "serve", *args]
    assert dv.launch_settings(argv, {})["model"] == "org/m"
    assert dv.find_key(argv, {}) == ("k" if args[0] == "--api-key=k" else "")


def test_served_model_name_wins():
    argv = [VLLM, "serve", "org/m", "--served-model-name", "short", "other"]
    assert dv.launch_settings(argv, {})["model"] == "short"
    assert dv.launch_settings([VLLM, "serve", "org/m", "--served_model_name=short"], {})["model"] == "short"


def test_config_file_and_host():
    s = dv.launch_settings([VLLM, "serve", "--config", "/etc/v.yaml", "--host", "0.0.0.0"], {})
    assert s == {"host": "0.0.0.0", "port": 8000, "model": "", "config_file": "/etc/v.yaml", "has_key": False}


def test_python_module_launch(tmp_path):
    argv = ["python3.12", "-m", "vllm.entrypoints.openai.api_server", "--model", "org/m", "--port", "8002"]
    _proc(tmp_path, 100, argv)
    d = _detect(tmp_path)
    assert (d.model, d.port, d.launch) == ("org/m", 8002, "direct")


def test_python_script_launch(tmp_path):
    _proc(tmp_path, 100, [PY, "-u", VLLM, "serve", "org/m"])
    d = _detect(tmp_path)
    assert (d.model, d.launch) == ("org/m", "wrapped")
    assert dv.is_direct_launch([PY, VLLM, "serve", "org/m"]) is True


@pytest.mark.parametrize("argv,direct", [
    ([VLLM], True),
    (["python3.12", "-m", "vllm"], True),
    (["python", "-m", "vllm.x"], True),
    (["python", "-m", "vllmish"], False),
    (["python", "-u", "-m", "vllm"], False),
    (["python", "vllm", "serve"], False),
    (["python3-dbg", VLLM], False),
    (["uv", "run", "vllm", "serve"], False),
    (["/opt/my venv/bin/vllm", "serve"], False),
    ([], False),
])
def test_is_direct_launch(argv, direct):
    assert dv.is_direct_launch(argv) is direct


@pytest.mark.parametrize("source", ["Environment", "EnvironmentFile"])
def test_env_expansion_stopped_unit(tmp_path, source):
    cmd = f"{VLLM} serve ${{MODEL}} --port ${{PORT}} $EXTRA"
    if source == "Environment":
        unit = _unit(cmd, "inactive", env='MODEL=org/m PORT=8007 "EXTRA=--host 0.0.0.0"')
    else:
        env = tmp_path / "vllm.env"
        env.write_text("# x\nMODEL=org/m\nPORT=8007\nEXTRA='--host 0.0.0.0'\n")
        unit = _unit(cmd, "inactive", env_files=f"{env} (ignore_errors=no)")
    d = _detect(tmp_path / "proc", units={"vllm.service": unit})
    assert (d.model, d.port, d.host, d.running) == ("org/m", 8007, "0.0.0.0", False)


def test_unreadable_env_leaves_settings_unknown(tmp_path):
    unit = _unit(f"{VLLM} serve ${{MODEL}} --port ${{PORT}}", "inactive")
    d = _detect(tmp_path, units={"vllm.service": unit})
    assert (d.found, d.model, d.port, d.api_url) == (True, "", None, "")


def test_stopped_unit_any_name(tmp_path):
    units = {"foo.service": _unit("/usr/bin/foo"),
             "bench.service": _unit(f"{VLLM} bench serve --model org/b", "inactive"),
             "inference.service": _unit(f"{VLLM} serve org/m --port 8001", "inactive")}
    d = _detect(tmp_path, units=units)
    assert (d.found, d.running, d.unit, d.unit_state) == (True, False, "inference.service", "inactive")
    assert (d.port, d.model, d.unit_user, d.pid, d.launch) == (8001, "org/m", "ai", None, "direct")


def test_configured_stopped_unit_checked_first(tmp_path):
    units = {"a.service": _unit(f"{VLLM} serve org/a", "inactive"),
             "b.service": _unit(f"{VLLM} serve org/b --port 8001", "inactive")}
    calls = []
    d = dv.detect(None, "b", proc_root=str(tmp_path), run=_run(units, calls), probe=lambda p: "")
    assert d.unit == "b.service" and len(calls) == 1
    assert _detect(tmp_path, 8001, units=units).unit == "b.service"
    assert _detect(tmp_path, units=units).unit == "a.service"


def _docker_proxy(root, pid, host, cont):
    _proc(root, pid, ["/usr/bin/docker-proxy", "-proto", "tcp", "-host-ip", "0.0.0.0", "-host-port", str(host),
                      "-container-ip", "172.17.0.2", "-container-port", str(cont)], _svc("docker.service"))


def test_container_published_port(tmp_path):
    _proc(tmp_path, 100, ["/usr/bin/python3", "/usr/local/bin/vllm", "serve", "--model", "org/m"], DOCKER)
    _docker_proxy(tmp_path, 50, 9000, 9000)
    _docker_proxy(tmp_path, 90, 8005, 8000)
    d = _detect(tmp_path, answers={8005: "open"})
    assert (d.port, d.container, d.unit, d.running) == (8005, True, "", True)
    assert _detect(tmp_path).port == 8005


@pytest.mark.parametrize("cgroup", [
    DOCKER, "0::/machine.slice/libpod-0123.scope/container\n", "12:cpu:/docker/0123abc\n",
    "0::/kubepods.slice/cri-containerd-0123.scope\n"])
def test_container_host_network(tmp_path, cgroup):
    _proc(tmp_path, 100, ["python3", "/usr/local/bin/vllm", "serve", "org/m", "--port", "8003"], cgroup)
    d = _detect(tmp_path)
    assert (d.port, d.container, d.unit) == (8003, True, "")


def test_container_without_docker_proxy_uses_saved_port_when_it_answers(tmp_path):
    _proc(tmp_path, 100, ["python3", "/usr/local/bin/vllm", "serve", "org/m"], DOCKER)
    assert _detect(tmp_path, 8005, answers={8005: "open"}).port == 8005
    assert _detect(tmp_path, 8005).port == 8000


def test_other_server_on_8000_is_not_vllm(tmp_path):
    _proc(tmp_path, 100, ["python3", "-m", "http.server", "8000"])
    _proc(tmp_path, 101, ["tail", "-f", "/var/log/vllm"])
    _proc(tmp_path, 102, [VLLM, "bench", "serve", "--model", "org/m"])
    d = _detect(tmp_path, units={"web.service": _unit("/usr/bin/web")}, answers={8000: "open"})
    assert d.found is False
    assert d == dv.Detection()


def test_wrapped_launch(tmp_path):
    units = {"v.service": _unit("/bin/bash -c exec vllm serve org/m --port 8001; echo done")}
    d = _detect(tmp_path / "none", units=units)
    assert (d.found, d.launch, d.model, d.port, d.unit) == (True, "wrapped", "org/m", 8001, "v.service")
    _proc(tmp_path, 100, [PY, VLLM, "serve", "org/m"], _svc("v.service"))
    d = _detect(tmp_path, units=units)
    assert (d.pid, d.unit, d.launch) == (100, "v.service", "wrapped")


def test_shell_script_unit_is_wrapped(tmp_path):
    _proc(tmp_path, 100, [PY, VLLM, "serve", "org/m"], _svc("v.service"))
    d = _detect(tmp_path, units={"v.service": dict(_unit("/opt/start.sh"), MainPID="100")})
    assert (d.unit, d.launch) == ("v.service", "wrapped")


def test_agent_unit_is_never_reported(tmp_path):
    _proc(tmp_path, 100, [PY, VLLM, "serve", "org/m"], _svc("llm-systems-agent.service"))
    d = _detect(tmp_path, units={"llm-systems-agent.service": _unit("/opt/agent/run")})
    assert (d.running, d.unit, d.unit_state) == (True, "", "")


def test_docker_run_unit_is_wrapped_container(tmp_path):
    cmd = ("/usr/bin/docker run --rm --name vllm -v /srv/vllm:/vllm -p 127.0.0.1:8005:8000 "
           "vllm/vllm-openai:latest --model org/m")
    d = _detect(tmp_path, units={"v.service": _unit(cmd, "inactive")})
    assert (d.found, d.running, d.container, d.launch) == (True, False, True, "wrapped")
    assert (d.unit, d.port, d.model) == ("v.service", 8005, "org/m")


def test_needs_key(tmp_path):
    _proc(tmp_path, 100, [VLLM, "serve", "org/m"])
    assert _detect(tmp_path, answers={8000: "key"}).needs_key is True
    assert _detect(tmp_path, answers={8000: "open"}).needs_key is False


@pytest.mark.parametrize("args", [["--api-key", "sk-abc"], ["--api-key=sk-abc"], ["--api-key", "k1", "sk-abc"],
                                  ["--api_key", "sk-abc"]])
@pytest.mark.parametrize("running", [True, False])
def test_key_never_in_output(tmp_path, capsys, monkeypatch, args, running):
    argv = [VLLM, "serve", "--port", "8001", *args]
    if running:
        _proc(tmp_path, 100, argv, _svc("vllm.service"), {"VLLM_API_KEY": "sk-abc"})
    det = _detect(tmp_path, units={"vllm.service": _unit(" ".join(argv), env="VLLM_API_KEY=sk-abc")})
    assert det.found and det.needs_key and "sk-abc" not in repr(det)
    monkeypatch.setattr(dv, "detect", lambda *a, **kw: det)
    for mode in ("--json", "--sh"):
        assert dv.main([mode]) == 0
        out = capsys.readouterr().out
        assert "8001" in out and "sk-abc" not in out


@pytest.mark.parametrize("args,want", [
    (["--api-key", "a", "--api-key", "b"], "b"), (["--api-key", "a", "--api-key=b"], "b"),
    (["--api-key=a", "--port", "1", "--api_key", "b", "c"], "b"), (["--api-key", "a", "--api-k", "b"], "b"),
    (["--api-ke=a", "--api_k=b", "--x"], "b"), (["--api-k", "b", "--api-key-x", "a"], "b")])
def test_the_last_api_key_flag_wins(args, want):
    assert dv.find_key([VLLM, "serve", "org/m", *args], {"VLLM_API_KEY": "env"}) == want


def test_find_key():
    assert dv.find_key([VLLM, "serve", "--api-key", "a"], {"VLLM_API_KEY": "b"}) == "a"
    assert dv.find_key([VLLM, "serve"], {"VLLM_API_KEY": "b"}) == "b"
    assert dv.find_key([VLLM, "serve", "--api-key", "${K}"], {}) == ""
    assert dv.find_key([VLLM, "serve", "org/m"], {}) == ""


def test_read_key(tmp_path):
    unit = _unit(f"{VLLM} serve org/m --api-key ${{K}}", env="K=from-unit")
    run = _run({"v.service": unit, "e.service": _unit(f"{VLLM} serve org/m", env="VLLM_API_KEY=unit-env")})
    _proc(tmp_path, 100, [VLLM, "serve", "org/m", "--api-key", "p$$q"])
    _proc(tmp_path, 101, [VLLM, "serve", "org/m"], environ={"VLLM_API_KEY": "proc-env"})
    _proc(tmp_path, 102, [VLLM, "serve", "org/m"])
    _proc(tmp_path, 103, ["other", "--api-key", "not-vllm"])

    def key(**kw):
        return dv.read_key(dv.Detection(found=True, **kw), proc_root=str(tmp_path), run=run)
    assert key(pid=100) == "p$$q"
    assert key(pid=101) == "proc-env"
    assert key(pid=102) == ""
    assert key(pid=102, unit="e.service") == "unit-env"
    assert key(pid=103) == ""
    assert key(unit="v.service") == "from-unit"
    assert key() == ""


def test_prefers_configured_unit_then_hint_port_then_pid(tmp_path):
    _proc(tmp_path, 100, [VLLM, "serve", "org/a", "--port", "8001"])
    _proc(tmp_path, 200, [VLLM, "serve", "org/b", "--port", "8002"], _svc("b.service"))
    _proc(tmp_path, 300, [VLLM, "serve", "org/c", "--port", "8003"], _svc("c.service"))
    units = {"b.service": _unit(f"{VLLM} serve"), "c.service": _unit(f"{VLLM} serve")}
    assert _detect(tmp_path, 8002, "c.service", units=units).pid == 300
    assert _detect(tmp_path, 8003, units=units).pid == 300
    assert _detect(tmp_path, 8001, units=units).pid == 200
    assert _detect(tmp_path, None, "c.service", units=units).pid == 300
    d = _detect(tmp_path, units=units)
    assert (d.pid, d.candidates) == (200, [100, 200, 300])


def test_renamed_main_process_uses_unit_command(tmp_path):
    _proc(tmp_path, 100, ["VLLM::APIServer"], _svc("v.service"))
    _proc(tmp_path, 101, ["VLLM::EngineCore"], _svc("v.service"))
    _proc(tmp_path, 50, ["VLLM::Other"])
    d = _detect(tmp_path, units={"v.service": _unit(f"{VLLM} serve org/m --port 8001")})
    assert (d.running, d.pid, d.unit, d.port, d.model) == (True, 100, "v.service", 8001, "org/m")
    assert d.candidates == [100]


def test_config_file_port_found_by_listening_socket(tmp_path):
    _proc(tmp_path, 100, [VLLM, "serve", "--config", "/etc/v.yaml"])
    (tmp_path / "100" / "fd").mkdir()
    (tmp_path / "100" / "fd" / "7").symlink_to("socket:[555]")
    (tmp_path / "net").mkdir()
    (tmp_path / "net" / "tcp").write_text(
        "header\n 0: 00000000:2329 00000000:0000 0A 0:0 0:0 0 0 0 555 1\n")
    assert _detect(tmp_path, answers={9001: "open", 8000: ""}).port == 9001


@pytest.mark.parametrize("host,url", [
    ("127.0.0.2", "http://127.0.0.2:8000"),
    ("0.0.0.0", "http://127.0.0.1:8000"),
    ("::", "http://127.0.0.1:8000"),
    ("::ffff:127.0.0.2", "http://127.0.0.2:8000"),
    ("192.0.2.5", "http://127.0.0.1:8000"),
    ("224.0.0.1", "http://127.0.0.1:8000"),
    ("evil.example", "http://127.0.0.1:8000"),
    ("evil.example/x?", "http://127.0.0.1:8000"),
])
def test_only_own_addresses_are_checked(tmp_path, host, url):
    _proc(tmp_path, 100, [VLLM, "serve", "org/m", "--host", host])
    asked = []

    def probe(port, address="127.0.0.1", **_):
        asked.append(f"http://{address}:{port}")
        return "open"
    d = dv.detect(proc_root=str(tmp_path), run=_run(), probe=probe)
    assert d.api_url == url and asked == [url]


def test_ipv6_host_in_brackets(tmp_path):
    _ip_table(tmp_path, "", "127.0.0.1")
    (tmp_path / "net" / "if_inet6").write_text("20010db8000000000000000000000005 02 40 00 80 eth0\n")
    _proc(tmp_path, 100, [VLLM, "serve", "org/m", "--host", "2001:db8::5"])
    assert _detect(tmp_path).api_url == "http://[2001:db8::5]:8000"


def test_systemctl_missing(tmp_path):
    def run(*a, **kw):
        raise FileNotFoundError("systemctl")
    assert dv.detect(None, "vllm.service", proc_root=str(tmp_path), run=run).found is False


@contextlib.contextmanager
def _serve(pages, address="127.0.0.1", ctx=None):
    """A local HTTP(S) server answering from a {path: (status, body)} dict; yields its port."""
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            status, body = pages.get(self.path, (404, ""))
            self.send_response(status)
            if status == 302:
                self.send_header("Location", body)
            self.end_headers()
            with contextlib.suppress(OSError):
                self.wfile.write(body.encode())

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer((address, 0), H)
    srv.handle_error = lambda *a: None
    if ctx:
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield srv.server_address[1]
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.fixture
def server():
    pages = {}
    with _serve(pages) as port:
        yield port, pages


@pytest.mark.parametrize("pages,want", [
    ({"/version": (200, '{"version": "0.9"}'), "/v1/models": (200, "{}")}, "open"),
    ({"/version": (200, '{"version": "0.9"}'), "/v1/models": (401, "")}, "key"),
    ({"/metrics": (200, "# HELP x\nvllm:num_requests_running 0\n"), "/v1/models": (403, "")}, "key"),
    ({"/v1/models": (200, "{}")}, ""),
    ({"/v1/models": (401, "")}, ""),
    ({"/version": (200, '{"version": 3}'), "/metrics": (200, "llamacpp:x 1\n"), "/v1/models": (200, "")}, ""),
    ({"/version": (302, "/other"), "/other": (200, '{"version": "0.9"}')}, ""),
])
def test_identify(server, pages, want):
    port, served = server
    served.update(pages)
    assert dv._identify(port) == want


# ---- which server wins ----

def _svc_units(**states):
    return {f"{n}.service": _unit(f"{VLLM} serve org/{n} --port 81{i:02}", state)
            for i, (n, state) in enumerate(states.items())}


def test_service_process_beats_everything(tmp_path):
    _proc(tmp_path, 10, [VLLM, "serve", "org/x"])
    _proc(tmp_path, 20, ["python3", VLLM, "serve", "org/c", "--port", "8001"], DOCKER)
    _proc(tmp_path, 30, [VLLM, "serve", "org/a", "--port", "8100"], _svc("a.service"))
    units = _svc_units(a="active", b="inactive")
    d = _detect(tmp_path, 8000, "b.service", units=units, answers={8000: "open", 8001: "open"})
    assert (d.pid, d.unit, d.candidates) == (30, "a.service", [10, 20, 30])


def test_stray_process_does_not_hide_configured_stopped_unit(tmp_path):
    _proc(tmp_path, 10, [VLLM, "serve", "org/x"])
    units = _svc_units(a="inactive", b="inactive")
    d = _detect(tmp_path, 8000, "b.service", units=units, answers={8000: "open"})
    assert (d.unit, d.running, d.unit_state, d.candidates) == ("b.service", False, "inactive", [10])


@pytest.mark.parametrize("answers", [{8001: "key"}, {}])
@pytest.mark.parametrize("state", ["inactive", "failed", "deactivating"])
def test_system_container_beats_a_configured_unit_that_is_not_running(tmp_path, state, answers):
    _proc(tmp_path, 20, ["python3", VLLM, "serve", "org/c", "--port", "8001"], DOCKER)
    d = _detect(tmp_path, None, "b.service", units=_svc_units(b=state), answers=answers)
    assert (d.pid, d.container, d.running, d.unit) == (20, True, True, "")


@pytest.mark.parametrize("state", ["active", "reloading", "activating"])
def test_configured_unit_that_is_up_beats_a_silent_container(tmp_path, state):
    _proc(tmp_path, 20, ["python3", VLLM, "serve", "org/c", "--port", "8001"], DOCKER)
    assert _detect(tmp_path, None, "b.service", units=_svc_units(b=state)).unit == "b.service"


def test_answering_process_beats_a_silent_container_without_a_configured_unit(tmp_path):
    _proc(tmp_path, 10, [VLLM, "serve", "org/x"])
    _proc(tmp_path, 20, ["python3", VLLM, "serve", "org/c", "--port", "8001"], DOCKER)
    assert _detect(tmp_path, None, "gone.service", answers={8000: "open"}).pid == 10
    assert _detect(tmp_path, None, "gone.service", units=_svc_units(b="inactive")).unit == "b.service"


def test_silent_container_beside_a_stopped_unit_keeps_its_published_port(tmp_path):
    _proc(tmp_path, 99, ["docker-proxy", "-host-ip", "0.0.0.0", "-host-port", "8005", "-container-ip",
                         "172.17.0.2", "-container-port", "8001"], _svc("docker.service"))
    _proc(tmp_path, 100, ["python3", VLLM, "serve", "org/c", "--port", "8001"], DOCKER)
    d = _detect(tmp_path, 8000, "b.service", units=_svc_units(b="inactive"))
    assert (d.pid, d.api_url, d.stable_url) == (100, "http://127.0.0.1:8005", True)


def test_identified_process_beats_other_stopped_unit(tmp_path):
    _proc(tmp_path, 10, [VLLM, "serve", "org/x"])
    units = _svc_units(b="inactive")
    assert _detect(tmp_path, units=units, answers={8000: "open"}).pid == 10
    assert _detect(tmp_path, units=units).unit == "b.service"
    assert _detect(tmp_path).pid == 10


@pytest.mark.parametrize("cgroup", [
    "0::/user.slice/user-1000.slice/user@1000.service/user.slice/libpod-0123.scope/container\n",
    "0::/user.slice/user-1000.slice/user@1000.service/app.slice/docker-0123.scope\n"])
def test_rootless_container_ranks_below_configured_unit(tmp_path, cgroup):
    _proc(tmp_path, 10, ["python3", VLLM, "serve", "org/x"], cgroup)
    units = _svc_units(b="inactive")
    assert _detect(tmp_path, None, "b.service", units=units, answers={8000: "open"}).unit == "b.service"
    d = _detect(tmp_path, units=units, answers={8000: "open"})
    assert (d.pid, d.container, d.unit) == (10, True, "")


def _sockets(root, pid, *ports, net=""):
    """Listening sockets held by pid, listed in the host's (or the given) net directory."""
    fd = root / str(pid) / "fd"
    fd.mkdir()
    net_dir = root / net / "net"
    net_dir.mkdir(exist_ok=True)
    rows = "header\n"
    for i, port in enumerate(ports):
        (fd / str(i)).symlink_to(f"socket:[{pid}{i}]")
        rows += f" 0: 00000000:{port:04X} 00000000:0000 0A 0:0 0:0 0 0 0 {pid}{i} 1\n"
    (net_dir / "tcp").write_text(rows)


def test_process_must_own_the_port_that_answers(tmp_path):
    _proc(tmp_path, 10, [VLLM, "serve", "org/x"])
    units = _svc_units(b="inactive")
    _sockets(tmp_path, 10, 9001)
    assert _detect(tmp_path, units=units, answers={8000: "open"}).unit == "b.service"
    d = _detect(tmp_path, units=units, answers={8000: "open", 9001: "key"})
    assert (d.pid, d.port, d.needs_key) == (10, 9001, True)


def test_rootless_container_must_own_its_port_in_its_own_network(tmp_path):
    cgroup = "0::/user.slice/user-1000.slice/libpod-0123.scope/container\n"
    _proc(tmp_path, 10, ["python3", VLLM, "serve", "org/x"], cgroup)
    _proc(tmp_path, 11, ["python3", VLLM, "serve", "org/y", "--port", "8001"], cgroup)
    _sockets(tmp_path, 10, net="10")
    _sockets(tmp_path, 11, 8001, net="11")
    units = _svc_units(b="inactive")
    assert _detect(tmp_path, units=units, answers={8000: "open"}).unit == "b.service"
    assert _detect(tmp_path, units=units, answers={8001: "open"}).pid == 11


# ---- who holds the port ----

def _table(root, *rows, net=""):
    """The kernel's listen table: rows of (port, uid) or (port, uid, address)."""
    (root / net / "net").mkdir(parents=True, exist_ok=True)
    text = {4: "header\n", 6: "header\n"}
    for i, (port, uid, *rest) in enumerate(rows):
        ip = ipaddress.ip_address(rest[0] if rest else "0.0.0.0")
        raw = b"".join(ip.packed[n:n + 4][::-1] for n in range(0, len(ip.packed), 4)).hex().upper()
        text[ip.version] += f" {i}: {raw}:{port:04X} 0:0000 0A 0:0 0:0 0 {uid} 0 {9000 + i} 1\n"
    (root / net / "net" / "tcp").write_text(text[4])
    (root / net / "net" / "tcp6").write_text(text[6])


@pytest.mark.parametrize("rows,port,needs_key", [
    ([(8000, 1000)], None, False),
    ([(8000, 1000, "::")], None, False),
    ([(8000, 1000, "127.0.0.1"), (8000, 1001)], None, False),
    ([(8000, 1001)], 8000, True),
    ([(8000, 0, "::")], 8000, True),
    ([(8000, 1001), (8000, 1000, "::")], 8000, True),
    ([(8000, 1001, "::ffff:127.0.0.1")], 8000, True),
    ([(8000, 1001), (8000, 1000, "192.0.2.9")], 8000, True),
    ([(22, 0)], 8000, False),
])
def test_service_port_must_be_held_by_root_or_its_user(tmp_path, rows, port, needs_key):
    _proc(tmp_path, 100, [VLLM, "serve", "org/m"], _svc("v.service"), uid=1001)
    _table(tmp_path, *rows)
    d = _detect(tmp_path, units={"v.service": _unit(f"{VLLM} serve org/m")}, answers={8000: "key"})
    assert (d.unit, d.running, d.port, d.needs_key) == ("v.service", True, port, needs_key)
    assert d.api_url == (f"http://127.0.0.1:{port}" if port else "")


def test_child_process_may_hold_the_port(tmp_path):
    _proc(tmp_path, 100, [VLLM, "serve", "org/m"], uid=1001)
    (tmp_path / "100" / "fd").mkdir()
    _table(tmp_path, (8000, 1001))
    units = _svc_units(b="inactive")
    assert _detect(tmp_path, units=units, answers={8000: "open"}).pid == 100


def test_process_port_held_by_another_user_is_not_its_own(tmp_path):
    _proc(tmp_path, 100, [VLLM, "serve", "org/m"], uid=1001)
    _table(tmp_path, (8000, 1002))
    assert _detect(tmp_path, units=_svc_units(b="inactive"), answers={8000: "open"}).unit == "b.service"
    d = _detect(tmp_path, answers={8000: "open"})
    assert (d.pid, d.port, d.api_url) == (100, None, "")


@pytest.mark.parametrize("state", ["active", "inactive"])
@pytest.mark.parametrize("user,uid,port", [("1001", 1000, None), ("1001", 1001, 8000), ("", 1000, None),
                                           ("", 0, 8000), ("no-such-user-x", 1000, None)])
def test_unit_without_process_checks_the_port_holder(tmp_path, state, user, uid, port):
    _table(tmp_path, (8000, uid))
    d = _detect(tmp_path, units={"v.service": _unit(f"{VLLM} serve org/m", state, user=user)},
                answers={8000: "key"})
    assert (d.found, d.port, bool(d.api_url)) == (True, port, port is not None)
    assert d.needs_key is (state == "active" and port is not None)


HOST_IPS = ("127.0.0.1", "192.0.2.10", "172.17.0.1")


@pytest.mark.parametrize("rows,port", [
    ([(8000, 1000)], None), ([(22, 0)], None), ([(8000, 2000)], None), ([(8000, 0)], 8000)])
def test_container_on_its_own_network(tmp_path, rows, port):
    _proc(tmp_path, 100, ["python3", VLLM, "serve", "org/m"], DOCKER, uid=2000)
    _ip_table(tmp_path, 100, "127.0.0.1", "172.17.0.2")
    _ip_table(tmp_path, "", *HOST_IPS)
    _table(tmp_path, *rows)
    d = _detect(tmp_path, 8000, answers={8000: "open"})
    assert (d.found, d.container, d.port, bool(d.api_url)) == (True, True, port, port is not None)


@pytest.mark.parametrize("uid,port", [(2000, 8000), (0, 8000), (1000, None)])
def test_container_sharing_the_host_network(tmp_path, uid, port):
    _proc(tmp_path, 100, ["python3", VLLM, "serve", "org/m"], DOCKER, uid=2000)
    _ip_table(tmp_path, 100, *HOST_IPS)
    _ip_table(tmp_path, "", *HOST_IPS)
    _table(tmp_path, (8000, uid))
    assert _detect(tmp_path, answers={8000: "open"}).port == port


@pytest.mark.parametrize("uid,port", [(1000, 8000), (1001, None)])
def test_rootless_container_port_held_by_its_owner(tmp_path, uid, port):
    cgroup = "0::/user.slice/user-1000.slice/user@1000.service/user.slice/libpod-0123.scope\n"
    _proc(tmp_path, 100, ["python3", VLLM, "serve", "org/m"], cgroup, uid=100999)
    _ip_table(tmp_path, 100, "10.88.0.2")
    _ip_table(tmp_path, "", *HOST_IPS)
    _table(tmp_path, (8000, uid))
    assert _detect(tmp_path, answers={8000: "open"}).port == port


def test_port_of_another_container_is_never_reported(tmp_path):
    _proc(tmp_path, 99, ["docker-proxy", "-host-ip", "0.0.0.0", "-host-port", "8000", "-container-ip",
                         "172.17.0.3", "-container-port", "8000"], _svc("docker.service"))
    _proc(tmp_path, 100, ["python3", VLLM, "serve", "org/m"], DOCKER)
    _ip_table(tmp_path, 100, "172.17.0.2")
    d = _detect(tmp_path, 8000, answers={8000: "open"})
    assert (d.found, d.container, d.port, d.api_url) == (True, True, None, "")


def _routes(root, *rows, v6=()):
    """IPv4 routes of (network, gateway) and IPv6 routes of (network, gateway)."""
    def word(ip):
        return ipaddress.ip_address(ip).packed[::-1].hex().upper()
    text = "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\tMTU\tWindow\tIRTT\n"
    for net, gateway in rows:
        net = ipaddress.ip_network(net)
        flags = "0003" if gateway else "0001"
        text += (f"br0\t{word(net.network_address)}\t{word(gateway or '0.0.0.0')}\t{flags}\t0\t0\t0\t"
                 f"{word(net.netmask)}\t0\t0\t0\n")
    (root / "net" / "route").write_text(text)
    text = ""
    for net, gateway in v6:
        net = ipaddress.ip_network(net)
        hop = ipaddress.ip_address(gateway or "::").packed.hex()
        text += f"{net.network_address.packed.hex()} {net.prefixlen:02x} {'0' * 32} 00 {hop} 0 1 0 00000001 br0\n"
    (root / "net" / "ipv6_route").write_text(text)


def _isolated(root, *ips, cgroup=DOCKER, listeners=((22, 0),)):
    _proc(root, 100, ["python3", VLLM, "serve", "org/m"], cgroup)
    _ip_table(root, 100, "127.0.0.1", *(ips or ("172.17.0.2",)))
    _ip_table(root, "", *HOST_IPS)
    _table(root, *listeners)


def _ask_at(root, answers, hint=None, units=None):
    """detect() with a probe that answers from {(address, port): answer}, and the list of what it asked."""
    asked = []

    def probe(port, address="127.0.0.1", **_):
        asked.append((address, port))
        return answers.get((address, port), "")
    return dv.detect(hint, proc_root=str(root), run=_run(units), probe=probe), asked


BRIDGE = ("172.17.0.0/16", "")


@pytest.mark.parametrize("routes,found", [
    ([("0.0.0.0/0", "192.0.2.1"), BRIDGE], True),
    ([("0.0.0.0/0", "192.0.2.1")], False),
    ([("0.0.0.0/0", "")], False),
    ([("172.17.0.0/16", "192.0.2.1")], False),
    ([BRIDGE, ("172.17.0.0/24", "192.0.2.1")], False),
    ([("172.18.0.0/16", "")], False),
])
def test_container_reached_at_its_own_address(tmp_path, routes, found):
    _isolated(tmp_path)
    _routes(tmp_path, *routes)
    d, asked = _ask_at(tmp_path, {("172.17.0.2", 8000): "key"})
    assert (d.found, d.container, d.port) == (True, True, 8000 if found else None)
    assert (d.api_url, d.needs_key) == ("http://172.17.0.2:8000" if found else "", found)
    assert (("172.17.0.2", 8000) in asked) is found


def test_container_address_must_identify(tmp_path):
    _isolated(tmp_path)
    _routes(tmp_path, BRIDGE)
    d, asked = _ask_at(tmp_path, {})
    assert (d.port, d.api_url, asked) == (None, "", [("172.17.0.2", 8000)])


def test_container_reached_at_its_ipv6_address(tmp_path):
    _isolated(tmp_path, "10.9.9.9")
    (tmp_path / "100" / "net" / "if_inet6").write_text(
        "fe800000000000000000000000000002 07 40 20 80 eth0\nfd000000000000000000000000000002 07 40 00 80 eth0\n")
    _routes(tmp_path, v6=[("fd00::/64", ""), ("fe80::/64", ""), ("::/0", "fd00::1")])
    d, asked = _ask_at(tmp_path, {("fd00::2", 8000): "open"})
    assert d.api_url == "http://[fd00::2]:8000" and asked == [("fd00::2", 8000)]


def test_rootless_container_address_is_not_tried(tmp_path):
    _isolated(tmp_path, cgroup="0::/user.slice/user-1000.slice/libpod-0123.scope\n")
    _routes(tmp_path, BRIDGE)
    d, asked = _ask_at(tmp_path, {("172.17.0.2", 8000): "open"})
    assert (d.port, asked) == (None, [])


def test_published_port_is_preferred_over_the_container_address(tmp_path):
    _isolated(tmp_path)
    _routes(tmp_path, BRIDGE)
    _proc(tmp_path, 99, ["docker-proxy", "-host-ip", "0.0.0.0", "-host-port", "8005", "-container-ip",
                         "172.17.0.2", "-container-port", "8000"], _svc("docker.service"))
    d, asked = _ask_at(tmp_path, {("172.17.0.2", 8000): "open"})
    assert (d.api_url, asked) == ("http://127.0.0.1:8005", [("127.0.0.1", 8005)])


def test_host_port_held_by_root_is_preferred_over_the_container_address(tmp_path):
    _isolated(tmp_path, listeners=[(8000, 0)])
    _routes(tmp_path, BRIDGE)
    both = {("172.17.0.2", 8000): "open", ("127.0.0.1", 8000): "open"}
    assert _ask_at(tmp_path, both)[0].api_url == "http://127.0.0.1:8000"


@pytest.mark.parametrize("host_ip,address", [
    ("192.0.2.10", "192.0.2.10"), ("127.0.0.2", "127.0.0.2"), ("0.0.0.0", "127.0.0.1"),
    ("::", "::1"), ("198.51.100.5", "127.0.0.1")])
@pytest.mark.parametrize("answer", ["open", ""])
def test_published_address_of_a_container(tmp_path, host_ip, address, answer):
    _isolated(tmp_path)
    _proc(tmp_path, 99, ["docker-proxy", "-host-ip", host_ip, "-host-port", "8005", "-container-ip",
                         "172.17.0.2", "-container-port", "8000"], _svc("docker.service"))
    d, asked = _ask_at(tmp_path, {(address, 8005): answer}, 8005)
    assert d.api_url == dv._api_url(address, 8005, False) and asked == [(address, 8005)]
    assert d.stable_url is True


@pytest.mark.parametrize("flag,address", [
    ("-p 192.0.2.10:8005:8000", "192.0.2.10"), ("-p192.0.2.10:8005:8000", "192.0.2.10"),
    ("--publish=0.0.0.0:8005:8000", "127.0.0.1"), ("-p 198.51.100.5:8005:8000", "127.0.0.1"),
    ("-p [2001:db8::5]:8005:8000", "[2001:db8::5]"), ("-p [::]:8005:8000", "[::1]"),
    ("-p 8005:8000", "127.0.0.1")])
@pytest.mark.parametrize("state", ["active", "inactive"])
def test_published_address_of_a_docker_run_unit(tmp_path, flag, address, state):
    _ip_table(tmp_path, "", *HOST_IPS)
    (tmp_path / "net" / "if_inet6").write_text("20010db8000000000000000000000005 02 40 00 80 eth0\n")
    unit = _unit(f"/usr/bin/docker run {flag} vllm/vllm-openai:latest --model org/m", state)
    d, asked = _ask_at(tmp_path, {}, units={"v.service": unit})
    assert d.api_url == f"http://{address}:8005"
    assert asked == ([(address.strip("[]"), 8005)] if state == "active" else [])


def test_container_address_is_not_a_stable_url(tmp_path):
    _isolated(tmp_path)
    _routes(tmp_path, BRIDGE)
    d, _asked = _ask_at(tmp_path, {("172.17.0.2", 8000): "open"})
    assert (d.api_url, d.stable_url) == ("http://172.17.0.2:8000", False)
    d, _asked = _ask_at(tmp_path, {})
    assert (d.found, d.api_url, d.stable_url) == (True, "", False)
    assert dv.Detection().stable_url is False


@pytest.mark.parametrize("host_ip", ["0.0.0.0", "127.0.0.2", "192.0.2.10"])
def test_other_urls_are_stable_and_printed(tmp_path, capsys, monkeypatch, host_ip):
    _isolated(tmp_path)
    _proc(tmp_path, 99, ["docker-proxy", "-host-ip", host_ip, "-host-port", "8005", "-container-ip",
                         "172.17.0.2", "-container-port", "8000"], _svc("docker.service"))
    published, _asked = _ask_at(tmp_path, {})
    units = {"v.service": _unit(f"{VLLM} serve org/m --host {host_ip}", "inactive")}
    (tmp_path / "none").mkdir()
    stopped = dv.detect(proc_root=str(tmp_path / "none"), run=_run(units), probe=lambda p, **_: "")
    for det in (published, stopped):
        assert det.api_url and det.stable_url is True
        with monkeypatch.context() as m:
            m.setattr(dv, "detect", lambda *a, _det=det, **kw: _det)
            dv.main(["--json"])
            assert json.loads(capsys.readouterr().out)["stable_url"] is True
            dv.main(["--sh"])
            assert "VLLM_DETECTED_STABLE_URL=true" in capsys.readouterr().out.splitlines()


def test_ipv6_and_ipv4_publish_uses_ipv4(tmp_path):
    _isolated(tmp_path)
    for pid, host_ip in ((98, "::"), (99, "0.0.0.0")):
        _proc(tmp_path, pid, ["docker-proxy", "-host-ip", host_ip, "-host-port", "8005", "-container-ip",
                              "172.17.0.2", "-container-port", "8000"], _svc("docker.service"))
    d, asked = _ask_at(tmp_path, {})
    assert (d.api_url, asked) == ("http://127.0.0.1:8005", [("127.0.0.1", 8005)])


ROOTLESS = "0::/user.slice/user-1000.slice/user@1000.service/user.slice/libpod-0123.scope\n"


@pytest.mark.parametrize("cgroup", [DOCKER, ROOTLESS])
@pytest.mark.parametrize("host,url", [("192.0.2.10", "http://192.0.2.10:8012"),
                                      ("0.0.0.0", "http://127.0.0.1:8012")])
def test_host_network_container_uses_its_host_address(tmp_path, cgroup, host, url):
    _proc(tmp_path, 100, ["python3", VLLM, "serve", "org/m", "--port", "8012", "--host", host], cgroup, uid=1000)
    _ip_table(tmp_path, 100, *HOST_IPS)
    _ip_table(tmp_path, "", *HOST_IPS)
    _table(tmp_path, (8012, 1000))
    d, asked = _ask_at(tmp_path, {})
    assert (d.api_url, d.stable_url, len(asked)) == (url, True, 1)


def test_docker_run_unit_on_the_host_network_uses_its_host_address(tmp_path):
    _ip_table(tmp_path, "", *HOST_IPS)
    unit = _unit("/usr/bin/docker run --network host vllm/vllm-openai:latest --model org/m --host 192.0.2.10",
                 "inactive")
    assert _ask_at(tmp_path, {}, units={"v.service": unit})[0].api_url == "http://192.0.2.10:8000"


def _rootless(root, pid=100, ip=None, host="0.0.0.0", listeners=()):
    """A rootless container in its own network; without ip it copies the host's addresses, as pasta does."""
    _proc(root, pid, ["python3", VLLM, "serve", f"org/{pid}", "--host", host], ROOTLESS, uid=1000, ppid=pid + 1)
    _ip_table(root, pid, *([ip] if ip else HOST_IPS))
    _table(root, (8000, 0), net=str(pid))
    _ip_table(root, "", *HOST_IPS)
    _table(root, *listeners)


def _pasta(root, pid, *maps, uid=1000, name="/usr/bin/pasta", netns="/run/user/1000/netns/netns-x"):
    args = [a for m in maps for a in ("-t", m)]
    _proc(root, pid, [name, "--config-net", *args, "-u", "none", "-T", "none", "--netns", netns], uid=uid)


def test_copied_addresses_are_not_the_host_network(tmp_path):
    _rootless(tmp_path, host="192.0.2.10")
    d, asked = _ask_at(tmp_path, {("192.0.2.10", 8000): "open"})
    assert (d.found, d.port, d.api_url, asked) == (True, None, "", [])


@pytest.mark.parametrize("maps,url", [
    (["8005-8005:8000-8000", "127.0.0.1/8006-8006:8000-8000"], "http://127.0.0.1:8005"),
    (["8005:8000"], "http://127.0.0.1:8005"),
    (["8000"], "http://127.0.0.1:8000"),
    (["9000-9010:7995-8005"], "http://127.0.0.1:9005"),
    (["22:22,8005:8000"], "http://127.0.0.1:8005"),
    (["192.0.2.10/8005-8005:8000-8000"], "http://192.0.2.10:8005"),
    (["192.0.2.10%ens18/8005:8000"], "http://192.0.2.10:8005"),
    (["::/8005-8005:8000-8000"], "http://[::1]:8005"),
    (["::/8005:8000", "8005:8000"], "http://127.0.0.1:8005"),
    (["none"], ""), (["9000-9010:7000-7010"], ""), (["9010-9000:8000-8010"], ""),
    (["99999:8000"], ""), (["²:8000"], ""), (["65530-65535:7990-8005"], ""),
])
@pytest.mark.parametrize("name", ["/usr/bin/pasta", "pasta.avx2"])
def test_pasta_port_mapping(tmp_path, maps, url, name):
    _rootless(tmp_path, listeners=[(p, 1000, ip) for p in (8005, 8000, 9005) for ip in ("0.0.0.0", "::")])
    _pasta(tmp_path, 90, *maps, name=name)
    if not url:
        _table(tmp_path, (22, 0))
    d, _asked = _ask_at(tmp_path, {})
    assert (d.found, d.container, d.api_url) == (True, True, url)


@pytest.mark.parametrize("form", [["--tcp-ports", "8005:8000"], ["--tcp-ports=8005:8000"], ["-t8005:8000"]])
def test_pasta_flag_forms(tmp_path, form):
    _rootless(tmp_path, listeners=[(8005, 1000)])
    _proc(tmp_path, 90, ["/usr/bin/pasta", *form], uid=1000)
    assert _ask_at(tmp_path, {})[0].port == 8005


@pytest.mark.parametrize("pasta_uid,listener_uid,name", [
    (1001, 1000, "/usr/bin/pasta"), (0, 1000, "/usr/bin/pasta"), (1000, 1001, "/usr/bin/pasta"),
    (1000, 1000, "/usr/bin/pasta2")])
def test_pasta_must_belong_to_the_container_user(tmp_path, pasta_uid, listener_uid, name):
    _rootless(tmp_path, listeners=[(8005, listener_uid)])
    _pasta(tmp_path, 90, "8005:8000", uid=pasta_uid, name=name)
    assert _ask_at(tmp_path, {("127.0.0.1", 8005): "open"})[0].port is None


def _netns(root, pid, netns):
    """Give pid a network namespace file that is also mounted at netns below its parent's root."""
    ns = root / str(pid) / "ns"
    ns.mkdir()
    (ns / "net").write_text("")
    path = root / str(pid + 1) / "root" / netns.lstrip("/")
    path.parent.mkdir(parents=True)
    os.link(ns / "net", path)


def test_two_pasta_containers_on_the_same_container_port(tmp_path):
    for pid, host in ((100, 8005), (200, 8006)):
        _rootless(tmp_path, pid, listeners=[(8005, 1000), (8006, 1000)])
        _pasta(tmp_path, pid + 50, f"{host}:8000", netns=f"/run/user/1000/netns/n{pid}")
    both = {("127.0.0.1", 8005): "open", ("127.0.0.1", 8006): "open"}
    d, asked = _ask_at(tmp_path, both, 8006)
    assert (d.port, d.pid, d.model, asked) == (8006, None, "", [("127.0.0.1", 8006)])
    for pid in (100, 200):
        _netns(tmp_path, pid, f"/run/user/1000/netns/n{pid}")
        other = tmp_path / str(pid + 1) / "root" / "run/user/1000/netns" / f"n{300 - pid}"
        other.write_text("another namespace")
    assert [_ask_at(tmp_path, both, hint)[0].pid for hint in (8005, 8006)] == [100, 200]
    assert _ask_at(tmp_path, both, 8006)[0].api_url == "http://127.0.0.1:8006"


def test_pasta_of_another_namespace_is_not_used(tmp_path):
    _rootless(tmp_path, listeners=[(8005, 1000)])
    _pasta(tmp_path, 90, "8005:8000", netns="/run/user/1000/netns/other")
    _netns(tmp_path, 100, "/run/user/1000/netns/mine")
    (tmp_path / "101/root/run/user/1000/netns/other").write_text("")
    assert _ask_at(tmp_path, {("127.0.0.1", 8005): "open"}, 8005)[0].port is None


def _rootlessport(root, pid, container, *inodes, uid=1000):
    """Podman's rootlessport: no arguments, in the container's network, holding host listeners."""
    _proc(root, pid, ["rootlessport"], uid=uid)
    (root / str(pid) / "net").mkdir()
    os.link(root / str(container) / "net" / "tcp", root / str(pid) / "net" / "tcp")
    if inodes:
        (root / str(pid) / "fd").mkdir()
    for i, inode in enumerate(inodes):
        (root / str(pid) / "fd" / str(i)).symlink_to(f"socket:[{inode}]")


def test_rootlessport_on_a_user_defined_network(tmp_path):
    _rootless(tmp_path, ip="10.89.0.2", listeners=[(8005, 1000, "::"), (8006, 1000), (8000, 1000)])
    _rootlessport(tmp_path, 90, 100, 9000)
    _rootlessport(tmp_path, 91, 100, 9001, uid=1001)
    d, asked = _ask_at(tmp_path, {})
    assert (d.found, d.container, d.port, d.api_url) == (True, True, None, "")
    assert asked == [("127.0.0.1", 8005), ("::1", 8005)]
    assert _ask_at(tmp_path, {("127.0.0.1", 8005): "key"})[0].api_url == "http://127.0.0.1:8005"
    assert _ask_at(tmp_path, {("::1", 8005): "open"})[0].api_url == "http://[::1]:8005"


def test_rootlessport_with_several_ports_needs_an_answer(tmp_path):
    _rootless(tmp_path, ip="10.89.0.2", listeners=[(8005, 1000), (8006, 1000)])
    _rootlessport(tmp_path, 90, 100, 9000, 9001)
    assert _ask_at(tmp_path, {})[0].port is None
    assert _ask_at(tmp_path, {("127.0.0.1", 8006): "key"})[0].port == 8006


@pytest.mark.parametrize("answer", ["", "other"])
@pytest.mark.parametrize("hint", [None, 3000])
def test_web_ui_published_from_the_same_pod(tmp_path, answer, hint):
    _rootless(tmp_path, ip="10.89.0.2", listeners=[(3000, 1000, "::")])
    _rootlessport(tmp_path, 90, 100, 9000)
    d, asked = _ask_at(tmp_path, {("127.0.0.1", 3000): answer, ("::1", 3000): answer}, hint)
    assert (d.found, d.container, d.port, d.api_url, d.stable_url) == (True, True, None, "", False)
    assert set(asked) == {("127.0.0.1", 3000), ("::1", 3000)}


@pytest.mark.parametrize("answers,port", [
    ({}, 8000), ({("127.0.0.1", 8000): "other"}, None), ({("::1", 8000): "other"}, None),
    ({("127.0.0.1", 8000): "other", ("127.0.0.1", 8005): "open"}, 8005)])
def test_rootlessport_with_the_same_port_number(tmp_path, answers, port):
    _rootless(tmp_path, ip="10.89.0.2", listeners=[(8000, 1000, "::"), (8005, 1000)])
    _rootlessport(tmp_path, 90, 100, 9000, 9001)
    d, _asked = _ask_at(tmp_path, answers)
    assert (d.found, d.port, d.stable_url) == (True, port, port is not None)


def _port_kind(root, kind):
    """A host where vLLM's port 8000 is linked to it in the given way; returns the units."""
    if kind in ("process", "service", "service without process"):
        if kind != "service without process":
            _proc(root, 100, [VLLM, "serve", "org/m"], _svc("v.service") if kind == "service" else SESSION)
        return {} if kind == "process" else {"v.service": _unit(f"{VLLM} serve org/m")}
    if kind in ("docker-proxy", "root listener"):
        _isolated(root, listeners=[(8000, 0)])
        if kind == "docker-proxy":
            _docker_proxy(root, 90, 8000, 8000)
        return {}
    if kind == "docker run unit":
        return {"v.service": _unit("/usr/bin/docker run -p 8000:8000 vllm/vllm-openai:latest --model org/m")}
    if kind == "host network":
        _proc(root, 100, ["python3", VLLM, "serve", "org/m"], ROOTLESS, uid=1000)
        _ip_table(root, 100, *HOST_IPS)
        _ip_table(root, "", *HOST_IPS)
        _table(root, (8000, 1000))
        return {}
    _rootless(root, ip="10.89.0.2" if kind == "rootlessport" else None, listeners=[(8000, 1000)])
    if kind == "rootlessport":
        _rootlessport(root, 90, 100, 9000)
    elif kind != "equal port":
        _pasta(root, 90, "8000:8000", netns="/run/user/1000/netns/n1")
    if kind == "exact pasta":
        _netns(root, 100, "/run/user/1000/netns/n1")
    return {}


_KNOWN = ["process", "service", "service without process", "docker-proxy", "docker run unit", "host network",
          "exact pasta"]
_GUESSED = ["rootlessport", "untied pasta", "equal port", "root listener"]


@pytest.mark.parametrize("answer", ["open", "key", "unclear", "other", ""])
@pytest.mark.parametrize("kind", _KNOWN + _GUESSED)
def test_answer_table(tmp_path, kind, answer):
    kept = answer in ("open", "key", "") or (answer == "unclear" and kind in _KNOWN)
    units = _port_kind(tmp_path, kind)
    d, asked = _ask_at(tmp_path, {("127.0.0.1", 8000): answer}, units=units)
    assert (d.found, d.model[:4], d.port, d.stable_url) == (True, "org/", 8000 if kept else None, kept)
    assert asked == [("127.0.0.1", 8000)]
    assert d.needs_key is (answer == "key")


@pytest.mark.parametrize("value", ["auto", "all"])
def test_tied_pasta_that_forwards_every_port(tmp_path, value):
    _rootless(tmp_path, listeners=[(8000, 1000), (8005, 1000)])
    _pasta(tmp_path, 90, value, netns="/run/user/1000/netns/n1")
    _netns(tmp_path, 100, "/run/user/1000/netns/n1")
    for answer in ("open", "unclear", ""):
        assert _ask_at(tmp_path, {("127.0.0.1", 8000): answer})[0].port == 8000
    _table(tmp_path, (22, 0))
    assert _ask_at(tmp_path, {})[0].port == 8000
    _table(tmp_path, (8000, 1001))
    assert _ask_at(tmp_path, {("127.0.0.1", 8000): "open"})[0].port is None


def test_pasta_that_forwards_every_port_does_not_block_others(tmp_path):
    _rootless(tmp_path, listeners=[(8005, 1000)])
    _pasta(tmp_path, 90, "8005:8000")
    _pasta(tmp_path, 91, "auto")
    assert _ask_at(tmp_path, {("127.0.0.1", 8005): "open"})[0].port == 8005
    _rootless(tmp_path / "b", ip="10.89.0.2", listeners=[(8005, 1000)])
    _rootlessport(tmp_path / "b", 90, 100)
    _pasta(tmp_path / "b", 91, "all")
    assert _ask_at(tmp_path / "b", {("127.0.0.1", 8005): "open"}, 8005)[0].port == 8005


def test_a_non_vllm_answer_beats_every_port_match(tmp_path):
    other = {("127.0.0.1", 8000): "other", ("127.0.0.1", 8005): "other"}
    _proc(tmp_path / "a", 100, [VLLM, "serve", "org/m"], _svc("v.service"))
    units = {"v.service": _unit(f"{VLLM} serve org/m --api-key k")}
    for root in (tmp_path / "a", tmp_path / "none"):
        d, asked = _ask_at(root, other, units=units)
        assert (d.unit, d.running, d.port, d.api_url, asked) == ("v.service", True, None, "", [("127.0.0.1", 8000)])
    _rootless(tmp_path / "p", listeners=[(8005, 1000)])
    _pasta(tmp_path / "p", 90, "8005:8000")
    assert _ask_at(tmp_path / "p", other)[0].port is None
    _proc(tmp_path / "d", 100, ["python3", VLLM, "serve", "org/m"], DOCKER)
    _docker_proxy(tmp_path / "d", 90, 8005, 8000)
    assert _ask_at(tmp_path / "d", other)[0].port is None


def test_loading_container_with_a_known_pasta_mapping(tmp_path):
    _rootless(tmp_path, listeners=[(8005, 1000)])
    _pasta(tmp_path, 90, "8005:8000", netns="/run/user/1000/netns/n1")
    _netns(tmp_path, 100, "/run/user/1000/netns/n1")
    (tmp_path / "100" / "fd").mkdir()
    assert _ask_at(tmp_path, {})[0].api_url == "http://127.0.0.1:8005"


def test_rootlessport_is_used_before_a_siblings_pasta(tmp_path):
    _rootless(tmp_path, ip="10.89.0.2", listeners=[(8006, 1000), (8005, 1000)])
    _rootlessport(tmp_path, 90, 100, 9000)
    _pasta(tmp_path, 91, "8005:8000")
    both = {("127.0.0.1", 8005): "open", ("127.0.0.1", 8006): "open"}
    for hint in (None, 8005, 8006):
        d, asked = _ask_at(tmp_path, both, hint)
        assert (d.port, asked) == (8006, [("127.0.0.1", 8006)])


def test_unreadable_rootlessport_never_takes_a_siblings_pasta(tmp_path):
    _rootless(tmp_path, ip="10.89.0.2", listeners=[(8005, 1000)])
    _rootlessport(tmp_path, 90, 100)
    _pasta(tmp_path, 91, "8005:8000")
    d, asked = _ask_at(tmp_path, {("127.0.0.1", 8005): "open"}, 8005)
    assert (d.found, d.port, asked) == (True, None, [])


@pytest.mark.parametrize("hint", [None, 8000])
def test_untied_guess_with_two_containers_is_ambiguous(tmp_path, hint):
    for pid in (100, 200):
        _rootless(tmp_path, pid, listeners=[(8005, 1000)])
    _pasta(tmp_path, 90, "8005:8000")
    _pasta(tmp_path, 91, "none")
    d, asked = _ask_at(tmp_path, {("127.0.0.1", 8005): "open"}, hint)
    assert (d.found, d.port, d.api_url, d.model, d.pid, asked) == (True, None, "", "", None, [])


def _crowded(root, *listeners, keys=("sk-a", "sk-b")):
    """Two containers of one user on container port 8000 whose rootlessport cannot be read."""
    for pid, ip, key in ((100, "10.89.0.2", keys[0]), (200, "10.89.0.3", keys[1])):
        _rootless(root, pid, ip=ip, listeners=listeners)
        cmdline = root / str(pid) / "cmdline"
        cmdline.write_bytes(cmdline.read_bytes() + b"--api-key\0" + key.encode() + b"\0--config\0/etc/v.yaml\0")
        _rootlessport(root, pid - 10, pid)


def _neutral(det):
    return (det.found, det.running, det.container, det.pid, det.model, det.config_file, det.host, det.unit,
            det.process_user, det.launch) == (True, True, True, None, "", "", "", "", "", "")


@pytest.mark.parametrize("answer,port", [("open", 8005), ("key", 8005), ("", None), ("unclear", None),
                                         ("other", None)])
def test_crowded_containers_use_the_saved_port_only_when_vllm_answers(tmp_path, answer, port):
    _crowded(tmp_path, (8005, 1000), (8000, 1000))
    d, asked = _ask_at(tmp_path, {("127.0.0.1", 8005): answer, ("127.0.0.1", 8000): "open"}, 8005)
    assert (d.port, asked, d.candidates) == (port, [("127.0.0.1", 8005)], [100, 200])
    assert _neutral(d) and d.needs_key is (answer == "key")
    assert dv.read_key(d, proc_root=str(tmp_path), run=_run()) == ""


def test_crowded_containers_without_a_saved_port(tmp_path):
    _crowded(tmp_path, (8000, 1000))
    d, asked = _ask_at(tmp_path, {("127.0.0.1", 8000): "open"})
    assert (d.port, d.api_url, d.needs_key, asked) == (None, "", False, []) and _neutral(d)
    assert dv.read_key(d, proc_root=str(tmp_path), run=_run()) == ""


def test_saved_port_of_crowded_containers_must_be_held_by_their_user(tmp_path):
    _crowded(tmp_path, (8005, 1001))
    assert _ask_at(tmp_path, {("127.0.0.1", 8005): "open"}, 8005)[0].port is None


def test_container_tied_to_the_saved_port_beats_a_crowded_one(tmp_path):
    for pid in (100, 200):
        _rootless(tmp_path, pid, listeners=[(8005, 1000)])
    _pasta(tmp_path, 90, "8005:8000", netns="/run/user/1000/netns/n2")
    _netns(tmp_path, 200, "/run/user/1000/netns/n2")
    d, _asked = _ask_at(tmp_path, {("127.0.0.1", 8005): "open"}, 8005)
    assert (d.port, d.pid, d.model) == (8005, 200, "org/200")


def test_guess_is_not_ambiguous_for_other_users_ports_or_workers(tmp_path):
    _rootless(tmp_path, listeners=[(8005, 1000)])
    _pasta(tmp_path, 90, "8005:8000")
    _proc(tmp_path, 150, ["python3", VLLM, "serve", "org/100"], ROOTLESS, uid=1000, ppid=100)
    os.link(tmp_path / "100" / "net" / "tcp", tmp_path / "150" / "net" / "tcp")
    _proc(tmp_path, 160, ["python3", VLLM, "serve", "org/x", "--port", "8001"], ROOTLESS, uid=1000)
    _table(tmp_path, (8001, 0), net="160")
    _proc(tmp_path, 170, ["python3", VLLM, "serve", "org/y"], ROOTLESS.replace("1000", "1001"), uid=1001)
    _table(tmp_path, (8000, 0), net="170")
    assert _ask_at(tmp_path, {("127.0.0.1", 8005): "open"})[0].port == 8005


@pytest.mark.parametrize("depth", [1, 2, 3])
def test_pasta_is_tied_through_an_init_process(tmp_path, depth):
    """vllm below depth-1 processes inside the container, then conmon outside it."""
    for pid, host in ((100, 8005), (200, 8006)):
        _rootless(tmp_path, pid, listeners=[(8005, 1000), (8006, 1000)])
        _pasta(tmp_path, pid + 50, f"{host}:8000", netns=f"/run/user/1000/netns/n{pid}")
        for step in range(1, depth + 1):
            parent = tmp_path / str(pid + step)
            _proc(tmp_path, pid + step, ["init" if step < depth else "conmon"], ppid=pid + step + 1)
            (parent / "net").mkdir()
            inside = tmp_path / str(pid) if step < depth else tmp_path
            os.link(inside / "net" / "tcp", parent / "net" / "tcp")
        (tmp_path / str(pid) / "ns").mkdir()
        (tmp_path / str(pid) / "ns" / "net").write_text("")
        mounts = parent / "root" / "run/user/1000/netns"
        mounts.mkdir(parents=True)
        os.link(tmp_path / str(pid) / "ns" / "net", mounts / f"n{pid}")
        (mounts / f"n{300 - pid}").write_text("another namespace")
    both = {("127.0.0.1", 8005): "open", ("127.0.0.1", 8006): "open"}
    assert [_ask_at(tmp_path, both, hint)[0].pid for hint in (8005, 8006)] == [100, 200]


@pytest.mark.parametrize("cgroup", [DOCKER, ROOTLESS])
def test_container_process_that_just_exited_is_skipped(tmp_path, cgroup):
    _proc(tmp_path, 100, ["python3", VLLM, "serve", "org/gone"], cgroup, uid=1000)
    shutil.rmtree(tmp_path / "100" / "net", ignore_errors=True)
    _table(tmp_path, (8000, 1000), (8005, 0))
    _docker_proxy(tmp_path, 90, 8005, 8000)
    answers = {("127.0.0.1", 8005): "open", ("127.0.0.1", 8000): "open"}
    d, asked = _ask_at(tmp_path, answers, 8005)
    assert (d.found, d.port, asked, d.candidates) == (False, None, [], [])
    _proc(tmp_path, 200, ["python3", VLLM, "serve", "org/live"], DOCKER)
    assert _ask_at(tmp_path, answers)[0].model == "org/live"


def test_container_without_addresses_gets_no_docker_proxy_port(tmp_path):
    _isolated(tmp_path)
    _ip_table(tmp_path, 100)
    _table(tmp_path, (22, 0), net="100")
    _proc(tmp_path, 99, ["docker-proxy", "-host-ip", "0.0.0.0", "-host-port", "8005", "-container-ip",
                         "172.17.0.3", "-container-port", "8000"], _svc("docker.service"))
    d, asked = _ask_at(tmp_path, {("127.0.0.1", 8005): "open"}, 8005)
    assert (d.found, d.port, asked) == (True, None, [])


def test_rootlessport_of_another_container(tmp_path):
    _rootless(tmp_path, ip="10.89.0.2")
    _rootless(tmp_path, 200, ip="10.89.0.3", listeners=[(8000, 1000)])
    _rootlessport(tmp_path, 90, 200, 9000)
    assert _ask_at(tmp_path, {("127.0.0.1", 8000): "open"}, 8000)[0].pid == 200


def test_unreadable_rootlessport_falls_back_to_the_port_holder(tmp_path):
    _rootless(tmp_path, ip="10.89.0.2", listeners=[(8000, 1000), (8005, 1000)])
    _rootlessport(tmp_path, 90, 100)
    assert _ask_at(tmp_path, {("127.0.0.1", 8000): "open"})[0].port == 8000
    assert _ask_at(tmp_path, {("127.0.0.1", 8005): "open"}, 8005)[0].port == 8005


def test_service_is_not_given_a_containers_port(tmp_path):
    _proc(tmp_path, 99, ["docker-proxy", "-host-ip", "0.0.0.0", "-host-port", "8000", "-container-ip",
                         "172.17.0.3", "-container-port", "8000"], _svc("docker.service"))
    _proc(tmp_path, 100, [VLLM, "serve", "org/m"], _svc("v.service"), uid=1001)
    _table(tmp_path, (8000, 0))
    units = {"v.service": _unit(f"{VLLM} serve org/m")}
    assert _detect(tmp_path, units=units, answers={8000: "open"}).port is None


def test_foreign_address_with_nonlocal_bind(tmp_path, monkeypatch):
    class AnyBind:
        def __init__(self, *a):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def bind(self, addr):
            pass
    monkeypatch.setattr(dv.socket, "socket", AnyBind)
    _ip_table(tmp_path, "", *HOST_IPS)
    for pid, host, url in ((100, "198.51.100.5", "http://127.0.0.1:8000"),
                           (200, "192.0.2.10", "http://192.0.2.10:8000"),
                           (300, "172.17.255.255", "http://127.0.0.1:8000")):
        _proc(tmp_path / "p", pid, [VLLM, "serve", "org/m", "--host", host])
        (tmp_path / str(pid)).symlink_to(tmp_path / "p" / str(pid))
        assert _detect(tmp_path).api_url == url
        (tmp_path / str(pid)).unlink()


def _crowd(root, count):
    for i in range(count):
        _proc(root, 100 + i, [VLLM, "serve", "org/x", "--port", str(9000 + i)], uid=1000)
        (root / str(100 + i) / "fd").mkdir()


def test_listen_table_is_read_once(tmp_path, monkeypatch):
    _crowd(tmp_path, 10)
    _table(tmp_path, (22, 0))
    real, reads = dv._read, []
    monkeypatch.setattr(dv, "_read", lambda path: reads.append(path) or real(path))
    lms = sys.modules["detect_lms"]
    monkeypatch.setattr(lms, "_read", lambda path: reads.append(path) or real(path))
    _detect(tmp_path)
    assert reads.count(str(tmp_path / "net" / "tcp")) == 1


def test_look_alikes_are_capped_and_come_last(tmp_path):
    _crowd(tmp_path, 100)
    _proc(tmp_path, 5000, ["python3", VLLM, "serve", "org/c", "--port", "8001"], DOCKER)
    asked = []

    def probe(port, **_):
        asked.append(port)
        return ""
    d = dv.detect(proc_root=str(tmp_path), run=_run(), probe=probe)
    assert asked[0] == 8001 and len(asked) <= 1 + dv._MAX_OTHERS and len(d.candidates) <= 1 + dv._MAX_OTHERS
    _proc(tmp_path, 6000, [VLLM, "serve", "org/s", "--port", "8002"], _svc("v.service"))
    asked.clear()
    d = dv.detect(proc_root=str(tmp_path), run=_run({"v.service": _unit(f"{VLLM} serve org/s")}), probe=probe)
    assert (d.pid, asked) == (6000, [8002])


def test_no_process_work_after_the_time_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(dv, "_PASS_SECONDS", 0)
    _crowd(tmp_path, 15)
    real, looked = dv._socket_inodes, []
    monkeypatch.setattr(dv, "_socket_inodes", lambda base: looked.append(base) or real(base))
    assert _detect(tmp_path).pid == 100
    assert len(looked) <= 1


def test_vllm_started_inside_another_service(tmp_path):
    _proc(tmp_path, 100, [PY, VLLM, "serve", "org/m"], _svc("jupyter.service"))
    units = {"jupyter.service": dict(_unit("/opt/jupyter/bin/jupyter lab"), MainPID="50"),
             "b.service": _unit(f"{VLLM} serve org/b", "inactive")}
    d = _detect(tmp_path, units=units, answers={8000: "open"})
    assert (d.pid, d.unit, d.unit_state, d.launch) == (100, "", "", "direct")
    assert _detect(tmp_path, None, "b.service", units=units, answers={8000: "open"}).unit == "b.service"


def test_script_service_with_the_configured_name(tmp_path):
    _proc(tmp_path, 100, [PY, VLLM, "serve", "org/m"], _svc("my.service"), ppid=60)
    units = {"my.service": dict(_unit("/opt/start.sh"), MainPID="50")}
    for hint in ("my.service", "my"):
        d = _detect(tmp_path, None, hint, units=units)
        assert (d.pid, d.unit, d.unit_state, d.launch) == (100, "my.service", "active", "wrapped")


def test_script_service_with_another_name(tmp_path):
    _proc(tmp_path, 100, [PY, VLLM, "serve", "org/m"], _svc("start.service"), ppid=50)
    units = {"start.service": dict(_unit("/opt/start.sh"), MainPID="50"),
             "b.service": _unit(f"{VLLM} serve org/b", "inactive")}
    d = _detect(tmp_path, None, "b.service", units=units)
    assert (d.pid, d.unit, d.launch, d.unit_user) == (100, "start.service", "wrapped", "ai")


def test_vllm_two_levels_below_a_service_has_no_unit(tmp_path):
    _proc(tmp_path, 60, ["/bin/bash"], _svc("jupyter.service"), ppid=50)
    _proc(tmp_path, 100, [PY, VLLM, "serve", "org/m"], _svc("jupyter.service"), ppid=60)
    units = {"jupyter.service": dict(_unit("/opt/jupyter lab"), MainPID="50")}
    d = _detect(tmp_path, None, "b.service", units=units, answers={8000: "open"})
    assert (d.pid, d.unit, d.launch) == (100, "", "direct")


def test_unit_without_a_main_process(tmp_path):
    _proc(tmp_path, 100, [PY, VLLM, "serve", "org/m"], _svc("x.service"), ppid=0)
    assert _detect(tmp_path, units={"x.service": dict(_unit("/opt/x"), MainPID="0")}).unit == ""


@pytest.mark.parametrize("hint", ["", "llm-systems-agent.service"])
def test_direct_child_of_the_agent_has_no_unit(tmp_path, hint):
    _proc(tmp_path, 100, [PY, VLLM, "serve", "org/m"], _svc("llm-systems-agent.service"), ppid=50)
    units = {"llm-systems-agent.service": dict(_unit("/opt/agent/run"), MainPID="50")}
    assert _detect(tmp_path, None, hint, units=units).unit == ""


def test_look_alikes_inside_a_service_cost_no_extra_calls(tmp_path, monkeypatch):
    for i in range(50):
        _proc(tmp_path, 100 + i, [VLLM, "serve", "org/m"], _svc("jupyter.service"))
    real, read = dv._environ, []
    monkeypatch.setattr(dv, "_environ", lambda root, pid: read.append(pid) or real(root, pid))
    calls = []
    units = {"jupyter.service": dict(_unit("/opt/jupyter lab"), MainPID="50")}
    d = dv.detect(proc_root=str(tmp_path), run=_run(units, calls), probe=lambda p, **_: "open")
    assert (d.pid, d.unit) == (100, "")
    assert len(calls) == 2 and len(read) == dv._MAX_OTHERS


def test_configured_unit_is_examined_first(tmp_path, monkeypatch):
    monkeypatch.setattr(dv, "_PASS_SECONDS", 0)
    units = _svc_units(a="active", b="active")
    _proc(tmp_path, 100, [VLLM, "serve", "org/a"], _svc("a.service"))
    _proc(tmp_path, 200, [VLLM, "serve", "org/b"], _svc("b.service"))
    assert _detect(tmp_path, None, "b.service", units=units).unit == "b.service"


# ---- whose server it is, and whether it answered ----

@pytest.mark.parametrize("cgroup,uid,trusted", [
    (_svc("v.service"), 1001, True), (DOCKER, 2000, True), (SESSION, 0, True), (SESSION, 1234, True),
    (SESSION, 1001, False), ("0::/user.slice/user-1234.slice/user@1234.service/user.slice/docker-01ab.scope\n", 101000, True),
    ("0::/user.slice/user-1001.slice/user@1001.service/user.slice/docker-01ab.scope\n", 101000, False),
    ("0::/user.slice/user-1001.slice/user@1001.service/app.slice/vllm.service\n", 1001, False),
    ("0::/system.slice/cron.service\n", 1001, False)])
@pytest.mark.parametrize("answer", ["open", "key", ""])
def test_owner_trust_and_answer(tmp_path, monkeypatch, cgroup, uid, trusted, answer):
    monkeypatch.setattr(dv.os, "geteuid", lambda: 1234)
    _proc(tmp_path, 100, [VLLM, "serve", "org/m"], cgroup, uid=uid)
    units = {"v.service": _unit(f"{VLLM} serve org/m")} if "v.service" in cgroup else {"cron.service": _unit("/usr/sbin/cron -f")}
    d = _detect(tmp_path, units=units, answers={8000: answer})
    assert (d.found, d.trusted, d.identified) == (True, trusted, bool(answer))


def _ci(user="ci"):
    return dict(_unit("/usr/bin/java -jar ci.war", user=user), MainPID="50")


@pytest.mark.parametrize("ppid,pid", [(50, 400), (1, 50)], ids=["child", "main process"])
@pytest.mark.parametrize("answers", [{8000: "key", 9999: "open"}, {8000: "key"}, {9999: "open"}, {}], ids=str)
def test_a_users_job_in_another_service(tmp_path, monkeypatch, ppid, pid, answers):
    monkeypatch.setattr(dv.os, "geteuid", lambda: 1234)
    _proc(tmp_path, pid, [VLLM, "serve", "org/x", "--port", "9999"], _svc("ci.service"), uid=1001, ppid=ppid)
    d = _detect(tmp_path, 8000, "vllm.service", units={"ci.service": _ci()}, answers=answers)
    assert (d.pid, d.port, d.unit, d.trusted) == (pid, 9999, "", False)
    _proc(tmp_path, 500, [VLLM, "serve", "org/m"], uid=1234)
    d = _detect(tmp_path, 8000, "vllm.service", units={"ci.service": _ci()}, answers=answers)
    if 8000 in answers or not answers:
        assert (d.pid, d.unit, d.trusted) == (500, "", True)


@pytest.mark.parametrize("given,trusted", [(True, True), (False, False)])
def test_a_service_known_by_its_name_only(tmp_path, monkeypatch, given, trusted):
    monkeypatch.setattr(dv.os, "geteuid", lambda: 1234)
    monkeypatch.setattr(dv, "_user_uid", lambda user: 1001)
    _proc(tmp_path, 400, [VLLM, "serve", "org/x", "--port", "9999"], _svc("ci.service"), uid=1001, ppid=50)
    d = _detect(tmp_path, 8000, "ci.service", units={"ci.service": _ci()}, unit_given=given)
    assert (d.unit, d.trusted) == ("ci.service", trusted)
    assert _detect(tmp_path, 8000, "vllm.service", units={"ci.service": _ci()}).trusted is False


def test_a_wrapped_start_command_is_trusted(tmp_path, monkeypatch):
    monkeypatch.setattr(dv.os, "geteuid", lambda: 1234)
    _proc(tmp_path, 100, [PY, VLLM, "serve", "org/m"], _svc("v.service"), uid=1001, ppid=60)
    d = _detect(tmp_path, None, "vllm.service", units={"v.service": _unit("/bin/bash -c exec vllm serve org/m; echo done")})
    assert (d.unit, d.launch, d.trusted) == ("v.service", "wrapped", True)


@pytest.mark.parametrize("answers,hint,pid", [
    ({8000: "open", 9999: "open"}, 8000, 500), ({8000: "open"}, 9999, 500), ({8000: "open", 9999: "open"}, 8005, 500),
    ({8000: "open", 9999: "open"}, 9999, 400), ({9999: "open"}, 8000, 400), ({}, 8000, 400)])
def test_an_answering_server_comes_before_a_service_that_only_started_one(tmp_path, monkeypatch, answers, hint, pid):
    monkeypatch.setattr(dv, "_user_uid", lambda user: 1001)
    _proc(tmp_path, 400, [VLLM, "serve", "org/x", "--port", "9999"], _svc("ci.service"), uid=1001, ppid=50)
    _proc(tmp_path, 500, [VLLM, "serve", "org/m"], uid=1234)
    d = _detect(tmp_path, hint, "vllm.service", units={"ci.service": _ci()}, answers=answers)
    assert (d.pid, d.unit) == (pid, "ci.service" if pid == 400 else "")


def test_a_program_started_as_root_by_another_user_is_not_trusted(tmp_path, monkeypatch):
    monkeypatch.setattr(dv.os, "geteuid", lambda: 1234)
    _proc(tmp_path, 100, [VLLM, "serve", "org/m"])
    (tmp_path / "100" / "status").write_text("Name:\tx\nPPid:\t1\nUid:\t1001\t0\t0\t0\n")
    assert _detect(tmp_path).trusted is False
    (tmp_path / "100" / "status").write_text("Name:\tx\n")
    assert _detect(tmp_path).trusted is False


@pytest.mark.parametrize("state,answer", [("inactive", ""), ("active", ""), ("active", "key")])
def test_a_service_seen_by_its_start_command_is_trusted(tmp_path, state, answer):
    d = _detect(tmp_path, units={"v.service": _unit(f"{VLLM} serve org/m", state)}, answers={8000: answer})
    assert (d.unit, d.trusted, d.identified) == ("v.service", True, bool(answer))


def test_owner_and_answer_are_printed(capsys, monkeypatch):
    for on in (True, False):
        monkeypatch.setattr(dv, "detect", lambda *a, _on=on, **kw: dv.Detection(found=True, identified=_on, trusted=_on))
        dv.main(["--sh"])
        out = capsys.readouterr().out.splitlines()
        want = "true" if on else "false"
        assert f"VLLM_DETECTED_IDENTIFIED={want}" in out and f"VLLM_DETECTED_TRUSTED={want}" in out


# ---- odd input ----

@pytest.mark.parametrize("text", ["²", "٣٤", "0", "65536", "99999999999999999999999", "-1", "80 ", ""])
def test_bad_ports_are_ignored(tmp_path, text):
    assert dv.launch_settings([VLLM, "serve", "org/m", "--port", text], {})["port"] is None
    _proc(tmp_path, 100, ["python3", VLLM, "serve", "org/m"], DOCKER)
    _proc(tmp_path, 90, ["docker-proxy", "-host-port", text, "-container-port", "8000"], _svc("docker.service"))
    _proc(tmp_path, 91, ["docker-proxy", "-host-port", "8005", "-container-port", "8000"], _svc("docker.service"))
    assert _detect(tmp_path).port == 8005
    unit = _unit(f"/usr/bin/docker run -p {text or 'x'}:8000 vllm/vllm-openai:latest", "inactive")
    assert _detect(tmp_path / "none", units={"v.service": unit}).port is None


@pytest.mark.parametrize("text", ["²", "0", "99999999999999999999999"])
def test_bad_cli_port_is_no_hint(monkeypatch, text):
    seen = []
    monkeypatch.setattr(dv, "detect", lambda port=None, unit="", **kw: seen.append(port) or dv.Detection())
    dv.main(["--port", text])
    assert seen == [None]


def test_one_bad_process_keeps_the_others(tmp_path, monkeypatch):
    (tmp_path / "²").mkdir(parents=True)
    _proc(tmp_path, 100, [VLLM, "serve", "org/bad"], "0::/bad\n")
    _proc(tmp_path, 200, [VLLM, "serve", "org/m"])
    real = dv._unit_from_cgroup

    def broken(text):
        if "bad" in text:
            raise ValueError("bad entry")
        return real(text)
    monkeypatch.setattr(dv, "_unit_from_cgroup", broken)
    d = _detect(tmp_path)
    assert (d.pid, d.model) == (200, "org/m")


def test_one_bad_probe_keeps_the_others(tmp_path):
    _proc(tmp_path, 100, [VLLM, "serve", "org/a", "--port", "8001"])
    _proc(tmp_path, 200, [VLLM, "serve", "org/m"])

    def probe(port, **_):
        if port == 8001:
            raise RuntimeError("probe")
        return "open"
    assert dv.detect(proc_root=str(tmp_path), run=_run(), probe=probe).pid == 200


def test_docker_proxy_only_from_root(tmp_path):
    _proc(tmp_path, 100, ["python3", VLLM, "serve", "org/m"], DOCKER)
    _proc(tmp_path, 90, ["docker-proxy", "-host-port", "6666", "-container-port", "8000"], uid=1000)
    assert _detect(tmp_path, answers={6666: "open"}).port == 8000


def _ip_table(root, pid, *ips):
    net = root / str(pid) / "net"
    net.mkdir(exist_ok=True)
    (net / "fib_trie").write_text("Local:\n  +-- 0.0.0.0/0 3 0 5\n" + "".join(
        f"        |-- {ip}\n           /32 host LOCAL\n" for ip in ips)
        + "        |-- 172.17.255.255\n           /32 link BROADCAST\n")


def test_two_containers_on_the_same_container_port(tmp_path):
    for pid, ip, host in ((100, "172.17.0.2", 8005), (200, "172.17.0.3", 8006)):
        _proc(tmp_path, pid, ["python3", VLLM, "serve", f"org/{pid}"], DOCKER)
        _ip_table(tmp_path, pid, "127.0.0.1", ip)
        _proc(tmp_path, pid - 1, ["docker-proxy", "-proto", "tcp", "-host-port", str(host), "-container-ip", ip,
                                  "-container-port", "8000"], _svc("docker.service"))
    answers = {8005: "open", 8006: "open"}
    assert (_detect(tmp_path, 8006, answers=answers).pid, _detect(tmp_path, 8006, answers=answers).port) == (200, 8006)
    assert (_detect(tmp_path, 8005, answers=answers).pid, _detect(tmp_path, answers=answers).port) == (100, 8005)
    assert _detect(tmp_path, answers={8006: "open"}).model == "org/200"


def test_unpublished_container_is_not_given_another_containers_port(tmp_path):
    for pid, ip in ((100, "172.17.0.2"), (200, "172.17.0.3")):
        _proc(tmp_path, pid, ["python3", VLLM, "serve", f"org/{pid}"], DOCKER)
        _ip_table(tmp_path, pid, ip)
    _proc(tmp_path, 199, ["docker-proxy", "-proto", "tcp", "-host-port", "8000", "-container-ip", "172.17.0.3",
                          "-container-port", "8000"], _svc("docker.service"))
    assert _detect(tmp_path, answers={8000: "open"}).pid == 200
    assert _detect(tmp_path, 8000, answers={8000: "open"}).pid == 200


def test_container_ipv6_address_matches_docker_proxy(tmp_path):
    _proc(tmp_path, 100, ["python3", VLLM, "serve", "org/m"], DOCKER)
    _ip_table(tmp_path, 100)
    (tmp_path / "100" / "net" / "if_inet6").write_text("fd000000000000000000000000000002 07 40 00 80 eth0\n")
    for pid, host, ip in ((98, 8007, "fd00::3"), (99, 8008, "fd00::2")):
        _proc(tmp_path, pid, ["docker-proxy", "-host-port", str(host), "-container-ip", ip, "-container-port", "8000"])
    assert _detect(tmp_path).port == 8008


@pytest.mark.parametrize("args,model", [
    (["--api-key=k1", "org/m"], "org/m"),
    (["--allowed-origins=x", "org/m"], "org/m"),
    (["--tokenizer=org/tok", "org/m"], "org/m"),
    (["--api-key", "k1", "k2"], ""),
])
def test_equals_form_keeps_next_positional(args, model):
    assert dv.launch_settings([VLLM, "serve", *args], {})["model"] == model


@pytest.mark.parametrize("args", [["--api-k", "sk"], ["--api-ke=sk"], ["--api_k", "sk"]])
def test_api_key_abbreviations(args):
    assert dv.find_key([VLLM, "serve", "org/m", *args], {}) == "sk"
    s = dv.launch_settings([VLLM, "serve", *args, "--port", "8001"], {})
    assert s["has_key"] is True and "sk" not in s["model"]


def test_api_server_count_is_not_a_key():
    assert dv.find_key([VLLM, "serve", "org/m", "--api-server-count", "2"], {}) == ""


def test_new_api_server_module():
    argv = ["python3", "-m", "vllm.entrypoints.launchers.api_server.entry", "--model", "org/m"]
    assert dv._server_args(argv) == ["--model", "org/m"]


@pytest.mark.parametrize("flag,port", [
    ("-p8005:8000", 8005), ("-p=8005:8000", 8005), ("-p127.0.0.1:8005:8000/tcp", 8005),
    ("--publish=8005:8000", 8005), ("-p 8005:8000", 8005), ("-p 8005:8000/udp", None), ("-p9000:9000", None),
    ("--rm", None), ("-p 8000", None), ("--network bridge", None),
    ("--network host", 8000), ("--network=host", 8000), ("--net=host", 8000), ("--net host", 8000)])
def test_docker_publish_forms(tmp_path, flag, port):
    unit = _unit(f"/usr/bin/docker run {flag} vllm/vllm-openai:latest --model org/m", "inactive")
    d = _detect(tmp_path, units={"v.service": unit})
    assert (d.found, d.container, d.port, bool(d.api_url)) == (True, True, port, port is not None)


# ---- same rule as the root helper ----

_HELPER_CASES = [
    ([VLLM, "serve", "org/m"], True),
    ([VLLM], True),
    (["/usr/bin/python3.12", "-m", "vllm"], True),
    (["/usr/bin/python3", "-m", "vllm.entrypoints.openai.api_server"], True),
    (["/usr/bin/python", "-m", "vllmish"], False),
    (["/usr/bin/python", "-u", "-m", "vllm"], False),
    (["/usr/bin/python", "vllm", "serve"], False),
    (["/usr/bin/python", VLLM, "serve"], True),
    (["/usr/bin/python", "/opt/my dir/vllm", "serve"], False),
    (["/usr/bin/python", '"/opt/vllm"', "serve"], False),
    (["/usr/bin/python", '"-m"', "vllm", "serve"], False),
    (["/usr/bin/python3-dbg", VLLM], False),
    (["/usr/bin/uv", "run", "vllm", "serve"], False),
    (["/bin/bash", "-c", "exec vllm serve org/m"], False),
    (["/opt/my venv/bin/vllm", "serve"], False),
]


def _exec_line(argv):
    return f"{{ path={argv[0]} ; argv[]={' '.join(argv)} ; ignore_errors=no ; start_time=[n/a] }}"


def _helper_accepts(exec_text):
    """The verdict of the root helper's own _validate_unit, run through bash with a fake systemctl."""
    text = (_INSTALL / "llm-svcconfig-apply.sh.tmpl").read_text()
    func = re.search(r"^_validate_unit\(\) \{\n.*?^\}$", text, re.M | re.S).group(0)
    script = ('_die() { exit 9; }\nfake() { if [[ "$*" == *LoadState* ]]; then echo loaded; '
              'else printf "%s\\n" "$EXEC_TEXT"; fi; }\nSYSTEMCTL=fake\n'
              + func + "\n_validate_unit x.service start\n")
    res = subprocess.run(["bash", "-c", script], env={"EXEC_TEXT": exec_text, "PATH": "/usr/bin:/bin"},
                         capture_output=True, text=True, timeout=20)
    assert res.returncode in (0, 9), res.stderr
    return res.returncode == 0


@pytest.mark.parametrize("argv,direct", _HELPER_CASES)
def test_direct_launch_matches_the_helper(argv, direct):
    assert _helper_accepts(_exec_line(argv)) is direct
    assert dv.is_direct_launch(argv) is direct


@pytest.mark.parametrize("first,second,launch", [
    (["/usr/bin/true"], [VLLM, "serve", "org/m"], "wrapped"),
    ([VLLM, "serve", "org/m"], ["/usr/bin/true"], "direct"),
    (["/usr/bin/python3", '"-m"', "vllm", "serve", "org/m"], None, "wrapped"),
])
def test_unit_launch_matches_the_helper(tmp_path, first, second, launch):
    lines = [_exec_line(a) for a in (first, second) if a]
    unit = dict(_unit("/x", "inactive"), ExecStart="\nExecStart=".join(lines))
    d = _detect(tmp_path, units={"v.service": unit})
    assert (d.launch, d.model) == (launch, "org/m")
    assert _helper_accepts("\n".join(lines)) is (launch == "direct")


# ---- output and time limits ----

@pytest.mark.parametrize("mode", ["--sh", "--json"])
def test_output_in_ascii_locale(monkeypatch, mode):
    monkeypatch.setattr(dv, "detect", lambda *a, **kw: dv.Detection(found=True, model="org/modèle"))
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="ascii"))
    assert dv.main([mode]) == 0
    text = raw.getvalue().decode()
    assert "org/modèle" in (text if mode == "--sh" else json.loads(text)["model"])


@pytest.fixture
def drip():
    """A port that sends one byte of a reply every 0.1 s, for at most 6 s per connection."""
    srv = socket.create_server(("127.0.0.1", 0))
    start = [b"HTTP/1.1 200 OK\r\nX: "]

    def feed(conn):
        with contextlib.suppress(OSError):
            conn.sendall(start[0])
            for _ in range(60):
                conn.sendall(b"a")
                time.sleep(0.1)
        conn.close()

    def accept():
        for _ in range(10):
            try:
                conn, _addr = srv.accept()
            except OSError:
                return
            threading.Thread(target=feed, args=(conn,), daemon=True).start()
    threading.Thread(target=accept, daemon=True).start()
    yield srv.getsockname()[1], start
    srv.close()


@pytest.mark.parametrize("tls", [False, True])
def test_slow_port_has_a_total_time_limit(drip, tls):
    port, reply = drip
    if tls:
        reply[0] = b"\x16\x03\x03\x3f\x00\x02"
    start = time.monotonic()
    assert dv._identify(port, 0.5, **({"tls": True} if tls else {})) == ""
    assert not tls or time.monotonic() - start > 0.4
    assert time.monotonic() - start < 2


def test_whole_pass_has_a_time_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(dv, "_PASS_SECONDS", 0.3, raising=False)
    for i in range(20):
        _proc(tmp_path, 100 + i, [VLLM, "serve", "org/m", "--port", str(8100 + i)])
    asked = []

    def probe(port, **_):
        asked.append(port)
        time.sleep(0.1)
        return ""
    d = dv.detect(proc_root=str(tmp_path), run=_run(), probe=probe)
    assert d.pid == 100 and len(asked) <= 4


def test_identify_deeply_nested_json(server):
    port, served = server
    served["/version"] = (200, "[" * 60000)
    assert dv._identify(port) == ""


def test_identify_reads_a_bounded_body(server):
    port, served = server
    served["/version"] = (200, " " * (4 << 20) + '{"version": "0.9"}')
    assert dv._identify(port, 5.0) == ""


def test_identify_on_the_bound_address(tmp_path):
    pages = {"/version": (200, '{"version": "0.9"}'), "/v1/models": (401, "")}
    with _serve(pages, "127.0.0.2") as port:
        _proc(tmp_path, 100, [VLLM, "serve", "org/m", "--host", "127.0.0.2", "--port", str(port)])
        d = dv.detect(proc_root=str(tmp_path), run=_run())
    assert (d.api_url, d.needs_key) == (f"http://127.0.0.2:{port}", True)


def test_https_server(tmp_path):
    if not shutil.which("openssl"):
        pytest.skip("openssl is not installed")
    cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=x", "-days", "1",
                    "-out", str(cert), "-keyout", str(key)], check=True, capture_output=True, timeout=60)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    pages = {"/version": (200, '{"version": "0.9"}'), "/v1/models": (403, "")}
    with _serve(pages, ctx=ctx) as port:
        for i, flag in enumerate((["--ssl-certfile", str(cert)], [f"--ssl-keyfile={key}"])):
            root = tmp_path / str(i)
            _proc(root, 100, [VLLM, "serve", "org/m", "--port", str(port), *flag])
            d = dv.detect(proc_root=str(root), run=_run())
            assert (d.api_url, d.needs_key) == (f"https://127.0.0.1:{port}", True)


_V, _M = (200, '{"version": "0.9"}'), (200, "vllm:x 1\n")


@pytest.mark.parametrize("version,metrics,want", [
    (_V, (404, ""), "open"), ((404, ""), _M, "open"), ((302, "/login"), _M, "open"), ((503, ""), _M, "open"),
    ((200, "ui"), _M, "open"),
    *[((code, "/login"), (code, "/login"), "unclear") for code in (
        301, 302, 307, 308, 400, 401, 403, 407, 429, 500, 502, 503, 504)],
    ((404, ""), (401, ""), "unclear"), ((200, "ui"), (302, "/login"), "unclear"), ((503, ""), (404, ""), "unclear"),
    ((404, ""), (404, ""), "other"), ((200, "ui"), (200, "ui"), "other"), ((200, "ui"), (404, ""), "other"),
    ((404, ""), (200, "llamacpp:x 1"), "other"),
])
def test_check_results(server, version, metrics, want):
    port, served = server
    served.update({"/version": version, "/metrics": metrics})
    assert dv._check(port) == want
    assert dv._identify(port) == ("open" if want == "open" else "")


@pytest.mark.parametrize("kind,kept", [("own port", True), ("rootlessport", False)])
def test_tls_port_that_answers_plain_http_with_400(tmp_path, monkeypatch, kind, kept):
    bad = (400, "The plain HTTP request was sent to HTTPS port")
    with _serve({"/version": bad, "/metrics": bad}) as port:
        argv = ["python3", VLLM, "serve", "org/m", "--port", str(port)]
        if kind == "own port":
            _proc(tmp_path, 100, argv, _svc("v.service"))
        else:
            _rootless(tmp_path, ip="10.89.0.2", listeners=[(port, 1000)])
            (tmp_path / "100" / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
            _table(tmp_path, (port, 0), net="100")
            _rootlessport(tmp_path, 90, 100, 9000)
        units = {"v.service": _unit(f"{VLLM} serve org/m")} if kept else {}
        d = dv.detect(proc_root=str(tmp_path), run=_run(units))
    assert (d.found, d.port) == (True, port if kept else None)


@pytest.mark.parametrize("reply,want", [(b"SSH-2.0-OpenSSH_10.0\r\n", "other"), (b"", "")])
def test_check_of_a_port_that_does_not_speak_http(reply, want):
    srv = socket.create_server(("127.0.0.1", 0))

    def serve():
        for _ in range(3):
            try:
                conn, _addr = srv.accept()
                conn.sendall(reply)
                conn.shutdown(socket.SHUT_WR)
                conn.recv(4096)
                conn.close()
            except OSError:
                return
    threading.Thread(target=serve, daemon=True).start()
    assert dv._check(srv.getsockname()[1]) == want
    srv.close()


def test_check_that_runs_out_of_time_is_no_answer(drip):
    assert dv._check(drip[0], 0.4) == ""


def test_detect_uses_the_full_check(tmp_path):
    with _serve({"/version": (200, "ui")}) as port:
        _proc(tmp_path, 100, [VLLM, "serve", "org/m", "--port", str(port)])
        d = dv.detect(proc_root=str(tmp_path), run=_run())
    assert (d.found, d.port, d.api_url) == (True, None, "")


def test_identify_nothing_listening(server):
    port, _ = server
    assert dv._identify(port) == ""


def test_sh_output_is_shell_safe(tmp_path, capsys, monkeypatch):
    det = dv.Detection(found=True, model="it's; x", candidates=[1])
    monkeypatch.setattr(dv, "detect", lambda *a, **kw: det)
    dv.main(["--sh"])
    out = capsys.readouterr().out.splitlines()
    assert "VLLM_DETECTED_MODEL=" + shlex.quote("it's; x") in out
    assert "VLLM_DETECTED_FOUND=true" in out and "VLLM_DETECTED_PORT=''" in out
    assert not any("CANDIDATES" in ln for ln in out)


def test_isolated_run():
    cmd = [sys.executable, "-I", str(_INSTALL / "detect_vllm.py")]
    res = subprocess.run([*cmd, "--json"], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0 and "found" in json.loads(res.stdout)
    res = subprocess.run([*cmd, "--bogus", "--sh"], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0 and "VLLM_DETECTED_FOUND=false" in res.stdout
