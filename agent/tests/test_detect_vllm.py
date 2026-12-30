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
    owner = re.search(r"user-(\d+)[.]slice/user@", cgroup)
    _table(tmp_path, (8000, int(owner.group(1)) if owner and "docker" in cgroup else uid))
    if cgroup == DOCKER:
        _ip_table(tmp_path, 100, *HOST_IPS)
        _ip_table(tmp_path, "", *HOST_IPS)
    d = _detect(tmp_path, units=units, answers={8000: answer})
    assert (d.found, d.trusted, d.identified) == (True, trusted, bool(answer))


def _ci(user="ci"):
    return dict(_unit("/usr/bin/java -jar ci.war", user=user), MainPID="50")


@pytest.mark.parametrize("ppid,pid", [(50, 400), (1, 50)], ids=["child", "main process"])
@pytest.mark.parametrize("answers", [{8000: "key", 9999: "open"}, {8000: "key"}, {9999: "open"}, {}], ids=str)
def test_a_users_job_in_another_service(tmp_path, monkeypatch, ppid, pid, answers):
    monkeypatch.setattr(dv.os, "geteuid", lambda: 1234)
    _proc(tmp_path, pid, [VLLM, "serve", "org/x", "--port", "9999"], _svc("ci.service"), uid=1001, ppid=ppid)
    _table(tmp_path, (9999, 1001), (8000, 1234))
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
    _table(tmp_path, (9999, 1001))
    d = _detect(tmp_path, 8000, "ci.service", units={"ci.service": _ci()}, unit_given=given)
    assert (d.unit, d.trusted) == ("ci.service", trusted)
    assert _detect(tmp_path, 8000, "vllm.service", units={"ci.service": _ci()}).trusted is False


def test_a_wrapped_start_command_is_trusted(tmp_path, monkeypatch):
    monkeypatch.setattr(dv.os, "geteuid", lambda: 1234)
    _proc(tmp_path, 100, [PY, VLLM, "serve", "org/m"], _svc("v.service"), uid=1001, ppid=60)
    _table(tmp_path, (8000, 1001))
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
def test_a_service_seen_by_its_start_command_is_trusted(tmp_path, monkeypatch, state, answer):
    monkeypatch.setattr(dv, "_user_uid", lambda user: 1001 if user == "ai" else 0)
    _table(tmp_path, (8000, 1001))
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


# ---- rootless Podman of another user ----

def _hidden_rootless(root, *listeners):
    """A rootless container whose rootlessport cannot be read, with the host's listeners."""
    _rootless(root, ip="10.89.0.2", listeners=listeners)
    _rootlessport(root, 90, 100)


def test_rootless_container_found_through_its_users_listeners(tmp_path):
    _hidden_rootless(tmp_path, (8005, 1000), (7000, 1001), (22, 0))
    d, asked = _ask_at(tmp_path, {("127.0.0.1", 8005): "key"})
    assert (d.pid, d.port, d.model, d.identified, d.holds_port) == (100, 8005, "org/100", True, True)
    assert d.trusted is (os.geteuid() == 1000) and asked == [("127.0.0.1", 8005)]


def test_rootless_container_found_when_its_pasta_cannot_be_read(tmp_path):
    _rootless(tmp_path, listeners=[(8005, 1000, "::")])
    _pasta(tmp_path, 90, "none")
    assert _ask_at(tmp_path, {("::1", 8005): "open"})[0].api_url == "http://[::1]:8005"


