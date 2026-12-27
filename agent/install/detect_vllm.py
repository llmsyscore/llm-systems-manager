#!/usr/bin/env python3
"""Detect a vLLM server, its systemd unit or container, and its settings (stdlib only).

CLI: detect_vllm.py [--port N] [--unit U] [--json | --sh]; always exits 0.
"""
from __future__ import annotations

import contextlib
import dataclasses
import http.client
import ipaddress
import json
import os
import pwd
import re
import shlex
import socket
import string
import subprocess
import sys
import threading
import time
from typing import NamedTuple, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from detect_llama import (  # noqa: E402
    _exec_argv, _exec_path, _process_user, _read, _systemctl_show, _unit_env, _unit_from_cgroup, flag_value)
from detect_lms import _Parser, _socket_inodes  # noqa: E402

_DEFAULT_PORT = 8000
_LOCALHOST = "127.0.0.1"
_PASS_SECONDS = 5.0
_KEY_FLAGS = ("--api-k", "--api-ke")
_MAX_OTHERS = 20
_AGENT_UNITS = ("llm-systems-agent.service",)
_VLLM = ("open", "key")
_WILDCARDS = ("0.0.0.0", "::")
_SHELLS = ("sh", "bash", "dash", "zsh", "ksh")
_PASTA = ("pasta", "pasta.avx2")
_ROOTLESSPORT = "rootlessport"
_CONTAINER_CMDS = ("docker", "podman", "nerdctl")
_LIST_FLAGS = (
    "--api-key", "--served-model-name", "--lora-modules", "--logits-processors", "--ignore-patterns",
    "--collect-detailed-traces", "--cudagraph-capture-sizes", "--allowed-media-domains", "--masked-token-ids",
    "--numa-bind-nodes", "--numa-bind-cpus", "--device-ids", "--cpu-offload-params", "--offload-params",
    "--lora-target-modules", "--kv-cache-dtype-skip-layers")
_SWITCH_RE = re.compile(
    r"--(?:enable-|disable-(?!access-log-for-endpoints)|no-|trust-remote-code$|enforce-eager$)")
_PYTHON_RE = re.compile(r"python[0-9.]*")
_OPERATOR_RE = re.compile(r"[();<>|&]+")
_VAR_RE = re.compile(r"\$(?:\w+|\{\w+\})")
_CONTAINER_RE = re.compile(
    r"/(?:docker|libpod|cri-containerd)-[^/]*\.scope(?:/|$)|/libpod-payload-|/docker/", re.M)
_USER_CGROUP_RE = re.compile(r"/user\.slice/|user@")
_USER_UID_RE = re.compile(r"user[-@]([0-9]+)\.(?:slice|service)")
_IMAGE_RE = re.compile(
    r"(?:[^/.\s=-][^\s=]*(?<!:)/vllm[\w.-]*(?::[\w.-]+)?|vllm[\w.-]*:[\w.-]+)(?:@sha256:\w+)?")
_PASTA_MAP_RE = re.compile(r"([0-9]{1,5})(?:-([0-9]{1,5}))?(?::([0-9]{1,5})(?:-[0-9]{1,5})?)?")
_EVERY_PORT = (1, 65535, 1)
_HELPER_ARGV_RE = re.compile(
    r"argv\[\]=\S+\s+(?:-m\s+vllm(?:[\s.]|$)|\S*/vllm(?:\s|$))", re.ASCII)


@dataclasses.dataclass
class Detection:
    found: bool = False
    running: bool = False
    pid: Optional[int] = None
    process_user: str = ""
    unit: str = ""
    unit_path: str = ""
    unit_user: str = ""
    unit_state: str = ""
    container: bool = False
    host: str = ""
    port: Optional[int] = None
    api_url: str = ""
    stable_url: bool = False
    model: str = ""
    config_file: str = ""
    needs_key: bool = False
    launch: str = ""
    identified: bool = False
    trusted: bool = False
    candidates: list = dataclasses.field(default_factory=list)


class _UnitLaunch(NamedTuple):
    """A unit's vLLM start command with variables expanded, its environment and the helper's verdict."""
    argv: list
    env: dict
    direct: bool


class _Listener(NamedTuple):
    """One listening TCP socket."""
    ip: str
    port: int
    uid: int
    inode: str


class _NetHelper(NamedTuple):
    """A process that forwards host ports to a rootless container: pasta or rootlessport."""
    pid: int
    uid: int
    argv: list


class _Proc(NamedTuple):
    """One vLLM server process with the unit or container that holds it."""
    pid: int
    uid: int
    argv: list
    env: dict
    unit: str
    props: dict
    container: bool
    rootless: bool
    direct: bool
    trusted: bool
    own_unit: bool


# ---- command lines ----

def _base(word: str) -> str:
    return word.rsplit("/", 1)[-1]


def _port(text: str) -> Optional[int]:
    """A port number from 1 to 65535, or None."""
    return int(text) if re.fullmatch(r"[0-9]{1,5}", text) and 0 < int(text) < 65536 else None


def _helper_accepts(exec_start: str) -> bool:
    """The root helper's rule for a vLLM unit, applied to systemctl's ExecStart text."""
    m = re.search(r"path=(\S+)", exec_start, re.ASCII)
    exe = _base(m.group(1)) if m else ""
    return exe == "vllm" or bool(_PYTHON_RE.fullmatch(exe) and _HELPER_ARGV_RE.search(exec_start))


def is_direct_launch(argv: list) -> bool:
    """True when the root helper accepts this start command as a vLLM unit."""
    return bool(argv) and _helper_accepts(f"path={argv[0]} ; argv[]={' '.join(argv)} ;")