@pytest.mark.parametrize("port", [8000, 8001])
def test_two_hidden_rootless_containers_stay_untied(tmp_path, port):
    _hidden_rootless(tmp_path, (8005, 1000))
    _rootless(tmp_path, 200, ip="10.89.0.3", listeners=[(8005, 1000)])
    argv = ["python3", VLLM, "serve", "org/200", "--port", str(port)]
    (tmp_path / "200" / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    _rootlessport(tmp_path, 190, 200)
    d, _asked = _ask_at(tmp_path, {("127.0.0.1", 8005): "open"}, 8005 if port == 8000 else None)
    assert (d.port, d.pid, d.model, d.holds_port, d.trusted) == (8005, None, "", False, False)


def test_ports_known_to_be_others_are_not_guessed(tmp_path):
    _hidden_rootless(tmp_path, (8005, 1000), (8006, 1000), (8007, 1000), (8008, 1000))
    _docker_proxy(tmp_path, 91, 8005, 8000)
    _pasta(tmp_path, 92, "8006:8000")
    _rootless(tmp_path, 200, ip="10.89.0.3", listeners=[(p, 1000) for p in (8005, 8006, 8007, 8008)])
    _rootlessport(tmp_path, 190, 200, 9002)
    (tmp_path / "200" / "cmdline").write_bytes(b"other\0")
    d, asked = _ask_at(tmp_path, {("127.0.0.1", p): "open" for p in (8005, 8006, 8007, 8008)})
    assert (d.port, asked) == (8008, [("127.0.0.1", 8008)])


def test_guessed_ports_are_lowest_first_and_capped(tmp_path):
    _hidden_rootless(tmp_path, *((9000 + n, 1000) for n in reversed(range(30))))
    d, asked = _ask_at(tmp_path, {})
    assert d.port is None and [p for _, p in asked] == list(range(9000, 9010))


def test_listeners_are_not_guessed_without_a_hidden_helper(tmp_path):
    _rootless(tmp_path, ip="10.89.0.2", listeners=[(8005, 1000)])
    assert _ask_at(tmp_path, {("127.0.0.1", 8005): "open"})[1] == []


# ---- services that start vLLM through a script ----

def _write_script(tmp_path, body, name="start.sh", mode=0o755):
    folder = tmp_path / "scripts"
    folder.mkdir(exist_ok=True)
    folder.chmod(0o755)
    path = folder / name
    path.write_text(body)
    path.chmod(mode)
    return path


def _script_det(tmp_path, body, cmd="{}", env="", **kw):
    path = _write_script(tmp_path, body, **kw)
    return _detect(tmp_path / "none", units={"llm.service": _unit(cmd.format(path), "inactive", env=env)})


@pytest.mark.parametrize("body,model,port,host", [
    (f"#!/bin/sh\n{VLLM} serve org/m --port 8001\n", "org/m", 8001, ""),
    (f"#!/usr/bin/env bash\nset -euo pipefail\nexec {VLLM} serve org/m\n", "org/m", 8000, ""),
    (f"#!/usr/bin/env -S bash -e\nexport PORT=8002\nMODEL='org/m'\nexec {VLLM} serve \"$MODEL\" --port $PORT",
     "org/m", 8002, ""),
    ("#!/bin/bash\nexec vllm serve \\\n  org/m \\\n  --port 8003 # --port 1\n", "org/m", 8003, ""),
    ("#!/bin/bash\n# vllm serve org/old --port 1\nvllm serve org/m --port ${X:-8001}\n", "org/m", 8001, ""),
    ("#!/bin/bash\nvllm serve org/m --port ${X-8001} --host \"${H:-0.0.0.0}\"\n", "org/m", 8001, "0.0.0.0"),
    ("#!/bin/bash\nvllm serve \"${M:-${N:-org/m}}\" --port \"${P:-\"8004\"}\"\n", "org/m", 8004, ""),
    ("#!/bin/bash\nX=8009\nvllm serve org/m --port ${X:-8001}\n", "org/m", 8009, ""),
    ("#!/bin/bash\nX=$(cat /etc/port)\nvllm serve org/m --port ${X:-8001}\n", "org/m", None, ""),
    ("#!/bin/bash\nvllm serve org/m --port $(cat /etc/port) --host 0.0.0.0\n", "org/m", None, "0.0.0.0"),
    ("#!/bin/bash\nvllm serve org/m --port `cat p` --host 0.0.0.0\n", "org/m", None, "0.0.0.0"),
    ("#!/bin/bash\nvllm serve org/m --port ${X:?no port}\n", "org/m", None, ""),
    ("#!/bin/bash\nvllm serve \"$MODEL\" --port $PORT\n", "", None, ""),
    ("#!/bin/bash\nARGS=\"--port 8001 --host 0.0.0.0\"\nvllm serve org/m $ARGS >> /var/log/x 2>&1\n",
     "org/m", 8001, "0.0.0.0"),
    ("#!/bin/bash\ncd /srv && . v/bin/activate; exec vllm serve org/m --port 8001 2>&1 | tee log\n", "org/m", 8001, ""),
    ("#!/bin/bash\nif true; then vllm serve org/m#1 --port 8001; fi\n", "org/m#1", 8001, ""),
    ("#!/bin/bash\nVENV=$HOME/venv\n\"$VENV/bin/python\" -m vllm.entrypoints.openai.api_server --model org/m --port 8001\n",
     "org/m", 8001, ""),
    ("#!/bin/bash\necho 'usage:\nvllm serve org/help'\nvllm serve org/m --port 8001\n", "org/m", 8001, ""),
])
def test_stopped_service_with_a_script(tmp_path, body, model, port, host):
    d = _script_det(tmp_path, body)
    assert (d.found, d.unit, d.running, d.launch, d.trusted) == (True, "llm.service", False, "wrapped", True)
    assert (d.model, d.port, d.host, d.listen, d.holds_port) == (model, port, host, "", False)


@pytest.mark.parametrize("cmd,body", [
    ("/bin/bash {}", "vllm serve org/m --port 8001\n"),
    ("/usr/bin/bash -e {} x", "vllm serve org/m --port 8001\n"),
    ("{} org/m --port 8001", '#!/bin/sh\nexec vllm serve "$@"\n'),
])
def test_script_run_by_a_shell_or_with_arguments(tmp_path, cmd, body):
    d = _script_det(tmp_path, body, cmd)
    assert (d.unit, d.model, d.port, d.launch) == ("llm.service", "org/m", 8001, "wrapped")


def test_shifted_arguments_are_unknown(tmp_path):
    d = _script_det(tmp_path, '#!/bin/sh\nshift\nexec vllm serve "$@"\n', "{} x org/m")
    assert (d.found, d.model) == (True, "")


def test_script_uses_the_units_environment(tmp_path):
    d = _script_det(tmp_path, "#!/bin/sh\nvllm serve $M --port ${P:-1}\n", env="M=org/m P=8007")
    assert (d.model, d.port) == ("org/m", 8007)


@pytest.mark.parametrize("body,key", [
    ("export VLLM_API_KEY=sk-1\nvllm serve org/m\n", "sk-1"),
    ("K=sk-1\nvllm serve org/m --api-key $K\n", "sk-1"),
    ("vllm serve org/m --api-key 'a$b\"c'\n", 'a$b"c'),
    ("VLLM_API_KEY=sk-1 vllm serve org/m\n", "sk-1"),
    ("vllm serve org/m --api-key \"sk-$X\"\n", ""),
    ("vllm serve org/m --api-key \"a=$X\"\n", ""),
    ("vllm serve org/m --api-key=sk-$(cat k)\n", ""),
    ("export VLLM_API_KEY=\"sk-$(cat /etc/key)\"\nvllm serve org/m\n", ""),
    ("VLLM_API_KEY=sk-$X vllm serve org/m\n", ""),
])
def test_key_in_a_script(tmp_path, body, key):
    path = _write_script(tmp_path, "#!/bin/bash\n" + body)
    units = {"llm.service": _unit(str(path), "inactive")}
    d = _detect(tmp_path / "none", units=units)
    assert d.unit == "llm.service" and d.needs_key is bool(key)
    assert dv.read_key(d, proc_root=str(tmp_path / "none"), run=_run(units)) == key
    assert "sk-1" not in repr(d)


def test_docker_run_in_a_script_is_a_container(tmp_path):
    d = _script_det(tmp_path, "#!/bin/bash\ndocker run --rm -p 8005:8000 \\\n vllm/vllm-openai:latest --model org/m\n")
    assert (d.container, d.port, d.model, d.unit, d.launch) == (True, 8005, "org/m", "llm.service", "wrapped")


@pytest.mark.parametrize("why", ["file", "folder", "group", "folder group", "owner", "size", "unreadable", "missing",
                                 "not a shell", "elf", "-c", "directory"])
def test_scripts_that_are_not_used(tmp_path, monkeypatch, why):
    path = _write_script(tmp_path, "#!/bin/bash\nvllm serve org/m\n")
    cmd = str(path)
    if why in ("file", "folder"):
        (path if why == "file" else path.parent).chmod(0o777)
    elif why in ("group", "folder group"):
        (path if why == "group" else path.parent).chmod(0o775)
        me = dv.pwd.getpwuid(os.geteuid())
        monkeypatch.setattr(dv.pwd, "getpwuid", lambda _uid: type(me)((*me[:3], me[3] + 1, *me[4:])))
    elif why == "owner":
        real = os.geteuid()
        monkeypatch.setattr(dv.os, "geteuid", lambda: real + 1)
        monkeypatch.setattr(dv, "_user_uid", lambda _user: real + 2)
    elif why == "size":
        path.write_text(path.read_text() + "#" * dv._SCRIPT_BYTES)
    elif why == "unreadable":
        monkeypatch.setattr(dv.os, "open", lambda *a, **kw: (_ for _ in ()).throw(PermissionError()))
    elif why == "missing":
        path.unlink()
    elif why == "not a shell":
        path.write_text("#!/usr/bin/perl\nvllm serve org/m\n")
    elif why == "elf":
        path.write_bytes(b"\x7fELF\nvllm serve org/m\n")
    elif why == "-c":
        cmd = f"/bin/bash -c {path}"
    elif why == "directory":
        path.unlink()
        path.mkdir()
    assert _detect(tmp_path / "none", units={"llm.service": _unit(cmd, "inactive")}) == dv.Detection()


@pytest.mark.parametrize("mine", ["owner", "unit user"])
def test_script_of_the_agent_or_the_units_user_is_used(tmp_path, monkeypatch, mine):
    real = os.geteuid()
    if mine == "unit user":
        monkeypatch.setattr(dv.os, "geteuid", lambda: real + 1)
        monkeypatch.setattr(dv, "_user_uid", lambda _user: real)
    assert _script_det(tmp_path, "#!/bin/sh\nvllm serve org/m\n").unit == "llm.service"


@pytest.mark.parametrize("line", ["echo vllm serve org/m", "X=1 echo vllm serve org/m", "printf vllm serve org/m",
                                  "if true; then echo vllm serve org/m; fi", "# vllm serve org/m",
                                  "cat <<'EOF'\nvllm serve org/m\nEOF", "vllm bench serve --model org/m"])
def test_script_that_only_mentions_the_command(tmp_path, line):
    assert _script_det(tmp_path, f"#!/bin/bash\n{line}\n").found is False


def test_growing_script_variables_stay_small(tmp_path):
    body = "#!/bin/bash\nA=xxxxxxxx\n" + "A=$A$A\n" * 200 + "B=" + "$A" * 5000 + "\nvllm serve org/m --host $A\n"
    d = _script_det(tmp_path, body)
    assert (d.model, d.host) == ("org/m", "")


@pytest.mark.parametrize("user", ["ai", ""], ids=["other user", "dynamic user"])
def test_script_service_owns_a_process_deep_below_it(tmp_path, monkeypatch, user):
    monkeypatch.setattr(dv.os, "geteuid", lambda: os.stat(tmp_path).st_uid)
    path = _write_script(tmp_path, "#!/bin/bash\nsu other -c start\nexec vllm serve org/m --port 8001\n")
    root = tmp_path / "proc"
    _proc(root, 100, [VLLM, "serve", "org/m", "--port", "8001"], _svc("llm.service"), uid=61234, ppid=70)
    _table(root, (8001, 61234))
    units = {"llm.service": dict(_unit(str(path), user=user), MainPID="50")}
    d = _detect(root, units=units, answers={8001: "open"})
    assert (d.pid, d.unit, d.launch, d.holds_port, d.trusted) == (100, "llm.service", "wrapped", True, True)


def test_script_services_cost_no_systemctl_call_each(tmp_path):
    path = _write_script(tmp_path, "#!/bin/bash\nsleep 1\n")
    calls = []
    units = {f"s{n}.service": _unit(str(path), "inactive") for n in range(20)}
    dv.detect(proc_root=str(tmp_path / "none"), run=_run(units, calls), probe=lambda p, **_: "")
    assert [c[1] for c in calls] == ["list-unit-files", "list-units", "show"]


# ---- more look-alikes than are examined ----

@pytest.mark.parametrize("readable", [True, False])
def test_server_on_the_saved_port_is_found_among_many(tmp_path, monkeypatch, readable):
    _crowd(tmp_path, 30)
    _proc(tmp_path, 900, [VLLM, "serve", "org/real", "--port", "8005"], uid=1001)
    if readable:
        (tmp_path / "900" / "fd").mkdir()
        (tmp_path / "900" / "fd" / "3").symlink_to("socket:[9000]")
    _table(tmp_path, (8005, 1001))
    real, read = dv._environ, []
    monkeypatch.setattr(dv, "_environ", lambda root, pid: read.append(pid) or real(root, pid))
    d = _detect(tmp_path, 8005, answers={8005: "open"})
    assert (d.pid, d.port, d.holds_port) == (900, 8005, True)
    assert len(read) == len(d.candidates) == dv._MAX_OTHERS


def test_own_and_listening_look_alikes_come_before_the_rest(tmp_path, monkeypatch):
    monkeypatch.setattr(dv.os, "geteuid", lambda: 1234)
    _crowd(tmp_path, 30)
    _proc(tmp_path, 800, [VLLM, "serve", "org/other", "--port", "8006"], uid=1001)
    _proc(tmp_path, 900, [VLLM, "serve", "org/mine", "--port", "8005"], uid=1234)
    _table(tmp_path, (8006, 1001))
    assert _detect(tmp_path).candidates == [*range(100, 118), 800, 900]


def test_crowded_containers_are_counted_before_the_cap(tmp_path):
    _hidden_rootless(tmp_path, (8000, 1000))
    for pid in range(200, 225):
        _rootless(tmp_path, pid, ip="10.89.0.3", listeners=[(8000, 1000)])
    d, _asked = _ask_at(tmp_path, {("127.0.0.1", 8000): "open"}, 8000)
    assert (d.port, d.pid, d.holds_port) == (8000, None, False)


# ---- the bound address, and who holds the port ----

def _fds(root, pid, *rows):
    """Let pid hold these rows of the listen table that _table wrote."""
    (root / str(pid) / "fd").mkdir(exist_ok=True)
    for row in rows:
        (root / str(pid) / "fd" / str(row)).symlink_to(f"socket:[{9000 + row}]")


@pytest.mark.parametrize("rows,mine,listen", [
    ([(8000, 1234)], (0,), "0.0.0.0"), ([(8000, 1234, "::"), (8000, 1234)], (0, 1), "::"),
    ([(8000, 1234, "127.0.0.1")], (0,), "127.0.0.1"),
    ([(8000, 1234, "127.0.0.1"), (8000, 1234, "192.0.2.10")], (0, 1), "127.0.0.1"),
    ([(8001, 1234)], (0,), ""), ([], (), "")])
@pytest.mark.parametrize("readable", [True, False])
def test_listen_address(tmp_path, rows, mine, listen, readable):
    _proc(tmp_path, 100, [VLLM, "serve", "org/m"], uid=1234)
    _table(tmp_path, *(r if i in mine else (r[0], 77, *r[2:]) for i, r in enumerate(rows)))
    if readable:
        _fds(tmp_path, 100, *mine)
    assert _detect(tmp_path).listen == listen


def test_listen_address_is_the_servers_own_socket(tmp_path):
    _ip_table(tmp_path, "", *HOST_IPS)
    _proc(tmp_path, 100, [VLLM, "serve", "org/m", "--host", "192.0.2.10"], uid=1234)
    _table(tmp_path, (8000, 1234, "127.0.0.1"), (8000, 1234, "192.0.2.10"))
    _fds(tmp_path, 100, 1)
    d = _detect(tmp_path, answers={8000: "open"})
    assert (d.api_url, d.listen, d.holds_port) == ("http://192.0.2.10:8000", "192.0.2.10", True)


def test_listen_address_of_services_and_containers(tmp_path):
    units = {"v.service": _unit(f"{VLLM} serve org/m", user="1001")}
    _table(tmp_path, (8000, 1001))
    d = _detect(tmp_path, units=units, answers={8000: "open"})
    assert (d.listen, d.holds_port, d.trusted) == ("0.0.0.0", True, True)
    units["v.service"]["ActiveState"] = "inactive"
    d = _detect(tmp_path, units=units)
    assert (d.listen, d.holds_port, d.trusted) == ("", False, True)
    _proc(tmp_path, 100, ["python3", VLLM, "serve", "org/m"], DOCKER, uid=1001)
    d = _detect(tmp_path, answers={8000: "open"})
    assert (d.container, d.listen) == (True, "")


@pytest.mark.parametrize("held,child,holds", [
    ((0,), (), True), ((), (0,), True), ((), (), False), ((1,), (), False)],
    ids=["itself", "descendant", "same user, other process", "another port"])
def test_visible_process_must_hold_the_port(tmp_path, monkeypatch, held, child, holds):
    monkeypatch.setattr(dv.os, "geteuid", lambda: 1234)
    _proc(tmp_path, 100, [VLLM, "serve", "org/m"], uid=1234)
    _proc(tmp_path, 110, ["sh"], uid=1234, ppid=100)
    _proc(tmp_path, 120, ["worker"], uid=1234, ppid=110)
    _proc(tmp_path, 130, ["thief"], uid=1234)
    _table(tmp_path, (8000, 1234), (8001, 1234))
    _fds(tmp_path, 100, *held)
    _fds(tmp_path, 120, *child)
    _fds(tmp_path, 130, *(() if holds else (0,)))
    d = _detect(tmp_path, answers={8000: "key"})
    assert (d.pid, d.port, d.identified, d.holds_port, d.trusted) == (100, 8000, True, holds, holds)


def test_listener_on_the_used_address_belongs_to_someone_else(tmp_path, monkeypatch):
    monkeypatch.setattr(dv.os, "geteuid", lambda: 1234)
    _proc(tmp_path, 100, [VLLM, "serve", "org/m", "--host", "::"], uid=1234)
    _table(tmp_path, (8000, 1234, "::"), (8000, 1234, "127.0.0.1"))
    _fds(tmp_path, 100, 0)
    d = _detect(tmp_path, answers={8000: "key"})
    assert (d.listen, d.holds_port, d.trusted) == ("::", False, False)


@pytest.mark.parametrize("uid,rows,holds", [
    (1001, [(8000, 1001)], True), (1001, [(8000, 1001), (8000, 1001)], True), (1001, [(8000, 0)], False),
    (1001, [(8000, 1001), (8000, 0)], False), (1001, [(8001, 1001)], False), (0, [(8000, 0)], True),
    (0, [(8000, 1001)], False), (1001, None, False)])
@pytest.mark.parametrize("process", [True, False])
def test_unreadable_service_is_checked_by_user(tmp_path, uid, rows, holds, process):
    if process:
        _proc(tmp_path, 100, [VLLM, "serve", "org/m"], _svc("v.service"), uid=uid)
    if rows is not None:
        _table(tmp_path, *rows)
    d = _detect(tmp_path, units={"v.service": _unit(f"{VLLM} serve org/m", user=str(uid))}, answers={8000: "key"})
    assert (d.unit, d.running, d.holds_port, d.trusted) == ("v.service", True, holds, holds)


@pytest.mark.parametrize("kind,holds", [
    ("docker-proxy", True), ("root listener", True), ("host network", True), ("exact pasta", True),
    ("untied pasta", True), ("equal port", True), ("rootlessport", True)])
def test_container_that_holds_its_port(tmp_path, monkeypatch, kind, holds):
    monkeypatch.setattr(dv.os, "geteuid", lambda: 1000)
    _port_kind(tmp_path, kind)
    d, _asked = _ask_at(tmp_path, {("127.0.0.1", 8000): "key"})
    assert (d.port, d.holds_port, d.trusted, d.listen) == (8000, holds, holds, "")
    for kept in ("tcp", "tcp6"):
        (tmp_path / "net" / kept).write_text("header\n")
    assert _ask_at(tmp_path, {("127.0.0.1", 8000): "key"})[0].holds_port is False


def test_container_at_its_own_address_holds_the_port(tmp_path):
    _isolated(tmp_path)
    _routes(tmp_path, BRIDGE)
    d, _asked = _ask_at(tmp_path, {("172.17.0.2", 8000): "key"})
    assert (d.holds_port, d.trusted, d.listen) == (True, True, "")


@pytest.mark.parametrize("uid,holds", [(2000, True), (0, False)])
def test_root_container_on_the_host_network(tmp_path, uid, holds):
    _proc(tmp_path, 100, ["python3", VLLM, "serve", "org/m"], DOCKER, uid=2000)
    _ip_table(tmp_path, 100, *HOST_IPS)
    _ip_table(tmp_path, "", *HOST_IPS)
    _table(tmp_path, (8000, uid))
    d = _detect(tmp_path, answers={8000: "open"})
    assert (d.port, d.holds_port, d.trusted) == (8000, holds, holds)


def test_root_listener_does_not_stand_for_a_rootless_container(tmp_path):
    _rootless(tmp_path, listeners=[(8005, 0)])
    _pasta(tmp_path, 90, "8005:8000", netns="/run/user/1000/netns/n1")
    _netns(tmp_path, 100, "/run/user/1000/netns/n1")
    d, _asked = _ask_at(tmp_path, {("127.0.0.1", 8005): "open"})
    assert (d.port, d.identified, d.holds_port) == (8005, True, False)


def test_listen_and_holds_port_are_printed(capsys, monkeypatch):
    monkeypatch.setattr(dv, "detect", lambda *a, **kw: dv.Detection(found=True, listen="::", holds_port=True))
    dv.main(["--sh"])
    out = capsys.readouterr().out.splitlines()
    assert "VLLM_DETECTED_LISTEN=::" in out and "VLLM_DETECTED_HOLDS_PORT=true" in out
    dv.main(["--json"])
    out = json.loads(capsys.readouterr().out)
    assert (out["listen"], out["holds_port"]) == ("::", True)


# ---- root Podman, and processes that end during the check ----

@pytest.mark.parametrize("rows,answer,hint,port,holds", [
    ([(8000, 0)], "key", None, 8000, True), ([(8005, 0)], "key", 8005, 8005, True),
    ([(8000, 0)], "", None, 8000, False), ([(8000, 1000)], "key", None, None, False),
    ([(8000, 0), (8000, 1000)], "key", None, None, False),
    ([(8000, 0), (8000, 1000, "127.0.0.1")], "key", None, None, False)])
def test_root_podman_with_a_published_port(tmp_path, rows, answer, hint, port, holds):
    _isolated(tmp_path, cgroup="0::/machine.slice/libpod-0123.scope/container\n", listeners=rows)
    d, _asked = _ask_at(tmp_path, {("127.0.0.1", p): answer for p in (8000, 8005)}, hint)
    assert (d.port, d.holds_port, d.trusted) == (port, holds, holds)


@pytest.mark.parametrize("readable", [True, False])
@pytest.mark.parametrize("left", ["nothing", "zombie"])
def test_process_that_ends_during_the_check_is_gone(tmp_path, left, readable):
    _proc(tmp_path, 100, [VLLM, "serve", "org/m"], uid=1234)
    _table(tmp_path, (8000, 1234))

    def probe(_port, **_):
        shutil.rmtree(tmp_path / "100")
        if left == "zombie":
            _proc(tmp_path, 100, [], uid=1234)
            (tmp_path / "100" / "cmdline").write_text("")
        return "open"
    if readable:
        _fds(tmp_path, 100, 0)
    d = dv.detect(proc_root=str(tmp_path), run=_run(), probe=probe)
    assert (d.found, d.candidates) == (False, [])


def test_unreadable_fd_links_fall_back_to_the_user(tmp_path, monkeypatch):
    _proc(tmp_path, 100, [VLLM, "serve", "org/m"], uid=1234)
    _table(tmp_path, (8000, 1234))
    _fds(tmp_path, 100, 0)

    def denied(path):
        raise PermissionError(path)
    monkeypatch.setattr(sys.modules["detect_lms"].os, "readlink", denied)
    d = _detect(tmp_path, answers={8000: "open"})
    assert (d.port, d.listen, d.holds_port) == (8000, "0.0.0.0", True)


# ---- does a service run vLLM ----

def _runs(root, unit, units, name="v.service"):
    return dv.runs_vllm(name, proc_root=str(root), run=_run({"v.service": unit} if unit else units))


@pytest.mark.parametrize("cmd,want", [
    (f"{VLLM} serve org/m", "yes"), ("/usr/bin/uv run vllm serve org/m", "yes"),
    ("/bin/bash -c exec vllm serve org/m", "yes"),
    ("/usr/bin/docker run -p 8000:8000 vllm/vllm-openai:latest --model org/m", "yes"),
    ("/usr/bin/other -D", "no"), (f"{VLLM} bench serve", "no"), ("/usr/bin/tail -f /var/log/vllm", "no")])
@pytest.mark.parametrize("name", ["v.service", "v"])
def test_runs_vllm_by_its_start_command(tmp_path, cmd, want, name):
    assert _runs(tmp_path, dict(_unit(cmd, "inactive"), MainPID="0"), None, name) == want


@pytest.mark.parametrize("mode,body,want", [
    (0o755, "exec vllm serve org/m", "yes"), (0o777, "exec vllm serve org/m", "no"), (0o755, "echo vllm serve", "no")])
def test_runs_vllm_by_its_script(tmp_path, mode, body, want):
    path = _write_script(tmp_path, f"#!/bin/sh\n{body}\n", mode=mode)
    assert _runs(tmp_path / "none", dict(_unit(str(path), "inactive"), MainPID="0"), None) == want


@pytest.mark.parametrize("mode,want", [(0o644, "yes"), (0o666, "no")])
def test_runs_vllm_ignores_an_environment_file_others_can_write(tmp_path, mode, want):
    env = tmp_path / "x.env"
    env.write_text("ARGS='vllm serve org/m'\n")
    env.chmod(mode)
    unit = dict(_unit("/usr/bin/run $ARGS", "inactive", env_files=f"{env} (ignore_errors=no)"), MainPID="0")
    assert _runs(tmp_path / "none", unit, None) == want


@pytest.mark.parametrize("pid,ppid,uid,want", [
    (50, 1, 1001, "yes"), (100, 50, 1001, "yes"), (100, 50, 0, "yes"),
    (100, 60, 1001, "no"), (100, 1, 1001, "no"), (100, 50, 1002, "no")],
    ids=["main process", "child", "root's child", "grandchild", "only in the cgroup", "another user"])
def test_runs_vllm_by_its_main_process(tmp_path, monkeypatch, pid, ppid, uid, want):
    monkeypatch.setattr(dv, "_user_uid", lambda _user: 1001)
    _proc(tmp_path, pid, [VLLM, "serve", "org/m"], _svc("v.service"), uid=uid, ppid=ppid)
    unit = dict(_unit("/opt/missing.sh"), MainPID="50")
    assert _runs(tmp_path, unit, None) == want
    assert _runs(tmp_path, dict(unit, MainPID="0"), None) == "no"


def test_runs_vllm_not_for_a_program_another_user_started_as_root(tmp_path):
    _proc(tmp_path, 100, [VLLM, "serve", "org/m"], _svc("v.service"), ppid=50)
    (tmp_path / "100" / "status").write_text("Name:\tx\nPPid:\t50\nUid:\t1001\t0\t0\t0\n")
    assert _runs(tmp_path, dict(_unit("/opt/missing.sh", user=""), MainPID="50"), None) == "no"


@pytest.mark.parametrize("name", ["", "-x", "../v", "v service", "v.service\n", "v:1", "v@.service", "v.service;x",
                                  "llm-systems-agent", "gone"])
def test_runs_vllm_is_no_for_other_names(tmp_path, name):
    units = {"v.service": _unit(f"{VLLM} serve org/m"), "llm-systems-agent.service": _unit(f"{VLLM} serve org/m")}
    assert _runs(tmp_path, None, units, name) == "no"


def test_runs_vllm_is_unknown_without_an_answer(tmp_path, monkeypatch):
    def fails(*_a, **_kw):
        raise FileNotFoundError("systemctl")
    assert dv.runs_vllm("v", proc_root=str(tmp_path), run=fails) == "unknown"
    assert dv.runs_vllm("v", run=lambda c, **_: subprocess.CompletedProcess(c, 1, stdout="", stderr="")) == "unknown"
    assert _runs(tmp_path, _unit("/opt/missing.sh"), None) == "unknown"
    monkeypatch.setattr(dv, "_unit_launch", lambda *_a: 1 / 0)
    assert _runs(tmp_path, _unit(f"{VLLM} serve"), None) == "unknown"


@pytest.mark.parametrize("args", [["--runs-vllm", "x.service"], ["--runs-vllm=x.service"]])
def test_runs_vllm_option(capsys, monkeypatch, args):
    monkeypatch.setattr(dv, "runs_vllm", lambda unit: f"asked {unit}")
    assert dv.main(args) == 0 and capsys.readouterr().out == "asked x.service\n"


def test_runs_vllm_option_without_a_name():
    res = subprocess.run([sys.executable, "-I", str(_INSTALL / "detect_vllm.py"), "--runs-vllm"],
                         capture_output=True, text=True, timeout=60)
    assert (res.returncode, res.stdout) == (0, "no\n")


# ---- limits and rules of the script reader ----

def _launch(body, args=(), env=None):
    clock = dv._ScriptClock()
    with clock.script():
        return dv._script_launch(body, list(args), env or {}, clock)


def _port_of(body, **kw):
    found = _launch(body, **kw)
    return dv.launch_settings(found.argv, found.env)["port"]


def test_script_that_grows_is_dropped_quickly():
    body = 'A="' + "x " * 2040 + '"\n' + (" ".join(["$A"] * 250) + "\n") * 80 + "vllm serve org/m\n"
    start = time.monotonic()
    assert _launch(body).unsure
    assert _launch("x " * (dv._MAX_WORDS + 1) + "\nvllm serve org/m\n").unsure
    assert _launch('"$@" ' * 1000 + "\nvllm serve org/m\n", args=["x"] * 1000).unsure
    assert time.monotonic() - start < 5


def test_wrapped_launch_in_a_long_command_is_found_quickly():
    start = time.monotonic()
    assert dv._wrapped_args(["-m", "vllm.x"] * 50000 + ["vllm", "serve", "org/m", ";", "x"]) == (["org/m"], False)
    assert time.monotonic() - start < 5


def test_many_slow_scripts_share_one_time_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(dv, "_SCRIPTS_SECONDS", 0.3)
    real = dv._shell_commands
    monkeypatch.setattr(dv, "_shell_commands", lambda *a: time.sleep(0.05) or real(*a))
    path = _write_script(tmp_path, "#!/bin/bash\necho vllm\n")
    units = {f"s{n}.service": _unit(str(path), "inactive") for n in range(100)}
    start = time.monotonic()
    assert _detect(tmp_path / "none", units=units).found is False
    assert time.monotonic() - start < 3


@pytest.mark.parametrize("word", ["readonly", "declare", "declare -x", "local", "typeset -r", "export"])
def test_declared_variables_are_recorded(word):
    assert _port_of(f"{word} P=8005\nvllm serve org/m --port ${{P:-8001}}\n") == 8005


@pytest.mark.parametrize("line", [". ./x.env", "source x.env", "eval \"$X\"", "read P", "while read -r P; do :; done",
                                  "mapfile -t L < x", "printf -v P 8005", "[ -f x ] && . ./x", "getopts p: P"])
def test_defaults_are_unknown_once_other_code_can_set_them(line):
    assert _port_of(f"{line}\nvllm serve org/m --port ${{P:-8001}}\n") is None
    assert _port_of(f"{line}\nP=8002\nvllm serve org/m --port ${{P:-8001}}\n") == 8002


@pytest.mark.parametrize("body,port", [
    ("if x; then P=1; else P=2; fi", None), ("[ -n \"$X\" ] && P=1", None), ("x || P=1", None),
    ("case $1 in a) P=1;; b) P=2;; esac", None), ("for i in 1 2; do P=$i; done", None), ("for P in 1 2; do :; done", None),
    ("while x; do\nP=1\ndone", None), ("if x; then unset P; fi", None), ("if x; then if y; then P=1; fi; fi", None),
    ("if x; then P=8005; fi", None), ("if x; then Q=1; fi", 8005), ("if x; then P=1; fi; P=8006", None), ("P=8006", None), ("P=8005", 8005),
    ("x &&\n  P=1", None), ("P+=1", None), ("P=(1 2)", None), ("unset P", None)])
def test_values_set_in_only_some_branches_are_unknown(body, port):
    assert _port_of(f"P=8005\n{body}\nvllm serve org/m --port ${{P:-8001}}\n") == port


@pytest.mark.parametrize("body", ["if x; then\nP=8005\nvllm serve org/m --port $P\nfi", "cd /x && P=8005 && vllm serve org/m --port $P",
                                  "case x in x) P=8005; vllm serve org/m --port $P;; esac"])
def test_value_set_in_a_branch_is_unknown_inside_it_too(body):
    assert _port_of(body) is None


@pytest.mark.parametrize("args,port", [
    ("org/m --host 0.0.0.0", 8000), ("\"$MODEL\" --host 0.0.0.0", 8000), ("org/m --host $H", 8000),
    ("org/m --host $(hostname)", 8000), ("org/m --port \"\"", None), ("org/m --port=$P", None), ("org/m $ARGS", None),
    ("$ARGS", None), ("org/m \"${ARGS[@]}\"", None), ("org/m ${P:+--port $P}", None), ("org/m $(cat args)", None),
    ("org/m --port 8005 $ARGS", 8005)])
def test_port_that_may_be_in_an_unknown_part_is_unknown(args, port):
    assert _port_of(f"vllm serve {args}\n") == port


@pytest.mark.parametrize("options,found", [
    ("-o pipefail", True), ("-eo pipefail", True), ("-e -O extglob --", True), ("--rcfile x", True), ("-ec", False),
    ("-o", False)])
def test_shell_options_before_the_script(tmp_path, options, found):
    d = _script_det(tmp_path, "vllm serve org/m\n", f"/bin/bash {options} {{}}")
    assert d.found is found


@pytest.mark.parametrize("folder,mode,found", [("{}", 0o755, True), ("!{}", 0o755, True), ("{}", 0o777, False),
                                               ("", 0o755, False), ("~", 0o755, False)])
@pytest.mark.parametrize("name", ["start.sh", "./start.sh"])
def test_relative_script_in_the_working_directory(tmp_path, folder, mode, found, name):
    path = _write_script(tmp_path, "vllm serve org/m\n")
    path.parent.chmod(mode)
    calls = []
    units = {"llm.service": dict(_unit(f"/bin/bash {name}", "inactive"), WorkingDirectory=folder.format(path.parent))}
    d = dv.detect(proc_root=str(tmp_path / "none"), run=_run(units, calls), probe=lambda p, **_: "")
    assert d.found is found and len(calls) == (4 if found else 3)
    assert not found or "WorkingDirectory" in calls[-1][-1]


def test_script_named_by_the_units_environment(tmp_path):
    path = _write_script(tmp_path, "vllm serve org/m\n")
    unit = _unit("/bin/bash ${SCRIPT}", "inactive", env=f"SCRIPT={path}")
    assert _detect(tmp_path / "none", units={"llm.service": unit}).unit == "llm.service"


@pytest.mark.parametrize("lines", [
    'echo "a <<EOF b"', "echo '<<EOF'", "cat <<< EOF", "cat <<<EOF", "(( X = 1 << EOF ))", "X=$((1 << EOF))"])
def test_what_is_no_here_document(lines):
    found = _launch(f"{lines}\nvllm serve org/m --port 8001\n")
    assert dv.launch_settings(found.argv, found.env)["model"] == "org/m"


@pytest.mark.parametrize("line", [">&2 echo vllm serve org/no", "> /dev/null vllm serve org/m --port 8001",
                                  "vllm serve org/m > log --port 8001"])
def test_redirections_are_left_out(line):
    assert _port_of(f"{line}\nvllm serve org/m --port 8001\n") == 8001


def test_runs_vllm_only_as_the_first_argument(capsys, monkeypatch):
    monkeypatch.setattr(dv, "runs_vllm", lambda unit: "yes")
    monkeypatch.setattr(dv, "detect", lambda *a, **kw: dv.Detection())
    dv.main(["--unit", "--runs-vllm", "--sh"])
    dv.main(["--sh", "--runs-vllm", "x"])
    out = capsys.readouterr().out
    assert "yes" not in out and out.count("VLLM_DETECTED_FOUND=false") == 2


# ---- a script that could not be followed ----

_LONG = "#!/bin/bash\nvllm serve org/m --port 8001\n" + "#" * dv._SCRIPT_BYTES


def _slow(tmp_path, body=_LONG, name="long.sh"):
    return _write_script(tmp_path, body, name)


@pytest.mark.parametrize("body,want", [
    (_LONG, "unknown"), ("#!/bin/bash\n" + "#" * dv._SCRIPT_BYTES, "no"), ("#!/bin/bash\n" + "x\n" * 40000 + "vllm", "unknown"),
    ("#!/bin/bash\n" + "x " * 3000 + "\nvllm serve org/m\n", "unknown")])
def test_runs_vllm_with_a_script_beyond_the_limits(tmp_path, body, want):
    assert _runs(tmp_path / "none", dict(_unit(str(_slow(tmp_path, body)), "inactive"), MainPID="0"), None) == want


def test_runs_vllm_when_time_runs_out_or_the_reader_fails(tmp_path, monkeypatch):
    path = _write_script(tmp_path, "#!/bin/sh\nvllm serve org/m\n")
    unit = dict(_unit(str(path), "inactive"), MainPID="0")
    with monkeypatch.context() as m:
        m.setattr(dv, "_SCRIPT_SECONDS", 0)
        assert _runs(tmp_path / "none", unit, None) == "unknown"
    with monkeypatch.context() as m:
        m.setattr(dv, "_shell_commands", lambda *_a: 1 / 0)
        assert _runs(tmp_path / "none", unit, None) == "unknown"
    with monkeypatch.context() as m:
        m.setattr(dv.os, "open", lambda *a, **kw: (_ for _ in ()).throw(PermissionError()))
        assert _runs(tmp_path / "none", unit, None) == "unknown"
    path.chmod(0o777)
    assert _runs(tmp_path / "none", unit, None) == "no"


def test_runs_vllm_by_the_process_when_the_script_is_too_long(tmp_path):
    root = tmp_path / "proc"
    _proc(root, 50, [VLLM, "serve", "org/m"], _svc("v.service"))
    assert _runs(root, dict(_unit(str(_slow(tmp_path)), user=""), MainPID="50"), None) == "yes"


@pytest.mark.parametrize("given", [True, False])
@pytest.mark.parametrize("hint", ["", "llm.service"])
@pytest.mark.parametrize("name", [VLLM, "VLLM::APIServer"])
def test_process_of_a_service_with_a_too_long_script_keeps_it(tmp_path, monkeypatch, given, hint, name):
    monkeypatch.setattr(dv.os, "geteuid", lambda: os.stat(tmp_path).st_uid)
    root = tmp_path / "proc"
    argv = [name, "serve", "org/m", "--port", "8001"] if name == VLLM else [name]
    _proc(root, 100, argv, _svc("llm.service"), uid=61234, ppid=70)
    _table(root, (8001, 61234))
    units = {"llm.service": dict(_unit(str(_slow(tmp_path))), MainPID="50")}
    d = _detect(root, 8001, hint, units=units, answers={8001: "open"}, unit_given=given)
    assert (d.pid, d.unit, d.launch, d.trusted) == (100, "llm.service", "wrapped", bool(given and hint and d.holds_port))
    assert name != VLLM or (d.port, d.holds_port) == (8001, True)


def test_process_keeps_its_unit_when_the_script_reader_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(dv, "_script_launch", lambda *_a: 1 / 0)
    path = _write_script(tmp_path, "#!/bin/sh\nvllm serve org/m\n")
    _proc(tmp_path / "proc", 100, [VLLM, "serve", "org/m"], _svc("llm.service"), ppid=70)
    d = _detect(tmp_path / "proc", units={"llm.service": dict(_unit(str(path)), MainPID="50")})
    assert (d.pid, d.unit) == (100, "llm.service")


def test_stopped_service_with_a_too_long_script_shows_only_when_configured(tmp_path):
    units = {"llm.service": _unit(str(_slow(tmp_path)), "inactive")}
    assert _detect(tmp_path / "none", units=units) == dv.Detection()
    for given in (True, False):
        d = _detect(tmp_path / "none", 8000, "llm", units=units, unit_given=given)
        assert (d.found, d.unit, d.running, d.launch, d.port, d.api_url, d.model, d.trusted) == (
            True, "llm.service", False, "wrapped", None, "", "", given)


@pytest.mark.parametrize("running", [True, False])
def test_other_scripts_do_not_use_up_the_configured_services_time(tmp_path, monkeypatch, running):
    path = _write_script(tmp_path, "#!/bin/sh\nvllm serve org/m --port 8001\n")
    if running:
        _proc(tmp_path / "proc", 100, [VLLM, "serve", "org/m", "--port", "8001"], _svc("llm.service"), ppid=70)
    monkeypatch.setattr(dv._ScriptClock, "__init__", _first_clock_is_used_up(dv._ScriptClock.__init__))
    units = {"llm.service": dict(_unit(str(path), "active" if running else "inactive"), MainPID="50")}
    d = _detect(tmp_path / "proc", None, "llm", units=units)
    assert (d.unit, d.model, d.port, d.launch) == ("llm.service", "org/m", 8001, "wrapped")


def _first_clock_is_used_up(real):
    made = []

    def init(self):
        real(self)
        self.left = 2.0 if made else 0.0
        made.append(1)
    return init


@pytest.mark.parametrize("body,port", [
    ("x && { Q=1; P=1; }", None), ("x || { Q=1\nP=1\n}", None), ("{ Q=1; P=8006; }", None),
    ("x && { Q=1; }; P=8006", None), ("x && { { P=1; }; Q=1; }", None), ("x && (Q=1; P=1)", None), ("(P=1)", None),
    ("f() { Q=1; }", 8005), ("function f { P=1; }", None), ("function f {\n  P=1\n}", None), ("function f() {\nP=1\n}", None),
    ("function f { Q=1; }", 8005), ("(cd /x && ls)\nQ=1", 8005)])
def test_groups_after_and_or_stay_conditional(body, port):
    assert _port_of(f"P=8005\n{body}\nvllm serve org/m --port $P\n") == port


@pytest.mark.parametrize("doc", ["cat <<EOF\nvllm serve org/help\nEOF", "cat <<-'E F'\nx\n\tE F", "cat > x << A\nA"])
def test_a_here_document_ends_the_reading(tmp_path, doc):
    assert _launch(f"{doc}\nvllm serve org/m --port 8001\n").unsure
    assert _port_of(f"vllm serve org/m --port 8001\n{doc}\n") == 8001
    path = _write_script(tmp_path, f"#!/bin/sh\n{doc}\nvllm serve org/m\n")
    assert _runs(tmp_path / "none", dict(_unit(str(path), "inactive"), MainPID="0"), None) == "unknown"


def test_a_variable_that_is_set_once_or_to_the_same_value_is_known():
    assert _port_of("P=8005\nP=8005\nvllm serve org/m --port $P\n") == 8005
    assert _port_of("P=8005\nvllm serve org/m --port $P\n", env={"P": "1"}) == 8005


def test_a_subshell_and_a_function_end_where_they_close():
    assert _port_of("(cd /x && ls)\nP=8005\nvllm serve org/m --port ${P:-8001}\n") == 8005
    assert _port_of("x && (y)\nP=8005\nvllm serve org/m --port $P\n") == 8005
    assert _port_of("x && (y) && P=8005\nvllm serve org/m --port $P\n") is None
    launch = _launch("function setup {\n  export VLLM_API_KEY=other\n}\nvllm serve org/m\n")
    assert dv.find_key(launch.argv, launch.env) == ""


def test_eval_that_starts_vllm():
    assert _port_of("eval exec vllm serve org/m --port 8001\n") == 8001
    assert _port_of("P=1; eval vllm serve org/m --port '$P'\n") is None


@pytest.mark.parametrize("first,want", [("#!/bin/bash", "unknown"), ("\x7fELF", "no")])
def test_runs_vllm_with_a_script_too_large_to_search(tmp_path, first, want):
    path = _slow(tmp_path, f"{first}\n" + "#" * dv._SEARCH_BYTES + "\nvllm serve org/m\n")
    assert _runs(tmp_path / "none", dict(_unit(str(path), "inactive"), MainPID="0"), None) == want


# ---- rootless Docker, slirp4netns and Podman without its own cgroup ----

ROOTLESS_DOCKER = ROOTLESS.replace("libpod-0123", "docker-0123")


def _rootless_docker(root, *published, proxy_uid=1000, driver="rootlesskit"):
    """Rootless Docker with a vLLM on container port 8000; published are (host port, container address, its port)."""
    _rootless(root, ip="172.17.0.2", listeners=[(p, 1000, ip) for p, _, _ in published for ip in ("0.0.0.0", "::")])
    (root / "100" / "cgroup").write_text(ROOTLESS_DOCKER)
    _proc(root, 80, ["rootlesskit", "--state-dir=/run/user/1000/dockerd-rootless", "dockerd-rootless.sh"], uid=1000)
    if driver == "slirp4netns":
        _proc(root, 81, ["slirp4netns", "--mtu", "65520", "-r", "3", "85", "tap0"], uid=1000)
    pid = 40
    for host, ip, port in published:
        for host_ip in ("0.0.0.0", "::") if proxy_uid is not None else ():
            _proc(root, pid, ["/usr/bin/rootlesskit-docker-proxy", "-proto", "tcp", "-host-ip", host_ip, "-host-port",
                              str(host), "-container-ip", ip, "-container-port", str(port)], uid=proxy_uid)
            _proc(root, pid + 1, ["docker-proxy", "-container-ip", ip, "-container-port", str(port), "-host-ip",
                                  "127.0.0.1" if driver == "rootlesskit" else "10.0.2.100", "-host-port", str(host),
                                  "-proto", "tcp"], uid=proxy_uid, ppid=pid)
            pid += 2


@pytest.mark.parametrize("driver", ["rootlesskit", "slirp4netns"])
@pytest.mark.parametrize("answer", ["key", "unclear", ""])
def test_rootless_docker_with_a_published_port(tmp_path, monkeypatch, driver, answer):
    monkeypatch.setattr(dv.os, "geteuid", lambda: 1000)
    _rootless_docker(tmp_path, (8001, "172.17.0.2", 8000), (8002, "172.17.0.3", 8000), driver=driver)
    d, asked = _ask_at(tmp_path, {("127.0.0.1", 8001): answer, ("127.0.0.1", 8002): "open"})
    assert (d.pid, d.container, d.api_url, d.identified) == (100, True, "http://127.0.0.1:8001", answer == "key")
    assert (d.holds_port, d.trusted, asked) == (True, True, [("127.0.0.1", 8001)])
    monkeypatch.setattr(dv.os, "geteuid", lambda: 1001)
    d, _asked = _ask_at(tmp_path, {("127.0.0.1", 8001): answer})
    assert (d.port, d.holds_port, d.trusted) == (8001, True, False)


def test_rootless_docker_port_held_by_someone_else(tmp_path):
    _rootless_docker(tmp_path, (8001, "172.17.0.2", 8000))
    _table(tmp_path, (8001, 1001))
    d, _asked = _ask_at(tmp_path, {("127.0.0.1", 8001): "open"})
    assert (d.port, d.holds_port) == (None, False)


def test_proxies_of_other_users_do_not_count(tmp_path):
    _rootless_docker(tmp_path, (8001, "172.17.0.2", 8000), proxy_uid=1001)
    _table(tmp_path, (8001, 1001))
    assert _ask_at(tmp_path, {("127.0.0.1", 8001): "open"})[0].port is None
    (tmp_path / "100" / "cgroup").write_text(DOCKER)
    assert _ask_at(tmp_path, {("127.0.0.1", 8001): "open"})[0].port is None


@pytest.mark.parametrize("driver", ["rootlesskit", "slirp4netns"])
def test_rootless_docker_without_a_proxy_process(tmp_path, driver):
    _rootless_docker(tmp_path, (8001, "172.17.0.2", 8000), proxy_uid=None, driver=driver)
    d, _asked = _ask_at(tmp_path, {("127.0.0.1", 8001): "open"})
    assert (d.pid, d.port, d.holds_port) == (100, 8001, True)


def test_unpublished_rootless_container_has_no_port(tmp_path):
    _rootless_docker(tmp_path, (8001, "172.17.0.3", 80))
    _proc(tmp_path, 300, [VLLM, "serve", "org/plain"], uid=1000)
    _table(tmp_path, (8001, 1000), (8000, 1000))
    answers = {("127.0.0.1", 8001): "open", ("127.0.0.1", 8000): "open"}
    d, asked = _ask_at(tmp_path, answers)
    assert (d.pid, d.container, asked) == (300, False, [("127.0.0.1", 8000)])
    shutil.rmtree(tmp_path / "300")
    _table(tmp_path, (8001, 1000))
    d, asked = _ask_at(tmp_path, answers)
    assert (d.pid, d.port, asked) == (100, None, [])


def _slirp(root, pid, name, *inodes):
    _proc(root, pid, ["/usr/bin/slirp4netns", "--disable-host-loopback", "--mtu=65520", "-c", "-r", "3",
                      "--netns-type=path", f"/run/user/1000/netns/{name}", "tap0"], uid=1000)
    if inodes:
        (root / str(pid) / "fd").mkdir()
    for i, inode in enumerate(inodes):
        (root / str(pid) / "fd" / str(i)).symlink_to(f"socket:[{inode}]")


def test_podman_with_the_slirp4netns_port_handler(tmp_path):
    _rootless(tmp_path, ip="10.0.2.100", listeners=[(8001, 1000)])
    _slirp(tmp_path, 90, "netns-1")
    d, _asked = _ask_at(tmp_path, {("127.0.0.1", 8001): "key"})
    assert (d.pid, d.api_url, d.holds_port) == (100, "http://127.0.0.1:8001", True)


def test_slirp4netns_is_tied_to_its_container(tmp_path):
    for pid, name in ((100, "n1"), (200, "n2")):
        _rootless(tmp_path, pid, ip="10.0.2.100", listeners=[(8001, 1000), (8002, 1000)])
        _slirp(tmp_path, pid - 10, name, 9000 if pid == 100 else 9001)
        _netns(tmp_path, pid, f"/run/user/1000/netns/{name}")
    for pid, other in ((100, "n2"), (200, "n1")):
        (tmp_path / str(pid + 1) / "root/run/user/1000/netns" / other).write_text("")
    both = {("127.0.0.1", 8001): "open", ("127.0.0.1", 8002): "open"}
    for hint, pid in ((8001, 100), (8002, 200)):
        d, _asked = _ask_at(tmp_path, both, hint)
        assert (d.pid, d.port, d.holds_port) == (pid, hint, True)
    (tmp_path / "200" / "cmdline").write_bytes(b"other\0")
    (tmp_path / "90" / "fd" / "0").unlink()
    d, asked = _ask_at(tmp_path, both, 8002)
    assert (d.pid, d.port, asked) == (100, None, [])


SCOPE = "0::/user.slice/user-1000.slice/session-21.scope\n"


def _cgroupfs(root, cgroup=SCOPE):
    """Rootless Podman without its own cgroup, published on 8001 through pasta."""
    _rootless(root, listeners=[(8001, 1000)])
    (root / "100" / "cgroup").write_text(cgroup)
    _pasta(root, 90, "8001-8001:8000-8000")


def test_podman_without_its_own_cgroup_is_a_container(tmp_path, monkeypatch):
    monkeypatch.setattr(dv.os, "geteuid", lambda: 1000)
    _cgroupfs(tmp_path)
    d, _asked = _ask_at(tmp_path, {("127.0.0.1", 8001): "key"})
    assert (d.pid, d.container, d.unit, d.port, d.listen) == (100, True, "", 8001, "")
    assert (d.identified, d.holds_port, d.trusted) == (True, True, True)
    monkeypatch.setattr(dv.os, "geteuid", lambda: 1001)
    assert _ask_at(tmp_path, {("127.0.0.1", 8001): "key"})[0].trusted is False


@pytest.mark.parametrize("cgroup", [_svc("v.service"), _svc("cron.service"),
                                    SCOPE.replace("session-21.scope", "user@1000.service/app.slice/v.service")])
def test_service_with_a_private_network_is_no_container(tmp_path, cgroup):
    _cgroupfs(tmp_path, cgroup)
    units = {"v.service": _unit(f"{VLLM} serve org/m")} if cgroup == _svc("v.service") else {
        "cron.service": dict(_unit("/usr/sbin/cron"), MainPID="1")}
    d, _asked = _ask_at(tmp_path, {}, units=units)
    assert (d.pid, d.container) == (100, False)


@pytest.mark.parametrize("missing", ["100", ""])
def test_process_whose_network_cannot_be_compared_is_no_container(tmp_path, missing):
    _cgroupfs(tmp_path)
    (tmp_path / missing / "net" / "tcp").unlink()
    assert _ask_at(tmp_path, {})[0].container is False


def test_hand_started_process_on_this_network_is_no_container(tmp_path):
    _cgroupfs(tmp_path)
    (tmp_path / "100" / "net" / "tcp").unlink()
    os.link(tmp_path / "net" / "tcp", tmp_path / "100" / "net" / "tcp")
    assert _ask_at(tmp_path, {})[0].container is False


# ---- start commands that hide what they run ----

_HIDDEN = ["docker compose up", "docker start -a vllm", "podman start -a vllm-openai", "docker-compose up", "podman-compose up",
           "docker exec x run", "docker run --rm $IMAGE", "docker run --gpus all localhost/my-vllm:1", "docker run --rm -it",
           "python3 /opt/llm/serve.py", "python -m my.server", "node server.js", "uv run serve.py",
           "conda run -n x python serve.py", "env X=1 /opt/run", "nohup /opt/run", "sudo -u x /opt/run", "runuser -u x /opt/run",
           "su x -c /opt/run", "tini -- /opt/run"]
_SHOWN = ["docker run --rm -p 80:80 nginx:latest", "docker run --name vllm someother/image", "podman run -d someother/image serve",
          "docker run --name=vllm -e A=b -it nginx vllm", "sshd -D", "cron -f", "nginx -g vllm", "tail -f /var/log/vllm"]


@pytest.mark.parametrize("cmd,want", [(c, "unknown") for c in _HIDDEN] + [(c, "no") for c in _SHOWN])
@pytest.mark.parametrize("how", ["direct", "script", "bash -c"])
def test_runs_vllm_with_a_command_that_may_hide_it(tmp_path, cmd, want, how):
    start = f"/usr/bin/{cmd}"
    if how == "script":
        start = str(_write_script(tmp_path, f"#!/bin/sh\nset -e\ncd /srv && exec {cmd}\n"))
    elif how == "bash -c":
        start = f"/bin/bash -c exec {cmd}"
    assert _runs(tmp_path / "none", dict(_unit(start, "inactive"), MainPID="0"), None) == want


@pytest.mark.parametrize("cmd", ["/usr/bin/docker compose up", "/usr/bin/python3 /opt/llm/serve.py"])
def test_runs_vllm_sees_the_process_behind_a_hidden_command(tmp_path, cmd):
    _proc(tmp_path, 50 if "python" in cmd else 100, [VLLM, "serve", "org/m"], _svc("v.service"), ppid=50)
    assert _runs(tmp_path, dict(_unit(cmd, user=""), MainPID="50"), None) == "yes"


@pytest.mark.parametrize("first,mode,want", [
    ("#!/usr/bin/python3", 0o755, "unknown"), ("#!/usr/bin/env node", 0o755, "unknown"),
    ("#!/usr/bin/python3", 0o777, "no"), ("#!/bin/sh", 0o755, "no"), ("plain text", 0o755, "no")])
def test_runs_vllm_with_a_program_of_an_interpreter(tmp_path, first, mode, want):
    path = _write_script(tmp_path, f"{first}\nstart()\n", "serve", mode)
    assert _runs(tmp_path / "none", dict(_unit(str(path), "inactive"), MainPID="0"), None) == want


@pytest.mark.parametrize("line,want", [("{} x", "unknown"), ("bash {}", "unknown"), ("$RUN x", "unknown"),
                                       ("RUN=/usr/bin/true; $RUN x", "no"), ("echo docker compose up", "no")])
def test_runs_vllm_with_a_script_that_calls_something_else(tmp_path, line, want):
    inner = _write_script(tmp_path, "#!/bin/sh\nvllm serve org/m\n", "inner.sh")
    path = _write_script(tmp_path, f"#!/bin/sh\n{line.format(inner)}\n")
    assert _runs(tmp_path / "none", dict(_unit(str(path), "inactive"), MainPID="0"), None) == want


# ---- a vLLM outside the container on the same port ----

@pytest.mark.parametrize("uid", [1000, 1001])
@pytest.mark.parametrize("readable", [True, False])
def test_host_network_container_keeps_its_port_beside_a_look_alike(tmp_path, uid, readable):
    _proc(tmp_path, 100, ["python3", VLLM, "serve", "org/m"], ROOTLESS, uid=1000)
    _ip_table(tmp_path, 100, *HOST_IPS)
    _ip_table(tmp_path, "", *HOST_IPS)
    _proc(tmp_path, 300, [VLLM, "serve", "org/fake"], uid=uid)
    _table(tmp_path, (8000, 1000))
    if readable:
        _fds(tmp_path, 100, 0)
        _fds(tmp_path, 300)
    procs = dv._scan(str(tmp_path), _run(), open, "", True, dv._ScriptClock())[0]
    now = dv._Pass(None, [], [], str(tmp_path), lambda p, **_: "open")
    now.rootless, now.plain = procs[:1], {8000: procs[1:]}
    det, answer = now.from_proc(procs[0])
    assert (det.pid, det.port, det.holds_port, answer) == (100, 8000, True, "open")


@pytest.mark.parametrize("uid,fds,port", [
    (1001, None, 8000), (1000, (), 8000), (1000, (0,), None), (1000, None, None)],
    ids=["another user", "does not hold it", "holds it", "its user holds it"])
def test_isolated_container_loses_only_a_port_a_plain_vllm_holds(tmp_path, uid, fds, port):
    _rootless(tmp_path, ip="10.89.0.2", listeners=[(8000, 1000)])
    _proc(tmp_path, 300, [VLLM, "serve", "org/plain"], uid=uid)
    if fds is not None:
        _fds(tmp_path, 300, *fds)
    d, _asked = _ask_at(tmp_path, {("127.0.0.1", 8000): "open"})
    assert (d.pid, d.port) == ((100, 8000) if port else (300, 8000))


# ---- does a service run llama-server ----

LLAMA = "/usr/local/llama-server/llama-server"


def _runs_llama(root, unit, name="l.service"):
    return dv.runs_llama(name, proc_root=str(root), run=_run({"l.service": unit} if unit else {}))


def _stopped(cmd, **over):
    return dict(_unit(cmd, "inactive"), MainPID="0", **over)


@pytest.mark.parametrize("cmd,want", [
    (f"{LLAMA} --models-preset /etc/p.ini --metrics", "yes"), (f"{LLAMA} -m /m/a.gguf", "yes"),
    ("/usr/bin/env CUDA_VISIBLE_DEVICES=0 llama-server -m x", "yes"),
    ("/usr/bin/env -u HOME LANG=C -- llama-server -m x", "yes"),
    ("/usr/bin/numactl --interleave=all --membind 0 /opt/l/llama-server", "yes"),
    ("/usr/bin/taskset -c 0-7 /opt/l/llama-server", "yes"), ("/usr/bin/taskset ff llama-server", "yes"),
    ("/usr/bin/chrt -f 50 nice -n -5 llama-server", "yes"), ("/usr/bin/ionice -c 2 -n 0 llama-server", "yes"),
    ("/bin/bash -c exec llama-server -m x", "yes"), ("/bin/sh -c cd /srv && X=1 ./llama-server -m x 2>&1", "yes"),
    ("/opt/llama-server-cuda -m x", "no"), ("/opt/llama.cpp/server -m x", "no"), ("/usr/bin/llama-cli -m x", "no"),
    ("/usr/bin/other -D", "no"), ("/usr/sbin/nginx -c /etc/nginx/llama-server", "no"),
    ("/usr/bin/tail -f /var/log/llama-server", "no"), ("/usr/bin/env cat /etc/llama-server", "no"),
    ("/usr/bin/env -u llama-server cat", "no"), ("/usr/bin/env -S cat /etc/llama-server", "no"),
    ("/usr/bin/numactl --membind 0 cat llama-server", "no"), ("/usr/bin/nice", "no"),
    ("/bin/sh -c cat /etc/x >> /var/log/llama-server", "no"), ("/bin/sh -c command -v llama-server", "no"),
    ("/usr/bin/docker run --rm ghcr.io/ggml-org/llama.cpp:server llama-server -m x", "no"),
    ("/usr/bin/podman run llama-server", "no"), ("/usr/bin/python3 /opt/llama-server", "no"),
    ("/usr/bin/sudo -u ai llama-server", "no"), (f"{VLLM} serve org/m", "no")])
@pytest.mark.parametrize("name", ["l.service", "l"])
def test_runs_llama_by_its_start_command(tmp_path, cmd, want, name):
    assert _runs_llama(tmp_path, _stopped(cmd), name) == want


def test_runs_llama_reads_the_program_systemd_starts(tmp_path):
    unit = _stopped(LLAMA)
    unit["ExecStart"] = "{ path=/usr/bin/other ; argv[]=llama-server -D ; ignore_errors=no ; start_time=[n/a] }"
    assert _runs_llama(tmp_path, unit) == "no"


@pytest.mark.parametrize("mode,body,want", [
    (0o755, "BIN=/opt/llama/build/bin\nexec \"$BIN/llama-server\" -m x", "yes"),
    (0o755, "set -e\ncd /srv && nohup ./llama-server --port 9931 &", "yes"),
    (0o755, "SERVER=/opt/llama-server\nexec $SERVER -m x", "yes"),
    (0o755, "exec -a llama-server /usr/bin/other", "no"),
    (0o755, "command -v llama-server || exit 1\nexec /opt/run", "no"),
    (0o755, "pkill llama-server\necho starting llama-server\nexec /opt/other", "no"),
    (0o755, "exec sudo -u ai llama-server", "no"), (0o755, "docker run img llama-server", "no"),
    (0o777, "exec llama-server -m x", "no")])
def test_runs_llama_by_its_script(tmp_path, mode, body, want):
    path = _write_script(tmp_path, f"#!/bin/sh\n{body}\n", mode=mode)
    assert _runs_llama(tmp_path / "none", _stopped(str(path))) == want


def _llama_proc(root, pid, exe, cgroup=None, uid=1001, ppid=1, argv=("run",)):
    _proc(root, pid, list(argv), cgroup or _svc("l.service"), uid=uid, ppid=ppid)
    (Path(root) / str(pid) / "exe").symlink_to(exe)


@pytest.mark.parametrize("pid,ppid,uid,want", [
    (50, 1, 1001, "yes"), (100, 50, 1001, "yes"), (100, 50, 0, "yes"),
    (100, 60, 1001, "no"), (100, 1, 1001, "no"), (100, 50, 1002, "no")],
    ids=["main process", "child", "root's child", "grandchild", "only in the cgroup", "another user"])
def test_runs_llama_by_its_main_process(tmp_path, monkeypatch, pid, ppid, uid, want):
    monkeypatch.setattr(dv, "_user_uid", lambda _user: 1001)
    _llama_proc(tmp_path, pid, LLAMA, uid=uid, ppid=ppid)
    unit = dict(_unit("/opt/missing.sh"), MainPID="50")
    assert _runs_llama(tmp_path, unit) == want
    assert _runs_llama(tmp_path, dict(unit, MainPID="0")) == "no"


@pytest.mark.parametrize("exe,argv,cgroup,want", [
    (LLAMA + " (deleted)", ["run"], None, "yes"), ("/usr/bin/python3.12", ["llama-server"], None, "no"),
    ("/opt/llama-server-cuda", [LLAMA], None, "no"), (LLAMA, ["run"], DOCKER, "no"),
    (LLAMA, ["run"], "0::/system.slice/l.service/libpod-payload-0123\n", "no")])
def test_runs_llama_by_the_program_file_of_the_process(tmp_path, exe, argv, cgroup, want):
    _llama_proc(tmp_path, 50, exe, cgroup, uid=0, argv=argv)
    assert _runs_llama(tmp_path, dict(_unit("/opt/missing.sh", user=""), MainPID="50")) == want


def test_runs_llama_without_a_readable_program_file(tmp_path):
    _proc(tmp_path, 50, [LLAMA], _svc("l.service"))
    assert _runs_llama(tmp_path, dict(_unit("/opt/missing.sh", user=""), MainPID="50")) == "no"


@pytest.mark.parametrize("name,want", [
    ("gone.service", "missing"), ("gone", "missing"), ("", "no"), ("-x", "no"), ("../l", "no"), ("l@.service", "no"),
    ("l.service;x", "no"), ("llm-systems-agent", "no"), ("llm-systems-agent.service", "no")])
def test_runs_llama_for_other_names(tmp_path, name, want):
    run = _run({"l.service": _unit(LLAMA), "llm-systems-agent.service": _unit(LLAMA)})
    assert dv.runs_llama(name, proc_root=str(tmp_path), run=run) == want


def test_runs_llama_is_no_for_a_masked_service(tmp_path):
    assert _runs_llama(tmp_path, _stopped(LLAMA, LoadState="masked")) == "no"


def test_runs_llama_is_unknown_only_when_the_check_could_not_run(tmp_path, monkeypatch):
    def fails(*_a, **_kw):
        raise FileNotFoundError("systemctl")
    assert dv.runs_llama("l", proc_root=str(tmp_path), run=fails) == "unknown"
    assert dv.runs_llama("l", run=lambda c, **_: subprocess.CompletedProcess(c, 1, stdout="", stderr="")) == "unknown"
    assert _runs_llama(tmp_path, _unit("/opt/missing.sh")) == "unknown"
    path = _write_script(tmp_path, "#!/bin/sh\nllama-server -m x\n")
    with monkeypatch.context() as m:
        m.setattr(dv, "_SCRIPT_SECONDS", 0)
        assert _runs_llama(tmp_path / "none", _stopped(str(path))) == "unknown"
    with monkeypatch.context() as m:
        m.setattr(dv, "_unit_launch", lambda *_a: 1 / 0)
        assert _runs_llama(tmp_path, _unit(LLAMA)) == "unknown"


@pytest.mark.parametrize("body", ["#!/bin/bash\n" + "x\n" * 40000 + "llama-server", "#!/bin/bash\ncat <<X\nllama-server\nX\n",
                                  "#!/bin/bash\n" + "x " * 3000 + "\nllama-server -m x\n"],
                         ids=["too long", "here-document", "too many words"])
def test_runs_llama_with_a_script_that_cannot_be_followed(tmp_path, body):
    assert _runs_llama(tmp_path / "none", _stopped(str(_write_script(tmp_path, body)))) == "no"


@pytest.mark.parametrize("args", [["--runs-llama", "x.service"], ["--runs-llama=x.service"]])
def test_runs_llama_option(capsys, monkeypatch, args):
    monkeypatch.setattr(dv, "runs_llama", lambda unit: f"asked {unit}")
    assert dv.main(args) == 0 and capsys.readouterr().out == "asked x.service\n"


def test_runs_llama_option_without_a_name():
    res = subprocess.run([sys.executable, "-I", str(_INSTALL / "detect_vllm.py"), "--runs-llama"],
                         capture_output=True, text=True, timeout=60)
    assert (res.returncode, res.stdout) == (0, "no\n")