def _module_args(module: str, rest: list) -> Optional[list]:
    """Server arguments after `-m module`, or None when the module is not a vLLM server."""
    if module != "vllm" and not module.startswith("vllm."):
        return None
    if rest[:1] == ["serve"]:
        return rest[1:]
    return rest if module.endswith(("_server", "_server.entry")) else None


def _server_args(argv: list) -> Optional[list]:
    """Server arguments when argv itself is vllm or a python running it, else None."""
    if not argv:
        return None
    if _base(argv[0]) == "vllm":
        return argv[2:] if argv[1:2] == ["serve"] else None
    if not _base(argv[0]).startswith("python"):
        return None
    i = 1
    while i < len(argv):
        word = argv[i]
        if word == "-m":
            return _module_args(argv[i + 1], argv[i + 2:]) if i + 1 < len(argv) else None
        if word == "-c":
            return None
        if not word.startswith("-"):
            return argv[i + 2:] if _base(word) == "vllm" and argv[i + 1:i + 2] == ["serve"] else None
        i += 2 if word in ("-W", "-X") else 1
    return None


def _wrapped_args(argv: list) -> Optional[tuple]:
    """(server arguments, in a container) of a vLLM launch anywhere in argv, else None."""
    container = False
    for i, word in enumerate(argv):
        rest = argv[i + 1:]
        args = None
        if _base(word) == "vllm" and rest[:1] == ["serve"]:
            args = rest[1:]
        elif word == "-m" and rest:
            args = _module_args(rest[0], rest[1:])
        elif container and _IMAGE_RE.fullmatch(word):
            args = rest[1:] if rest[:1] == ["serve"] else rest
        if args is not None:
            end = next((n for n, a in enumerate(args) if _OPERATOR_RE.fullmatch(a)), len(args))
            return args[:end], container
        container = container or _base(word) in _CONTAINER_CMDS
    return None


def _find_args(argv: list) -> Optional[tuple]:
    """(server arguments, in a container) of a direct or wrapped vLLM launch, else None."""
    args = _server_args(argv)
    return (args, False) if args is not None else _wrapped_args(argv)


def _flag_words(argv: list) -> list:
    """The launch's server arguments with flag names in their full, dashed form."""
    found = _find_args(argv)
    out = []
    for word in (found[0] if found else argv[1:]):
        if word.startswith("--"):
            name, sep, value = word.partition("=")
            name = name.replace("_", "-")
            word = ("--api-key" if name in _KEY_FLAGS else name) + sep + value
        out.append(word)
    return out


def _flag(words: list, name: str) -> str:
    """A flag's value, or '' when it is missing, another flag or an unresolved variable."""
    value = flag_value(words, name)
    return "" if value.startswith("-") or _VAR_RE.search(value) else value


def _late_model(words: list) -> str:
    """A model name given after other flags, skipping the values that belong to those flags."""
    flag = ""
    taken = False
    for word in words:
        if word.startswith("-"):
            flag, taken = word, "=" in word or bool(_SWITCH_RE.match(word))
        elif flag in _LIST_FLAGS:
            continue
        elif not taken:
            taken = True
        elif "=" not in word:
            return "" if _VAR_RE.search(word) else word
    return ""


def _model(words: list) -> str:
    served = _flag(words, "--served-model-name")
    if served:
        return served
    if words and not words[0].startswith("-"):
        return "" if _VAR_RE.search(words[0]) else words[0]
    return _flag(words, "--model") or _late_model(words)


def launch_settings(argv: list, env: dict) -> dict:
    """host, port, model, config_file and has_key from an expanded command line and its environment."""
    words = _flag_words(argv)
    port: Optional[int] = _DEFAULT_PORT
    if any(w == "--port" or w.startswith("--port=") for w in words):
        port = _port(_flag(words, "--port"))
    return {"host": _flag(words, "--host"), "port": port, "model": _model(words),
            "config_file": _flag(words, "--config"), "has_key": bool(find_key(argv, env))}


def find_key(argv: list, env: dict) -> str:
    """The API key from the last --api-key, else VLLM_API_KEY; '' when there is none."""
    words = _flag_words(argv)
    last = max((i for i, w in enumerate(words) if w.split("=", 1)[0] == "--api-key"), default=len(words))
    key = flag_value(words[last:], "--api-key") or env.get("VLLM_API_KEY", "")
    if not key:
        key = next((w.split("=", 1)[1] for w in argv if w.startswith("VLLM_API_KEY=")), "")
    return "" if key.startswith("--") or _VAR_RE.fullmatch(key) else key


def _uses_tls(argv: list) -> bool:
    words = _flag_words(argv)
    return bool(flag_value(words, "--ssl-certfile") or flag_value(words, "--ssl-keyfile"))


# ---- systemd units ----

def _split(text: str, shell: bool = False) -> list:
    """Words of a command line; shell operators become words of their own when shell is set."""
    try:
        if not shell:
            return shlex.split(text)
        lex = shlex.shlex(text, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""
        return list(lex)
    except ValueError:
        return text.split()


def _expand(argv: list, env: dict) -> list:
    """argv with $X and ${X} replaced; a word that is only $X is split into several words."""
    out = []
    for word in argv:
        name = word[1:]
        if word.startswith("$") and name.isidentifier() and name in env:
            out.extend(_split(env[name]))
        else:
            out.append(string.Template(word).safe_substitute(env))
    return out


def _show(unit: str, run) -> dict:
    """The unit's properties, with every ExecStart line kept and joined by newlines."""
    texts = []

    def keep(*args, **kwargs):
        res = run(*args, **kwargs)
        texts.append(getattr(res, "stdout", "") or "")
        return res

    props = _systemctl_show(unit, keep)
    lines = re.findall(r"^ExecStart=(.+)$", "\n".join(texts), re.M)
    if lines:
        props["ExecStart"] = "\n".join(lines)
    return props


def _unit_launch(props: dict, read=open) -> Optional[_UnitLaunch]:
    """The unit's first start command that runs a vLLM server, or None."""
    exec_start = props.get("ExecStart", "")
    if props.get("LoadState") != "loaded" or "vllm" not in exec_start.lower():
        return None
    env = _unit_env(props, read)
    for line in exec_start.splitlines():
        m = re.search(r"argv\[\]=(.*?) ; ignore_errors=", line)
        path = _exec_path(line).split()[:1]
        words = _split(m.group(1) if m else _exec_argv(line), bool(path) and _base(path[0]) in _SHELLS)
        argv = _expand(path + words[1:] if path else words, env)
        if _find_args(argv):
            return _UnitLaunch(argv, env, _helper_accepts(exec_start))
    return None


def _systemctl(args: list, run) -> str:
    try:
        res = run(["systemctl", *args], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return ""
    return getattr(res, "stdout", "") or ""


def _vllm_unit_names(run) -> list:
    """Services whose start command mentions vllm, from unit files and units in memory."""
    listed = _systemctl(["list-unit-files", "--type=service", "--no-legend", "--plain"], run)
    listed += "\n" + _systemctl(["list-units", "--all", "--type=service", "--no-legend", "--plain"], run)
    words = [ln.split()[0] for ln in listed.splitlines() if ln.split()]
    names = list(dict.fromkeys(w for w in words if w.endswith(".service") and "@." not in w))
    if not names:
        return []
    out = []
    for block in _systemctl(["show", "-p", "Id,ExecStart", "--", *names], run).split("\n\n"):
        m = re.search(r"^Id=(.+)$", block, re.M)
        if m and re.search(r"^ExecStart=.*vllm", block, re.M | re.I):
            out.append(m.group(1))
    return list(dict.fromkeys(out))


def _unit_name(hint: str) -> str:
    """The configured unit name with its suffix, or '' when it is not a unit name."""
    if not re.fullmatch(r"[A-Za-z0-9][\w.@:\\-]*", hint or ""):
        return ""
    return hint if hint.endswith(".service") else hint + ".service"


def _user_uid(user: str) -> int:
    """The uid of a unit's User= value, root when it is empty, -1 when it is unknown."""
    if not user or user.isdigit():
        return int(user or 0)
    try:
        return pwd.getpwnam(user).pw_uid
    except KeyError:
        return -1


def _set_unit(det: Detection, unit: str, props: dict) -> None:
    det.unit = unit
    det.unit_path = props.get("FragmentPath", "")
    det.unit_user = props.get("User", "")
    det.unit_state = props.get("ActiveState", "")


# ---- processes and containers ----

def _cmdline(proc_root: str, pid) -> list:
    raw = _read(os.path.join(proc_root, str(pid), "cmdline"))
    return raw[:-1].split("\0") if raw.endswith("\0") else raw.split("\0") if raw else []


def _environ(proc_root: str, pid) -> dict:
    """The process's VLLM_API_KEY as a dict, empty when it is unset or cannot be read."""
    for item in _read(os.path.join(proc_root, str(pid), "environ")).split("\0"):
        if item.startswith("VLLM_API_KEY="):
            return {"VLLM_API_KEY": item.split("=", 1)[1]}
    return {}


def _uid(status: str) -> int:
    """The effective uid in a process's status text, -1 when it is missing."""
    m = re.search(r"^Uid:\s+\d+\s+(\d+)", status, re.M)
    return int(m.group(1)) if m else -1


def _trusted_owner(status: str) -> bool:
    """True when every user id of the process is root's or this program's own."""
    m = re.search(r"^Uid:((?:\s+\d+)+)", status, re.M)
    return bool(m) and {int(u) for u in m.group(1).split()} <= {0, os.geteuid()}


def _belongs(status: str, pid: int, main_pid: str, user: str) -> bool:
    """True when the process is the service's main process or a direct child, run by root or the service's user."""
    if _uid(status) not in (0, _user_uid(user)):
        return False
    parent = re.search(r"^PPid:\s+(\d+)", status, re.M)
    return main_pid not in ("", "0") and main_pid in (str(pid), parent.group(1) if parent else "")


def _read_proc(proc_root: str, pid: int, argv: list, show, want: str, given: bool) -> Optional[tuple]:
    """(the process, whether it was renamed) for a vLLM server's process, else None.

    own_unit is set when its unit's start command runs vLLM or the unit is the given one.
    """
    was_renamed = argv[0].startswith("VLLM::")
    if not was_renamed and _server_args(argv) is None:
        return None
    cgroup = _read(os.path.join(proc_root, str(pid), "cgroup"))
    container = bool(_CONTAINER_RE.search(cgroup))
    unit = "" if container else _unit_from_cgroup(cgroup)
    props, launch, unit_env, main_pid = show(unit) if unit else ({}, None, {}, "")
    if was_renamed and not launch:
        return None
    status = _read(os.path.join(proc_root, str(pid), "status"))
    own_unit = bool(launch or (unit == want and given))
    if props.get("LoadState") != "loaded" or unit in _AGENT_UNITS or not (
            own_unit or _belongs(status, pid, main_pid, props.get("User", ""))):
        unit, props, unit_env = "", {}, {}
    uid = _uid(status)
    rootless = container and bool(_USER_CGROUP_RE.search(cgroup))
    owner = _USER_UID_RE.search(cgroup) if rootless else None
    direct = bool(launch and launch.direct) if unit else is_direct_launch(argv)
    own_unit = own_unit and bool(unit)
    trusted = own_unit or (container and not rootless) or (
        int(owner.group(1)) in (0, os.geteuid()) if owner else _trusted_owner(status))
    return _Proc(pid, int(owner.group(1)) if owner else uid, launch.argv if was_renamed else argv,
                 unit_env, unit, props, container, rootless,
                 direct, trusted, own_unit), was_renamed


def _scan(proc_root: str, run, read, want: str, given: bool) -> tuple:
    """(vLLM server processes by pid, root's docker-proxy command lines, rootless network helpers).

    Processes outside a service or system container stop being collected after _MAX_OTHERS.
    """
    try:
        pids = sorted(int(n) for n in os.listdir(proc_root) if re.fullmatch(r"[0-9]+", n))
    except OSError:
        return [], [], []
    procs, renamed, proxies, helpers, shown = [], [], [], [], {}
    others = 0

    def show(unit):
        if unit not in shown:
            props = _show(unit, run)
            launch = _unit_launch(props, read)
            main = "" if launch else _systemctl(["show", "-p", "MainPID", "--", unit], run)
            m = re.search(r"^MainPID=(\d+)$", main, re.M)
            shown[unit] = (props, launch, _unit_env(props, read), m.group(1) if m else "")
        return shown[unit]

    for pid in pids:
        try:
            argv = _cmdline(proc_root, pid)
            if argv and _base(argv[0]) == "docker-proxy":
                if re.search(r"^Uid:\s+0\s", _read(os.path.join(proc_root, str(pid), "status")), re.M):
                    proxies.append(argv)
                continue
            if argv and _base(argv[0]) in (*_PASTA, _ROOTLESSPORT):
                uid = _uid(_read(os.path.join(proc_root, str(pid), "status")))
                helpers.append(_NetHelper(pid, uid, argv))
                continue
            found = _read_proc(proc_root, pid, argv, show, want, given) if argv else None
        except Exception:
            continue
        if not found:
            continue
        proc, was_renamed = found
        if not proc.unit and (proc.rootless or not proc.container):
            others += 1
            if others > _MAX_OTHERS:
                continue
        proc = proc._replace(env=dict(proc.env, **_environ(proc_root, pid)))
        (renamed if was_renamed else procs).append(proc)
    units = {p.unit for p in procs}
    for proc in renamed:
        if proc.unit not in units:
            units.add(proc.unit)
            procs.append(proc)
    return sorted(procs, key=lambda p: p.pid), proxies, helpers


def _own_ips(net: str) -> set:
    """The addresses a network has, read from its /proc net directory."""
    out = {ipaddress.ip_address(ip) for ip in re.findall(
        r"\|-- ([0-9.]+)\n\s+/32 host LOCAL", _read(os.path.join(net, "fib_trie")))}
    for text in re.findall(r"^([0-9a-f]{32})\s", _read(os.path.join(net, "if_inet6")), re.M):
        out.add(ipaddress.ip_address(int(text, 16).to_bytes(16, "big")))
    return out


def _listeners(net: str) -> Optional[list]:
    """Listening TCP sockets of a /proc net directory, or None when its tables cannot be read."""
    texts = [_read(os.path.join(net, name)) for name in ("tcp", "tcp6")]
    if not any(texts):
        return None
    out = []
    for line in "\n".join(texts).splitlines():
        parts = line.split()
        if len(parts) < 10 or parts[3] != "0A":
            continue
        try:
            addr, port = parts[1].split(":")
            raw = b"".join(int(addr[n:n + 8], 16).to_bytes(4, sys.byteorder) for n in range(0, len(addr), 8))
            ip = ipaddress.ip_address(raw)
            out.append(_Listener(str(getattr(ip, "ipv4_mapped", None) or ip), int(port, 16),
                                 int(parts[7]), parts[9]))
        except ValueError:
            continue
    return out


def _routes(net: str) -> list:
    """This machine's IPv4 and IPv6 routes as (network, directly attached)."""
    def ipv4(word):
        return ipaddress.IPv4Address(int(word, 16).to_bytes(4, sys.byteorder))

    out = []
    for line in _read(os.path.join(net, "route")).splitlines()[1:]:
        try:
            _, dest, gateway, _, _, _, _, mask = line.split()[:8]
            out.append((ipaddress.ip_network(f"{ipv4(dest)}/{ipv4(mask)}"), not int(gateway, 16)))
        except ValueError:
            continue
    for line in _read(os.path.join(net, "ipv6_route")).splitlines():
        try:
            dest, size, _, _, gateway = line.split()[:5]
            network = ipaddress.IPv6Network((bytes.fromhex(dest), int(size, 16)))
            out.append((network, not int(gateway, 16) and line.split()[-1] != "lo"))
        except ValueError:
            continue
    return out


def _attached(ip, routes: list) -> bool:
    """True when the most specific route to the address is a network attached to this machine."""
    best = max((r for r in routes if r[0].version == ip.version and ip in r[0]),
               default=None, key=lambda r: r[0].prefixlen)
    return bool(best and best[0].prefixlen and best[1])


def _published_ports(proxies: list, port: Optional[int], ips: set) -> list:
    """(host address, host port) pairs that docker-proxy forwards to this container's port."""
    out = []
    for argv in proxies:
        host = _port(flag_value(argv, "-host-port"))
        if not (host and port and _port(flag_value(argv, "-container-port")) == port
                and flag_value(argv, "-proto") in ("", "tcp")):
            continue
        with contextlib.suppress(ValueError):
            if ips and ipaddress.ip_address(flag_value(argv, "-container-ip")) not in ips:
                continue
        out.append((flag_value(argv, "-host-ip"), host))
    return list(dict.fromkeys(out))


def _pasta_maps(argv: list) -> list:
    """(host address, first host port, last host port, first container port) from pasta's -t values.

    auto and all map every port to itself.
    """
    values = []
    for i, word in enumerate(argv):
        if word in ("-t", "--tcp-ports"):
            values += argv[i + 1:i + 2]
        elif word.startswith("--tcp-ports="):
            values.append(word.split("=", 1)[1])
        elif word.startswith("-t"):
            values.append(word[2:])
    out = []
    for value in values:
        host, _, specs = value.rpartition("/")
        for spec in specs.split(","):
            if spec in ("auto", "all") and "~" not in specs:
                out.append((host.split("%")[0].strip("[]"), *_EVERY_PORT))
                continue
            m = _PASTA_MAP_RE.fullmatch(spec)
            first, last, target = (_port(g or "") for g in m.groups()) if m else (None, None, None)
            if not first or (m.group(2) and not last) or (m.group(3) and not target):
                continue
            if (last or first) >= first:
                out.append((host.split("%")[0].strip("[]"), first, last or first, target or first))
    return out


def _file_id(path: str) -> Optional[tuple]:
    """(device, inode) of a file, or None when it cannot be read."""
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return None
    return st.st_dev, st.st_ino


def _publish_flag_port(argv: list, port: Optional[int], host: str) -> tuple:
    """(host address, host port) of a docker run command's server at host:port; port None when unpublished."""
    if any(flag_value(argv, name) == "host" for name in ("--network", "--net")):
        return host, port
    for i, word in enumerate(argv):
        if word in ("-p", "--publish"):
            value = "".join(argv[i + 1:i + 2])
        elif word.startswith("--publish="):
            value = word.split("=", 1)[1]
        elif word.startswith("-p"):
            value = word[2:].lstrip("=")
        else:
            continue
        ports, _, proto = value.partition("/")
        parts = ports.split(":")
        if len(parts) > 1 and proto in ("", "tcp") and port and _port(parts[-1]) == port and _port(parts[-2]):
            address = ":".join(parts[:-2]).strip("[]")
            return "::1" if address == "::" else address, _port(parts[-2])
    return "", None


# ---- API ----

def _address(host: str, own_ips: set) -> str:
    """The address to check for a --host value: one of this machine's own IPs, else 127.0.0.1."""
    try:
        ip = ipaddress.ip_address("" if "%" in host else host)
    except ValueError:
        return _LOCALHOST
    ip = getattr(ip, "ipv4_mapped", None) or ip
    usable = ip.is_loopback or (ip in own_ips and not (ip.version == 6 and ip.is_link_local))
    return str(ip) if usable else _LOCALHOST


def _api_url(address: str, port: Optional[int], tls: bool) -> str:
    if port is None:
        return ""
    scheme = "https" if tls else "http"
    return f"{scheme}://[{address}]:{port}" if ":" in address else f"{scheme}://{address}:{port}"


def _hang_up(sock) -> None:
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


def _get(address: str, port: int, path: str, tls: bool, end: float, limit: int) -> tuple:
    """(status, body up to limit) of a GET cut off at the end time; status 0: no reply, -1: not HTTP."""
    left = end - time.monotonic()
    if left <= 0:
        return 0, ""
    try:
        sock = socket.create_connection((address, port), timeout=left)
    except (OSError, OverflowError):
        return 0, ""
    conn = http.client.HTTPConnection(address, port)
    watched = sock.dup()
    timer = threading.Timer(max(0.0, end - time.monotonic()), _hang_up, [watched])
    timer.daemon = True
    timer.start()
    try:
        if tls:
            import ssl
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            sock = ctx.wrap_socket(sock)
        conn.sock = sock
        conn.request("GET", path, headers={"Connection": "close"})
        resp = conn.getresponse()
        return resp.status, resp.read(limit).decode("utf-8", "replace")
    except (http.client.RemoteDisconnected, http.client.IncompleteRead):
        return 0, ""
    except http.client.HTTPException:
        return (-1 if time.monotonic() < end else 0), ""
    except Exception:
        return 0, ""
    finally:
        timer.cancel()
        conn.close()
        sock.close()
        watched.close()


def _is_version(body: str) -> bool:
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return False
    return isinstance(data, dict) and isinstance(data.get("version"), str)


def _is_metrics(body: str) -> bool:
    return bool(re.search(r"^(?:# (?:HELP|TYPE) )?vllm:", body, re.M))


def _check(port: int, timeout: float = 1.0, address: str = _LOCALHOST, tls: bool = False) -> str:
    """'open' or 'key' (it wants an API key) for vLLM, 'other' for another server, 'unclear', '' when silent."""
    end = time.monotonic() + timeout
    seen = set()
    for path, limit, is_vllm in (("/version", 1 << 16, _is_version), ("/metrics", 1 << 20, _is_metrics)):
        status, body = _get(address, port, path, tls, end, limit)
        if status == 200 and is_vllm(body):
            return "key" if _get(address, port, "/v1/models", tls, end, 1)[0] in (401, 403) else "open"
        if not status or time.monotonic() >= end:
            seen.add("")
        else:
            seen.add("other" if status in (-1, 200, 404) else "unclear")
    return seen.pop() if len(seen) == 1 else "unclear"


def _identify(port: int, timeout: float = 1.0, address: str = _LOCALHOST, tls: bool = False) -> str:
    """'open' or 'key' (it wants an API key) when vLLM answers there within the timeout, else ''."""
    answer = _check(port, timeout, address, tls)
    return answer if answer in _VLLM else ""


# ---- detection ----

class _Pass:
    """One detection run: the saved port, this machine's listeners and addresses, and the answers so far."""

    def __init__(self, hint: Optional[int], proxies: list, helpers: list, proc_root: str, probe):
        self.hint, self.proxies, self.proc_root, self.probe = hint, proxies, proc_root, probe
        self.pastas = [h for h in helpers if _base(h.argv[0]) in _PASTA]
        self.rootless: list = []
        self.rootlessports = [h for h in helpers if _base(h.argv[0]) == _ROOTLESSPORT]
        self.answers: dict = {}
        self.seen: dict = {}
        self.gone: set = set()
        net = os.path.join(proc_root, "net")
        self.listeners, self.ips, self.routes = _listeners(net), _own_ips(net), _routes(net)
        self.end = time.monotonic() + _PASS_SECONDS

    def expired(self) -> bool:
        return time.monotonic() >= self.end

    def ask(self, port: Optional[int], address: str, tls: bool) -> str:
        """The probe's answer for a port, '' once the time for the whole run is used up."""
        key = (port, address, tls)
        left = self.end - time.monotonic()
        if port is None or (key not in self.answers and left <= 0):
            return ""
        if key not in self.answers:
            extra: dict = {"timeout": left} if left < 1.0 else {}
            if address != _LOCALHOST:
                extra["address"] = address
            if tls:
                extra["tls"] = True
            try:
                self.answers[key] = self.probe(port, **extra)
            except Exception:
                self.answers[key] = ""
        return self.answers[key] if self.answers[key] in _VLLM else ""

    def denied(self, port: Optional[int], address: str, tls: bool, known: bool) -> bool:
        """True when another server answered there; for a port not known to be vLLM's, also when unclear."""
        return self.answers.get((port, address, tls)) in (("other",) if known else ("other", "unclear"))

    def holder(self, port: Optional[int], address: str, uids: tuple) -> str:
        """Who would answer there: 'ok' (one of these uids), 'bad', 'none', or '' when unknown."""
        if self.listeners is None:
            return ""
        here = [li for li in self.listeners if li.port == port]
        wild = _WILDCARDS[1:] if ":" in address else _WILDCARDS
        for ip in (address, *wild):
            uid_list = [li.uid for li in here if li.ip == ip]
            if uid_list:
                return "ok" if all(u in uids for u in uid_list) else "bad"
        return "none"

    def forwarded(self, address: str) -> set:
        """Host ports that docker-proxy holds at this address."""
        return {_port(flag_value(a, "-host-port")) for a in self.proxies
                if flag_value(a, "-host-ip") in ("", address, *_WILDCARDS)}

    def own_ports(self, proc: _Proc) -> Optional[list]:
        """TCP ports the process listens on (a container's in its own network), or None when unreadable."""
        base = os.path.join(self.proc_root, str(proc.pid))
        inodes = _socket_inodes(base)
        table = _listeners(os.path.join(base, "net")) if proc.container else self.listeners
        if inodes is None or table is None:
            return None
        return sorted({li.port for li in table if li.inode in inodes})

    def net_id(self, pid="") -> Optional[tuple]:
        """Identity of a process's network (this machine's without a pid): its tcp table's own inode."""
        return _file_id(os.path.join(self.proc_root, str(pid), "net", "tcp"))

    def isolated(self, proc: _Proc, ips: set) -> bool:
        """True when a container is known to have its own network, by identity or else by its addresses."""
        if not proc.container:
            return False
        mine, host = self.net_id(proc.pid), self.net_id()
        if mine and host:
            return mine != host
        if not mine and not ips:
            raise ProcessLookupError(proc.pid)
        outside = {ip for ip in ips if not ip.is_loopback}
        return bool(ips and self.ips) and not (outside and outside <= self.ips)

    def reachable(self, pairs: list) -> list:
        """(address, port) to use for published (host address, port) pairs; ::1 only when :: is alone."""
        others = {port for host, port in pairs if host != "::"}
        return list(dict.fromkeys(
            ("::1" if host == "::" else _address(host, self.ips), port)
            for host, port in pairs if host != "::" or port not in others))

    def outer_parent(self, proc: _Proc) -> str:
        """The nearest parent outside the container's network, '' when there is none."""
        net, pid = self.net_id(proc.pid), str(proc.pid)
        for _ in range(64):
            m = re.search(r"^PPid:\s+(\d+)", _read(os.path.join(self.proc_root, pid, "status")), re.M)
            if not m or m.group(1) == "0":
                return ""
            pid = m.group(1)
            if self.net_id(pid) != net:
                return pid
        return ""

    def crowded(self, proc: _Proc, port: Optional[int]) -> bool:
        """True when several rootless containers of the same user serve on the same container port."""
        host, nets = self.net_id(), set()
        for other in self.rootless:
            if other.uid == proc.uid and launch_settings(other.argv, other.env)["port"] == port:
                nets.add(self.net_id(other.pid))
        return len(nets - {None, host}) > 1

    def tied(self, proc: _Proc, pasta: _NetHelper) -> Optional[bool]:
        """Whether a pasta process serves this container's network, None when that cannot be read."""
        path = flag_value(pasta.argv, "--netns")
        outside = self.outer_parent(proc)
        if not outside or not path.startswith("/"):
            return None
        mine = _file_id(os.path.join(self.proc_root, str(proc.pid), "ns", "net"))
        served = _file_id(os.path.join(self.proc_root, outside, "root", path.lstrip("/")))
        return mine == served if mine and served and mine[0] == served[0] else None

    def held_by(self, helper: _NetHelper) -> list:
        """This machine's listeners that a rootlessport process holds, empty when unreadable."""
        inodes = _socket_inodes(os.path.join(self.proc_root, str(helper.pid))) or ()
        return [li for li in self.listeners or () if li.inode in inodes]

    def rootless_ports(self, proc: _Proc, port: Optional[int]) -> tuple:
        """Host ports forwarded to a rootless container: (all, those likely to lead to port, exact source)."""
        net = self.net_id(proc.pid)
        ports = [h for h in self.rootlessports if h.uid == proc.uid and net and self.net_id(h.pid) == net]
        if ports:
            pairs = []
            for li in (li for h in ports for li in self.held_by(h)):
                pairs.append((_address(li.ip, self.ips), li.port))
                if li.ip == "::":
                    pairs.append(("::1", li.port))
            pairs = list(dict.fromkeys(pairs))
            return pairs, [at for at in pairs if at[1] == port], _ROOTLESSPORT if pairs else ""
        ties = [(h, self.tied(proc, h)) for h in self.pastas if h.uid == proc.uid]
        mine = [h for h, tie in ties if tie]
        fits = []
        for h in mine or [h for h, tie in ties if tie is None]:
            pairs = [(host, first + port - target) for host, first, last, target in _pasta_maps(h.argv)
                     if port and 0 <= port - target <= last - first
                     and (mine or (first, last, target) != _EVERY_PORT)]
            if pairs:
                fits.append(pairs)
        if len(fits) == 1 and (mine or not self.crowded(proc, port)):
            pairs = self.reachable(fits[0])
            return pairs, pairs, _PASTA[0] if mine else ""
        return [], [], _PASTA[0] if mine else ""

    def rootless_held(self, port: Optional[int], uid: int) -> bool:
        """True when a pasta or rootlessport process of this user is known to hold the host port."""
        return any(port and first <= port <= last for h in self.pastas if h.uid == uid
                   for _, first, last, target in _pasta_maps(h.argv) if (first, last, target) != _EVERY_PORT) \
            or any(li.port == port for h in self.rootlessports if h.uid == uid for li in self.held_by(h))

    def pick_port(self, proc: _Proc, settings: dict, tls: bool) -> tuple:
        """(address, port, answer, tied): where this vLLM answers, else its configured port, None if not its own.

        tied is False when the answer may come from another container of the same user.
        """
        port = settings["port"]
        own = None if proc.container and not proc.rootless else self.own_ports(proc)
        ips = _own_ips(os.path.join(self.proc_root, str(proc.pid), "net")) if proc.container else set()
        isolated = self.isolated(proc, ips)
        address = _LOCALHOST if isolated else _address(settings["host"], self.ips)
        published, likely, exact = [], [], ""
        if proc.container and not proc.rootless and ips:
            published = likely = self.reachable(_published_ports(self.proxies, port, ips))
        elif proc.rootless and isolated:
            published, likely, exact = self.rootless_ports(proc, port)
        uids = (0,) if isolated and not proc.rootless else (0, proc.uid)
        if proc.rootless and isolated and not published and not exact and self.crowded(proc, port):
            ok = self.hint not in self.forwarded(address) and self.holder(self.hint, address, uids) in ("ok", "")
            answer = self.ask(self.hint, address, tls) if ok else ""
            return address, self.hint if answer else None, answer, False
        known = not isolated or exact == _PASTA[0] or (bool(published) and not proc.rootless)
        places = list(published)
        if not published and not exact:
            places = likely = [(address, port)]
        places = sorted(places, key=lambda at: at[1] != self.hint)
        likely = sorted(likely, key=lambda at: at[1] != self.hint)
        if own and not proc.container:
            places += [(address, p) for p in own]
        if likely and not published and (port is None or settings["config_file"] or proc.container):
            places.append((address, self.hint))

        def state(at):
            if at in published and not proc.rootless:
                return "ok"
            other = proc.rootless and at not in published and self.rootless_held(at[1], proc.uid)
            if other or at[1] in self.forwarded(at[0]):
                return "bad"
            return self.holder(at[1], at[0], uids)

        places = list(dict.fromkeys(places))
        foreign = proc.rootless and own is not None and port is not None and port not in own and not exact
        if own is not None and not proc.container:
            places.sort(key=lambda at: at[1] not in own)
        for at in [] if foreign else places:
            answer = self.ask(at[1], at[0], tls) if state(at) in ("ok", "") else ""
            if answer:
                return at[0], at[1], answer, True
        if isolated and not proc.rootless and not published:
            for ip in sorted((i for i in ips - self.ips if not i.is_loopback), key=lambda i: (i.version, i)):
                usable = not ip.is_link_local and _attached(ip, self.routes)
                answer = self.ask(port, str(ip), tls) if usable else ""
                if answer:
                    return str(ip), port, answer, True
        found = state(likely[0]) if likely else "bad"
        refused = likely and any(self.denied(p, a, tls, known) for a, p in places if p == likely[0][1])
        if found == "bad" or refused or (isolated and not exact and (foreign or found == "none")):
            return address, None, "", True
        return likely[0][0], likely[0][1], "", True

    def from_proc(self, proc: _Proc) -> tuple:
        """(detection, answer) for one process."""
        if proc.pid in self.seen:
            return self.seen[proc.pid]
        settings = launch_settings(proc.argv, proc.env)
        tls = _uses_tls(proc.argv)
        address, port, answer, tied = self.pick_port(proc, settings, tls)
        if not tied:
            det = Detection(found=True, running=True, container=True, port=port, needs_key=answer == "key",
                            api_url=_api_url(address, port, tls), stable_url=port is not None,
                            identified=bool(answer), trusted=proc.trusted)
            self.seen[proc.pid] = det, answer
            return det, answer
        det = _detection(settings, port, answer, address, tls, proc.container, proc.direct)
        det.running, det.pid, det.trusted = True, proc.pid, proc.trusted
        det.stable_url = bool(det.api_url) and _address(address, self.ips) == address
        det.process_user = _process_user(_read(os.path.join(self.proc_root, str(proc.pid), "status")))
        if proc.unit:
            _set_unit(det, proc.unit, proc.props)
        self.seen[proc.pid] = det, answer
        return det, answer

    def best(self, procs: list, want: str = "", identified: bool = False) -> Optional[Detection]:
        """The configured unit's process, then the one on the saved port, then known pids, lowest first."""
        found = []
        for proc in procs:
            if self.expired() and (found or identified):
                break
            try:
                det, answer = self.from_proc(proc)
            except ProcessLookupError:
                self.gone.add(proc.pid)
                continue
            except Exception:
                continue
            if answer or not identified:
                found.append(det)
        return min(found, default=None, key=lambda d: (
            not want or d.unit != want, self.hint is None or d.port != self.hint, d.pid is None, d.pid or 0))

    def started(self, procs: list, others: list) -> Optional[Detection]:
        """The server a service started without naming vLLM; None when one outside any service answers instead."""
        det = self.best(procs)
        rival = self.best(others, identified=True) if det else None
        kept = det and det.identified and det.port == self.hint
        return None if rival and not (kept and rival.port != self.hint) else det

    def from_unit(self, name: str, run, read) -> Optional[Detection]:
        """A detection from a unit's start command alone; an active unit counts as running."""
        try:
            props = _show(name, run)
            launch = _unit_launch(props, read)
            if not launch:
                return None
            settings = launch_settings(launch.argv, launch.env)
            container = _find_args(launch.argv)[1]
            host, port = settings["host"], settings["port"]
            if container:
                host, port = _publish_flag_port(launch.argv, port, host)
            address = _address(host, self.ips)
            tls = _uses_tls(launch.argv)
            running = props.get("ActiveState") in ("active", "reloading")
            taken = not container and port in self.forwarded(address)
            state = "bad" if taken else self.holder(port, address, (0, _user_uid(props.get("User", ""))))
            answer = self.ask(port, address, tls) if running and state in ("ok", "") else ""
            port = None if state == "bad" or self.denied(port, address, tls, True) else port
            det = _detection(settings, port, answer, address, tls, container, launch.direct)
        except Exception:
            return None
        _set_unit(det, name, props)
        det.process_user, det.running, det.trusted = det.unit_user, running, True
        return det

    def any_unit(self, run, read) -> Optional[Detection]:
        """The vLLM service on the saved port, else an active one, else the first."""
        found = [d for d in (self.from_unit(n, run, read) for n in _vllm_unit_names(run)) if d]
        return min(found, default=None, key=lambda d: (
            self.hint is None or d.port != self.hint, not d.running))


def _detection(settings: dict, port: Optional[int], answer: str, address: str, tls: bool,
               container: bool, direct: bool) -> Detection:
    return Detection(found=True, container=container, host=settings["host"], port=port,
                     api_url=_api_url(address, port, tls), stable_url=port is not None, model=settings["model"],
                     config_file=settings["config_file"], launch="direct" if direct else "wrapped",
                     identified=bool(answer),
                     needs_key=answer == "key" or (not answer and settings["has_key"]))


def detect(port_hint: Optional[int] = None, unit_hint: str = "", *, proc_root: str = "/proc",
           run=subprocess.run, read=open, probe=_check, unit_given: bool = True) -> Detection:
    """Find the vLLM server that is running, or an installed service that would start one.

    unit_given is False for a unit_hint that an earlier detection found, not the operator.
    """
    want = _unit_name(unit_hint)
    procs, proxies, helpers = _scan(proc_root, run, read, want, unit_given)
    now = _Pass(_port(str(port_hint)), proxies, helpers, proc_root, probe)
    now.rootless = [p for p in procs if p.rootless]
    services = sorted((p for p in procs if p.own_unit), key=lambda p: p.unit != want)
    system = [p for p in procs if p.container and not p.rootless]
    others = [p for p in procs if not p.unit and p not in system]
    det = (now.best(services, want) or now.best(system, identified=True)
           or now.started([p for p in procs if p.unit and not p.own_unit], others))
    if not det and want:
        det = now.from_unit(want, run, read)
        if det and det.unit_state not in ("active", "reloading", "activating"):
            det = now.best(system) or det
    det = (det
           or now.best(others, identified=True)
           or now.any_unit(run, read)
           or now.best(system + others)
           or Detection())
    det.candidates = [p.pid for p in procs if p.pid not in now.gone]
    return det


def read_key(det: Detection, *, proc_root: str = "/proc", run=subprocess.run, read=open) -> str:
    """The detected server's API key from its process, else its unit; '' when unknown."""
    if det.pid is not None:
        argv = _cmdline(proc_root, det.pid)
        if _server_args(argv) is not None or (argv and argv[0].startswith("VLLM::")):
            key = find_key(argv, _environ(proc_root, det.pid))
            if key:
                return key
    if not det.unit:
        return ""
    props = _show(det.unit, run)
    launch = _unit_launch(props, read)
    return find_key(launch.argv, launch.env) if launch else find_key([], _unit_env(props, read))


# ---- command line ----

def _sh_lines(det: Detection) -> list:
    lines = []
    for f in dataclasses.fields(det):
        v = getattr(det, f.name)
        if isinstance(v, list):
            continue
        s = ("true" if v else "false") if isinstance(v, bool) else "" if v is None else str(v)
        lines.append(f"VLLM_DETECTED_{f.name.upper()}={shlex.quote(s)}")
    return lines


def _run(raw: list) -> Detection:
    ap = _Parser()
    ap.add_argument("--port", default="")
    ap.add_argument("--unit", default="")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--json", action="store_true")
    g.add_argument("--sh", action="store_true")
    args = ap.parse_args(raw)
    return detect(_port(args.port), args.unit)


def main(argv=None) -> int:
    raw = sys.argv[1:] if argv is None else list(argv)
    try:
        det = _run(raw)
    except Exception:
        det = Detection()
    text = "\n".join(_sh_lines(det)) if "--sh" in raw else json.dumps(dataclasses.asdict(det))
    sys.stdout.buffer.write((text + "\n").encode("utf-8", "replace"))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
