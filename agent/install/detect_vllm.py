#!/usr/bin/env python3
"""Detect a vLLM server, its systemd unit or container, and its settings (stdlib only).

CLI: detect_vllm.py [--port N] [--unit U] [--json | --sh], or --runs-vllm UNIT or --runs-llama UNIT; always exits 0.
"""
from __future__ import annotations

import contextlib
import dataclasses
import http.client
import ipaddress
import itertools
import json
import os
import pwd
import re
import shlex
import socket
import stat
import string
import subprocess
import sys
import threading
import time
from typing import Any, NamedTuple, Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from detect_llama import (  # noqa: E402
    _AGENT_UNITS, _exec_argv, _exec_path, _process_user, _read, _systemctl_show, _unit_env, _unit_from_cgroup,
    flag_value)
from detect_lms import _Parser, _socket_inodes  # noqa: E402

_DEFAULT_PORT = 8000
_LOCALHOST = "127.0.0.1"
_PASS_SECONDS = 5.0
_KEY_FLAGS = ("--api-k", "--api-ke")
_MAX_OTHERS = 20
_MAX_GUESSES = 10
_SCRIPT_BYTES = 64 * 1024
_SEARCH_BYTES = 1024 * 1024
_MAX_VALUE = 4096
_MAX_WORDS = 2000
_MAX_SCRIPT_WORDS = 20000
_SCRIPT_SECONDS = 0.5
_SCRIPTS_SECONDS = 2.0
_VLLM = ("open", "key")
_LLAMA = "llama-server"
_WILDCARDS = ("0.0.0.0", "::")
_SHELLS = ("sh", "bash", "dash", "zsh", "ksh")
_PASTA = ("pasta", "pasta.avx2")
_ROOTLESSPORT = "rootlessport"
_ROOTLESS_PROXY = "rootlesskit-docker-proxy"
_SLIRP = "slirp4netns"
_ROOTLESSKIT = "rootlesskit"
_CONTAINER_CMDS = ("docker", "podman", "nerdctl")
_CONTAINER_SWITCHES = ("--rm", "--init", "--privileged", "--read-only", "--detach", "--interactive", "--tty",
                       "--publish-all", "--replace")
_COMPOSE_CMDS = ("docker-compose", "podman-compose")
_WRAPPER_CMDS = (
    "uv", "uvx", "conda", "mamba", "micromamba", "poetry", "pipenv", "pipx", "env", "nohup", "sudo", "doas", "runuser",
    "su", "gosu", "setpriv", "tini", "dumb-init", "setsid", "nice", "ionice", "chrt", "taskset", "numactl", "stdbuf",
    "timeout", "systemd-run", "screen", "tmux", "apptainer", "singularity", "eval", ".", "source")
# Commands that only start another program: options with a value, options that make them do something else, own arguments.
_LAUNCHERS = {
    "exec": (("-a",), (), 0), "command": ((), ("-v", "-V"), 0), "nohup": ((), (), 0), "setsid": ((), (), 0),
    "env": (("-u", "--unset", "-C", "--chdir"), ("-S", "--split-string"), 0),
    "nice": (("-n", "--adjustment"), (), 0), "ionice": (("-c", "--class", "-n", "--classdata"), (), 0),
    "stdbuf": (("-i", "--input", "-o", "--output", "-e", "--error"), (), 0),
    "taskset": ((), (), 1), "chrt": (("-T", "-P", "-D"), (), 1),
    "numactl": (("-i", "--interleave", "-w", "--weighted-interleave", "-p", "--preferred", "-P", "--preferred-many", "-m",
                 "--membind", "-N", "--cpunodebind", "-C", "--physcpubind"), (), 0)}
_INTERPRETER_RE = re.compile(r"(?:python|pypy|perl|ruby|node|nodejs|java|php|lua)[0-9.]*")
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
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ASSIGN_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", re.S)
_PARAMETER_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(?:(:?)-(.*))?", re.S)
_NESTED_RE = re.compile(r"\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([^{}]*(?:\{[^{}]*\})?)\})")
_DEFAULT_RE = re.compile(r"([\"']?)([^\"'$`\\]*)\1")
_RECORD_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(\+?)=(.*)", re.S)
_SKIP_RE = re.compile(r"#[^\n]*|[0-9]+(?=[<>])")
_SHELL_OPERATOR_RE = re.compile(r"&&|\|\||;;&?|;&|\|&|&>>?|<<<|<<-?|<>|>>|[<>]&|>\||[\n;|&()<>]")
_SHELL_OPENS = ("if", "while", "until", "for", "select", "case", "{")
_SHELL_CLOSES = ("fi", "done", "esac", "}")
_SHELL_KEYWORDS = (*_SHELL_OPENS, *_SHELL_CLOSES, "then", "elif", "else", "do", "!", "time")
_SETS_VARIABLES = (".", "source", "eval", "read", "mapfile", "readarray", "getopts", "let")
_UNKNOWN = "${_}"
_MANY = "${__}"
_DOLLAR = "\ue000"
_ALL_ARGS = "\ue001"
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
    listen: str = ""
    holds_port: bool = False
    candidates: list = dataclasses.field(default_factory=list)


class _UnitLaunch(NamedTuple):
    """A unit's expanded vLLM start command, its environment and the helper's verdict.
    unsure: a script that mentions vLLM could not be followed."""
    argv: list
    env: dict
    direct: bool
    unsure: bool = False


class _Listener(NamedTuple):
    """One listening TCP socket."""
    ip: str
    port: int
    uid: int
    inode: str


class _NetHelper(NamedTuple):
    """A process that forwards host ports to rootless containers, such as pasta or rootlessport."""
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
        after, start = argv[i + 1:i + 3], None
        if _base(word) == "vllm" and after[:1] == ["serve"]:
            start = i + 2
        elif word == "-m" and after and _module_args(after[0], after[1:]) is not None:
            start = i + 3 if after[1:] == ["serve"] else i + 2
        elif container and _IMAGE_RE.fullmatch(word):
            start = i + 2 if after[:1] == ["serve"] else i + 1
        if start is not None:
            end = next((n for n in range(start, len(argv)) if _OPERATOR_RE.fullmatch(argv[n])), len(argv))
            return argv[start:end], container
        container = container or _base(word) in _CONTAINER_CMDS
    return None


def _find_args(argv: list) -> Optional[tuple]:
    """(server arguments, in a container) of a direct or wrapped vLLM launch, else None."""
    args = _server_args(argv)
    return (args, False) if args is not None else _wrapped_args(argv)


def _program(argv: list) -> str:
    """The program a command starts, past variable settings and launchers such as env or nice; '' when it starts none."""
    launcher, values, stops, own = "", (), (), 0
    words = iter(argv)
    for word in words:
        if launcher and word.startswith("-"):
            if word.split("=", 1)[0] in stops:
                return ""
            if word in values:
                next(words, "")
        elif own:
            own -= 1
        elif _base(word) in _LAUNCHERS:
            launcher = _base(word)
            values, stops, own = _LAUNCHERS[launcher]
        elif not _ASSIGN_RE.fullmatch(word):
            return word
    return ""


def _inline_commands(argv: list) -> list:
    """The commands in the text of a shell's -c option, each as words without redirections."""
    at = next((n for n, w in enumerate(argv) if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", w)), 0)
    if not at or _script_word(argv[1:]) >= 0:
        return []
    out: list = [[]]
    words = iter(_split(" ".join(argv[at + 1:]), True))
    for word in words:
        if not _OPERATOR_RE.fullmatch(word):
            out[-1].append(word)
        elif "<" in word or ">" in word:
            next(words, "")
        else:
            out.append([])
    return out


def _llama_args(argv: list) -> Optional[tuple]:
    """(arguments, False) when a command, or a shell's -c text, starts a program named llama-server, else None."""
    commands = _inline_commands(argv) if argv and _base(argv[0]) in _SHELLS else [argv]
    return (argv[1:], False) if any(_base(_program(words)) == _LLAMA for words in commands) else None


class _Server(NamedTuple):
    """How a server is recognized: a word its scripts hold, and what finds its launch in a command line."""
    word: str
    find: Any


_VLLM_SERVER = _Server("vllm", _find_args)
_LLAMA_SERVER = _Server(_LLAMA, _llama_args)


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


def _start_command(exec_line: str, env: dict) -> list:
    """The program and arguments of an ExecStart line with variables expanded."""
    m = re.search(r"argv\[\]=(.*?) ; ignore_errors=", exec_line)
    path = _exec_path(exec_line).split()[:1]
    words = _split(m.group(1) if m else _exec_argv(exec_line), bool(path) and _base(path[0]) in _SHELLS)
    return _expand(path + words[1:] if path else words, env)


def _safe_owner(st, user: str) -> bool:
    """True when only root, the unit's user or this program's user (or their own group) can change the file."""
    if st.st_mode & stat.S_IWOTH or not (st.st_uid in (0, os.geteuid()) or st.st_uid == _user_uid(user)):
        return False
    if not st.st_mode & stat.S_IWGRP or st.st_gid == 0:
        return True
    try:
        return pwd.getpwuid(st.st_uid).pw_gid == st.st_gid
    except KeyError:
        return False


def _runs_in_shell(first_line: str) -> bool:
    """True when a script's #! line names a shell, directly or through env."""
    words = first_line[2:].split()
    if words and _base(words[0]) == "env":
        words = [w for w in words[1:] if not w.startswith("-") and "=" not in w]
    return bool(words) and _base(words[0]) in _SHELLS


def _read_script(path: str, user: str, named: bool, folder: str = "") -> str:
    """Text of a shell script that others cannot change, else ''; OSError when unreadable or over _SEARCH_BYTES.
    named: a shell was started with it, so it needs no #! line; folder: where a relative path starts."""
    folders = {folder} if not path.startswith("/") else set()
    path = os.path.join(folder, path)
    if not path.startswith("/"):
        return ""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb", buffering=0) as fh:
            st = os.fstat(fd)
            head = fh.read(2) if stat.S_ISREG(st.st_mode) else b""
            if not head or not (named or head == b"#!"):
                return ""
            folders |= {os.path.dirname(path), os.path.dirname(os.path.realpath(path))}
            if not all(_safe_owner(s, user) for s in (st, *map(os.stat, folders))):
                return ""
            text = (head + (fh.read(_SEARCH_BYTES) or b"")).decode("utf-8", "replace")
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return ""
    if not named and not _runs_in_shell(text.split("\n", 1)[0]):
        return ""
    if st.st_size > _SEARCH_BYTES:
        raise OSError(path)
    return text


def _script_word(args: list) -> int:
    """Position of the script in a shell's arguments, -1 when they name none."""
    i = 0
    while i < len(args) and args[i][:1] in ("-", "+", ""):
        short = args[i] if re.fullmatch(r"[-+][A-Za-z]+", args[i]) else ""
        if "c" in short:
            return -1
        i += 1 + short.count("o") + short.count("O") + (args[i] in ("--rcfile", "--init-file"))
    return i if i < len(args) else -1


def _script(exec_line: str, props: dict, env: dict) -> tuple:
    """(text, arguments) of the shell script an ExecStart line of the unit runs, ('', []) when it runs none."""
    path, args = _exec_path(exec_line), _start_command(exec_line, env)[1:]
    named = _base(path) in _SHELLS
    if named:
        first = _script_word(args)
        if first < 0:
            return "", []
        path, args = args[first], args[first + 1:]
    text = _read_script(path, props.get("User", ""), named, props.get("WorkingDirectory", "").lstrip("!"))
    return (text, args) if text else ("", [])


class _ScriptClock:
    """The time one detection run may spend on shell scripts, and the part one script gets."""

    def __init__(self):
        self.left, self.end, self.unreadable, self.ran_out = _SCRIPTS_SECONDS, 0.0, False, False

    @contextlib.contextmanager
    def script(self):
        began = time.monotonic()
        self.end = began + min(self.left, _SCRIPT_SECONDS)
        try:
            yield
        finally:
            self.left -= time.monotonic() - began

    def late(self) -> bool:
        late = time.monotonic() >= self.end
        self.ran_out = self.ran_out or late
        return late


class _GaveUp(Exception):
    """A shell script is beyond a limit or has a here-document."""


class _ScriptEnv(dict):
    """A script's variables as far as they are known, with _UNKNOWN for the others."""

    # Two are equal when their variables are.
    __eq__ = dict.__eq__

    def __init__(self, env: dict):
        super().__init__((k, v.replace("$", _DOLLAR)) for k, v in env.items())
        self.assigned: set = set()
        self.since: Optional[set] = None
        self.blocks, self.parens, self.chained = 0, 0, False

    def record(self, name: str, value: Optional[str]) -> None:
        """Set or (None) remove a variable; unknown when that is conditional or changes an earlier assignment."""
        changed = name in self.assigned and self.get(name) != value
        self.assigned.add(name)
        if self.since is not None:
            self.since.add(name)
        if self.blocks or self.parens or self.chained or changed or len(value or "") > _MAX_VALUE:
            self[name] = _UNKNOWN
        elif value is None:
            self.pop(name, None)
        else:
            self[name] = value

    def end_command(self, command: str, operator: str) -> None:
        """Follow ( ), && and || after a command."""
        self.parens = max(0, self.parens + (operator == "(") - (operator == ")"))
        if operator in ("&&", "||"):
            self.chained = True
        elif operator in (";", "&", ")") or (operator == "\n" and command.strip()):
            self.chained = False


def _parameter(body: str, quoted: bool, glued: bool, env: _ScriptEnv) -> str:
    """A ${...} body as text for _expand, with its default filled in; _UNKNOWN or _MANY for other forms."""
    m = _PARAMETER_RE.fullmatch(body)
    if not m:
        return _MANY if re.search(r"\[[@*]\]|\+", body) else _UNKNOWN
    name, colon, default = m.groups()
    if default is not None and env.since is not None and name not in env.since:
        return _UNKNOWN
    if default is None or (name in env and (env[name] or not colon)):
        return "${" + name + "}" if quoted or glued else "$" + name
    nested = _NESTED_RE.fullmatch(default)
    if nested:
        return _parameter(nested.group(1) or nested.group(2), quoted, glued, env)
    plain = _DEFAULT_RE.fullmatch(default)
    if not plain:
        return _UNKNOWN
    if quoted:
        return plain.group(2)
    return shlex.quote(plain.group(2)) if plain.group(1) else " ".join(map(shlex.quote, plain.group(2).split()))


def _substitution(text: str, i: int, quoted: bool, env: _ScriptEnv) -> tuple:
    """(text for _expand, next position) of the $ or ` expression at i."""
    after = text[i + 1:i + 2]
    if text[i] == "`":
        end = text.find("`", i + 1)
        return _UNKNOWN if quoted else _MANY, end + 1 if end > 0 else len(text)
    if after and after in "({":
        depth, closing = 0, {"(": ")", "{": "}"}[after]
        for n in range(i + 1, len(text)):
            depth += (text[n] == after) - (text[n] == closing)
            if not depth:
                glued = bool(re.match(r"\w", text[n + 1:n + 2]))
                unknown = _UNKNOWN if quoted else _MANY
                return (unknown if after == "(" else _parameter(text[i + 2:n], quoted, glued, env)), n + 1
        return _UNKNOWN, len(text)
    name = _NAME_RE.match(text, i + 1)
    if name:
        return _parameter(name.group(), quoted, False, env), name.end()
    if after and after in "@*":
        return _ALL_ARGS, i + 2
    if after and after in "#?$!-0123456789":
        return _UNKNOWN, i + 2
    return (_UNKNOWN, i + 1) if after and after in "\"'" and not quoted else (_DOLLAR, i + 1)


def _shell_commands(text: str, env: _ScriptEnv):
    """(command, operator that ends it) of a shell script, without comments and redirections.
    Literal $ signs become _DOLLAR; env is read again for every command."""
    out: list = []
    quoted, i, target = False, 0, None
    arithmetic = text.rfind("))")
    while i < len(text):
        c, two = text[i], text[i:i + 2]
        if c == "\\":
            out.append({"\\\n": "", "\\$": _DOLLAR}.get(two, two))
            i += 2
            continue
        if c in "$`":
            piece, i = _substitution(text, i, quoted, env)
            out.append(piece)
            continue
        if c == "'" and not quoted:
            end = text.find("'", i + 1)
            end = end if end > 0 else len(text)
            out.append(text[i:end + 1].replace("$", _DOLLAR))
            i = end + 1
            continue
        if c == '"':
            quoted = not quoted
        elif not quoted:
            if not out or out[-1][-1:] in (" ", "\t"):
                skip = _SKIP_RE.match(text, i)
                if skip:
                    i = skip.end()
                    continue
            operator = _SHELL_OPERATOR_RE.match(text, i)
            if target is not None and (operator or c in " \t"):
                del out[target:]
                target = None
            if two == "((" and i + 2 <= arithmetic:
                out.append(" ")
                i = text.find("))", i + 2) + 2
                continue
            if operator:
                op, i = operator.group(), operator.end()
                if op in ("<<", "<<-"):
                    raise _GaveUp
                if "<" in op or ">" in op:
                    out.append(" ")
                    target, i = len(out), re.compile(r"[ \t]*").match(text, i).end()
                    continue
                yield "".join(out), op
                out = []
                continue
        out.append(c)
        i += 1
    yield "".join(out[:target]), "\n"


def _hide_unknown(word: str) -> str:
    """The word with a value that has an unresolved part replaced by _UNKNOWN as a whole."""
    if not _VAR_RE.search(word):
        return word
    name, sep, _ = word.partition("=")
    keep = sep and (name.startswith("-") or _NAME_RE.fullmatch(name)) and not _VAR_RE.search(name)
    return name + sep + _UNKNOWN if keep else _UNKNOWN


def _may_hide_port(args: list) -> bool:
    """True when server arguments without --port have an unresolved word that could stand for one."""
    if any(w == "--port" or w.startswith("--port=") for w in args):
        return False
    for n, word in enumerate(args):
        before = args[n - 1] if n else ""
        value = before.startswith("-") and "=" not in before and not _SWITCH_RE.match(before)
        if not value and (_MANY in word or (_VAR_RE.fullmatch(word) and (n or not word.startswith("${")))):
            return True
    return False


def _assign(words: list, env: _ScriptEnv, array: bool) -> bool:
    """Record the variables a command sets or may set; False when it can also run a program."""
    declares = words[:1] and words[0] in ("export", "readonly", "declare", "local", "typeset")
    pairs = [_RECORD_RE.fullmatch(w) for w in words[bool(declares):]]
    if declares or all(pairs):
        for m in filter(None, pairs):
            env.record(m.group(1), _UNKNOWN if m.group(2) or (array and m is pairs[-1]) else m.group(3))
        return True
    n = next(n for n, m in enumerate(pairs) if not m)
    program, rest = words[n], words[n + 1:]
    if program == "unset":
        for name in rest:
            env.record(name, None)
    if program in _SETS_VARIABLES or (program == "printf" and rest[:1] == ["-v"]):
        env.since = set()
        env.update((name, _UNKNOWN) for name in rest if _NAME_RE.fullmatch(name))
    return program in ("echo", "printf")


def _script_commands(text: str, args: Optional[list], env: _ScriptEnv, clock: _ScriptClock):
    """Words of each command of a shell script that can run a program; assignments go into env.
    Raises _GaveUp when the script grows or takes too much."""
    grown = total = 0
    for command, end in _shell_commands(text, env):
        grown += sum(len(env.get(name, "")) for name in re.findall(r"\$\{?(\w+)", command))
        grown += command.count(_ALL_ARGS) * sum(len(a) + 1 for a in args or ())
        if grown > _SCRIPT_BYTES or clock.late():
            raise _GaveUp
        words: list = []
        for word in _expand(_split(command, shell=True), env):
            words += args if word == _ALL_ARGS and args is not None else [word.replace(_ALL_ARGS, _MANY)]
        total += len(words)
        if len(words) > _MAX_WORDS or total > _MAX_SCRIPT_WORDS:
            raise _GaveUp
        words = words[2:] if words[:1] == ["function"] else words
        while words and words[0] in _SHELL_KEYWORDS:
            keyword = words.pop(0)
            env.blocks = max(0, env.blocks + (keyword in _SHELL_OPENS) - (keyword in _SHELL_CLOSES))
            if keyword in ("for", "select", "case"):
                env.update((name, _UNKNOWN) for name in words[:1])
                words = []
        if words[:1] == ["shift"] or words[:2] == ["set", "--"]:
            args = None
        if not _assign(words, env, end == "(" and command.endswith("=")):
            yield words
        env.end_command(command, end)


def _unsure_launch(env: dict) -> _UnitLaunch:
    """The launch of a script that mentions the server but could not be followed: its settings are unknown."""
    return _UnitLaunch(["vllm", "serve", "--port", _UNKNOWN], env, False, True)


def _script_launch(text: str, args: Optional[list], env: dict, clock: _ScriptClock,
                   server: _Server = _VLLM_SERVER) -> Optional[_UnitLaunch]:
    """The server's first start command in a shell script, with its variables resolved, or None."""
    if server.word not in text.lower():
        return None
    if len(text) > _SCRIPT_BYTES or clock.late():
        return _unsure_launch(env)
    known, words, found = _ScriptEnv(env), [], None
    try:
        for words in _script_commands(text, args, known, clock):
            found = server.find(words)
            if found:
                break
    except _GaveUp:
        return _unsure_launch(env)
    if not found:
        return None
    head = len(words) - len(found[0])
    argv = [_hide_unknown(w) if w.startswith("-") or n < head and _ASSIGN_RE.fullmatch(w)
            else _UNKNOWN if n >= head and _VAR_RE.search(w) else w for n, w in enumerate(words)]
    argv += ["--port", _UNKNOWN] if _may_hide_port(found[0]) else []
    if _VAR_RE.search(known.get("VLLM_API_KEY", "")):
        known["VLLM_API_KEY"] = _UNKNOWN
    return _UnitLaunch([w.replace(_DOLLAR, "$") for w in argv],
                       {k: v.replace(_DOLLAR, "$") for k, v in known.items()}, False)


def _show(unit: str, run) -> dict:
    """The unit's properties and WorkingDirectory, with every ExecStart line kept and joined by newlines."""
    texts = []

    def keep(cmd, **kwargs):
        res = run([*cmd[:-1], cmd[-1] + ",WorkingDirectory"], **kwargs)
        texts.append(getattr(res, "stdout", "") or "")
        return res

    props = _systemctl_show(unit, keep)
    lines = re.findall(r"^ExecStart=(.+)$", "\n".join(texts), re.M)
    if lines:
        props["ExecStart"] = "\n".join(lines)
    return props


def _follow_script(line: str, props: dict, env: dict, clock: _ScriptClock,
                   server: _Server = _VLLM_SERVER) -> Optional[_UnitLaunch]:
    """The server's launch in the shell script an ExecStart line runs, or None; never raises."""
    with clock.script():
        try:
            text, args = _script(line, props, env)
        except Exception:
            clock.unreadable = True
            return None
        try:
            return _script_launch(text, args, env, clock, server)
        except Exception:
            return _unsure_launch(env)


def _unit_launch(props: dict, read=open, clock: Optional[_ScriptClock] = None,
                 server: _Server = _VLLM_SERVER) -> Optional[_UnitLaunch]:
    """The unit's first start command that runs the server, itself or in its shell script, or None."""
    exec_start = props.get("ExecStart", "")
    if props.get("LoadState") != "loaded":
        return None
    env, clock, unsure = _unit_env(props, read), clock or _ScriptClock(), None
    for line in exec_start.splitlines():
        argv = _start_command(line, env)
        if server.find(argv):
            return _UnitLaunch(argv, env, _helper_accepts(exec_start))
        launch = _follow_script(line, props, env, clock, server)
        if launch and not launch.unsure:
            return launch
        unsure = unsure or launch
    return unsure


def _systemctl(args: list, run) -> str:
    try:
        res = run(["systemctl", *args], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return ""
    return getattr(res, "stdout", "") or ""


def _vllm_unit_names(run) -> list:
    """Services whose start command or shell script mentions vllm, from unit files and units in memory."""
    listed = _systemctl(["list-unit-files", "--type=service", "--no-legend", "--plain"], run)
    listed += "\n" + _systemctl(["list-units", "--all", "--type=service", "--no-legend", "--plain"], run)
    words = [ln.split()[0] for ln in listed.splitlines() if ln.split()]
    names = list(dict.fromkeys(w for w in words if w.endswith(".service") and "@." not in w))
    if not names:
        return []
    out = []
    for block in _systemctl(["show", "-p", "Id,ExecStart,User,Environment,WorkingDirectory", "--", *names],
                            run).split("\n\n"):
        props = dict(re.findall(r"^(\w+)=(.*)$", block, re.M))
        env = _unit_env({"Environment": props.get("Environment", "")})
        for line in re.findall(r"^ExecStart=(.+)$", block, re.M):
            named = "vllm" in line.lower()
            if not named:
                with contextlib.suppress(Exception):
                    named = "vllm" in _script(line, props, env)[0].lower()
            if named and props.get("Id"):
                out.append(props["Id"])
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


def _has_own_network(proc_root: str, pid: int, cgroup: str) -> bool:
    """True for a process outside any service whose network is not this machine's: a container without a cgroup."""
    mine, host = (_file_id(os.path.join(proc_root, p, "net", "tcp")) for p in (str(pid), ""))
    return bool(mine and host and mine != host) and not re.search(r"\.service\s*$", cgroup, re.M)


def _read_proc(proc_root: str, pid: int, argv: list, show, want: str, given: bool) -> Optional[tuple]:
    """(the process, whether it was renamed) for a vLLM server's process, else None.
    own_unit: its unit's start command surely runs vLLM, or the unit is the given one."""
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
    own_unit = bool((launch and not launch.unsure) or (unit == want and given))
    if props.get("LoadState") != "loaded" or unit in _AGENT_UNITS or not (
            launch or own_unit or _belongs(status, pid, main_pid, props.get("User", ""))):
        unit, props, unit_env = "", {}, {}
    uid = _uid(status)
    own_net = not container and not unit and _has_own_network(proc_root, pid, cgroup)
    rootless = own_net or (container and bool(_USER_CGROUP_RE.search(cgroup)))
    container = container or own_net
    owner = _USER_UID_RE.search(cgroup) if rootless else None
    direct = bool(launch and launch.direct) if unit else is_direct_launch(argv)
    own_unit = own_unit and bool(unit)
    trusted = own_unit or (container and not rootless) or (
        int(owner.group(1)) in (0, os.geteuid()) if owner else _trusted_owner(status))
    return _Proc(pid, int(owner.group(1)) if owner else uid, launch.argv if was_renamed else argv,
                 unit_env, unit, props, container, rootless,
                 direct, trusted, own_unit), was_renamed


def _scan(proc_root: str, run, read, want: str, given: bool, clock: _ScriptClock) -> tuple:
    """(vLLM server processes by pid, root's docker-proxy command lines, rootless network helpers).
    No process environment is read here."""
    try:
        pids = sorted(int(n) for n in os.listdir(proc_root) if re.fullmatch(r"[0-9]+", n))
    except OSError:
        return [], [], []
    procs, renamed, proxies, helpers, shown = [], [], [], [], {}

    def show(unit):
        if unit not in shown:
            props = _show(unit, run)
            launch = _unit_launch(props, read, _ScriptClock() if unit == want else clock)
            main = "" if launch else _systemctl(["show", "-p", "MainPID", "--", unit], run)
            m = re.search(r"^MainPID=(\d+)$", main, re.M)
            env = launch.env if launch else _unit_env(props, read)
            shown[unit] = (props, launch, env, m.group(1) if m else "")
        return shown[unit]

    for pid in pids:
        try:
            argv = _cmdline(proc_root, pid)
            if argv and _base(argv[0]) == "docker-proxy":
                if re.search(r"^Uid:\s+0\s", _read(os.path.join(proc_root, str(pid), "status")), re.M):
                    proxies.append(argv)
                continue
            if argv and _base(argv[0]) in (*_PASTA, _ROOTLESSPORT, _ROOTLESS_PROXY, _SLIRP, _ROOTLESSKIT):
                uid = _uid(_read(os.path.join(proc_root, str(pid), "status")))
                helpers.append(_NetHelper(pid, uid, argv))
                continue
            found = _read_proc(proc_root, pid, argv, show, want, given) if argv else None
        except Exception:
            continue
        if not found:
            continue
        proc, was_renamed = found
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
        self.rootless_proxies = [h for h in helpers if _base(h.argv[0]) == _ROOTLESS_PROXY]
        self.slirps = [h for h in helpers if _base(h.argv[0]) == _SLIRP]
        self.rootlesskits = [h for h in helpers if _base(h.argv[0]) == _ROOTLESSKIT]
        self.rootless: list = []
        self.plain: dict = {}
        self.nets: dict = {}
        self.rootlessports = [h for h in helpers if _base(h.argv[0]) == _ROOTLESSPORT]
        self.answers: dict = {}
        self.seen: dict = {}
        self.gone: set = set()
        self.clock = _ScriptClock()
        self.fds: dict = {}
        self.below: Optional[dict] = None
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
        rows = self.answering(port, address)
        if not rows:
            return "none"
        return "ok" if all(li.uid in uids for li in rows) else "bad"

    def answering(self, port: Optional[int], address: str) -> list:
        """The listeners that get a connection to this address and port."""
        here = [li for li in self.listeners or () if li.port == port]
        wild = _WILDCARDS[1:] if ":" in address else _WILDCARDS
        return next((rows for rows in ([li for li in here if li.ip == ip] for ip in (address, *wild)) if rows), [])

    def inodes(self, pid) -> Optional[set]:
        """Socket inodes a process holds, None when they cannot be read; read once per run."""
        if pid not in self.fds:
            self.fds[pid] = _socket_inodes(os.path.join(self.proc_root, str(pid)))
        return self.fds[pid]

    def descendants(self, pid: int) -> list:
        """Every process below this one."""
        if self.below is None:
            self.below = {}
            for name in os.listdir(self.proc_root):
                status = _read(os.path.join(self.proc_root, name, "status")) if name.isdigit() else ""
                m = re.search(r"^PPid:\s+(\d+)", status, re.M)
                if m:
                    self.below.setdefault(int(m.group(1)), []).append(int(name))
        out, seen = [pid], {pid}
        for parent in out:
            new = [p for p in self.below.get(parent, ()) if p not in seen]
            seen.update(new)
            out += new
        return out[1:]

    def held(self, proc: _Proc, rows: list) -> list:
        """Those listeners that the process or its descendants hold, by user when its sockets cannot be read."""
        inodes = self.inodes(proc.pid)
        if inodes is None:
            return [li for li in rows if li.uid == proc.uid]
        if any(li.inode not in inodes for li in rows):
            inodes = inodes.union(*(self.inodes(p) or () for p in self.descendants(proc.pid)))
        return [li for li in rows if li.inode in inodes]

    def bound(self, port: Optional[int], address: str, held) -> str:
        """The widest address of the port's listeners that held() keeps, the used one before other single ones."""
        ips = {li.ip for li in held([li for li in self.listeners or () if li.port == port])}
        return next((ip for ip in ("::", "0.0.0.0", address, *sorted(ips)) if ip in ips), "")

    def choose(self, procs: list) -> list:
        """The processes to examine, with VLLM_API_KEY; at most _MAX_OTHERS outside a service or system container.
        Those on the saved port come first, then trusted ones, then listening ones."""
        others = [p for p in procs if not p.unit and (p.rootless or not p.container)]

        def rank(proc):
            inodes = None if proc.container else self.inodes(proc.pid)
            ports = {li.port for li in self.listeners or ()
                     if (li.uid == proc.uid if inodes is None else li.inode in inodes)}
            return self.hint not in ports, not proc.trusted, not ports, proc.pid

        if len(others) > _MAX_OTHERS:
            dropped = {p.pid for p in sorted(others, key=rank)[_MAX_OTHERS:]}
            procs = [p for p in procs if p.pid not in dropped]
        return [p._replace(env=dict(p.env, **_environ(self.proc_root, p.pid))) for p in procs]

    def forwarded(self, address: str) -> set:
        """Host ports that docker-proxy holds at this address."""
        return {_port(flag_value(a, "-host-port")) for a in self.proxies
                if flag_value(a, "-host-ip") in ("", address, *_WILDCARDS)}

    def own_ports(self, proc: _Proc) -> Optional[list]:
        """TCP ports the process listens on (a container's in its own network), or None when unreadable."""
        inodes = self.inodes(proc.pid)
        net = os.path.join(self.proc_root, str(proc.pid), "net")
        table = _listeners(net) if proc.container else self.listeners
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

    def crowded(self, proc: _Proc, port: Optional[int], any_port: bool = False) -> bool:
        """True when several rootless containers of the same user serve on the same (or any) container port."""
        host, nets = self.net_id(), set()
        for other in self.rootless:
            if other.uid == proc.uid and (any_port or launch_settings(other.argv, other.env)["port"] == port):
                nets.add(self.net_id(other.pid))
        return len(nets - {None, host}) > 1

    def container_ips(self, proc: _Proc) -> set:
        """The addresses in a container's network; read once per run."""
        if proc.pid not in self.nets:
            self.nets[proc.pid] = _own_ips(os.path.join(self.proc_root, str(proc.pid), "net"))
        return self.nets[proc.pid]

    def tied(self, proc: _Proc, helper: _NetHelper) -> Optional[bool]:
        """Whether a pasta or slirp4netns process serves this container's network, None when that cannot be read."""
        slirp = _base(helper.argv[0]) == _SLIRP
        path = "".join(helper.argv[-2:-1]) if slirp else flag_value(helper.argv, "--netns")
        outside = self.outer_parent(proc)
        if not outside or not path.startswith("/"):
            return None
        mine = _file_id(os.path.join(self.proc_root, str(proc.pid), "ns", "net"))
        served = _file_id(os.path.join(self.proc_root, outside, "root", path.lstrip("/")))
        return mine == served if mine and served and mine[0] == served[0] else None

    def held_by(self, helper: _NetHelper) -> list:
        """This machine's listeners that a rootlessport or slirp4netns process holds, empty when unreadable."""
        inodes = self.inodes(helper.pid) or ()
        return [li for li in self.listeners or () if li.inode in inodes]

    def rootless_ports(self, proc: _Proc, port: Optional[int]) -> tuple:
        """Host ports forwarded to a rootless container: (all, those likely to lead to port, exact source)."""
        ips = self.container_ips(proc)
        proxies = [h.argv for h in self.rootless_proxies if h.uid == proc.uid and ips]
        pairs = self.reachable(_published_ports(proxies, port, ips))
        if pairs:
            return pairs, pairs, _ROOTLESS_PROXY
        net = self.net_id(proc.pid)
        ports = [h for h in self.rootlessports if h.uid == proc.uid and net and self.net_id(h.pid) == net]
        slirp = [h for h in self.slirps if h.uid == proc.uid and self.inodes(h.pid) is not None and self.tied(proc, h)]
        if slirp and not ports and not any(self.held_by(h) for h in slirp):
            return [], [], _SLIRP
        ports = ports or slirp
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

    def plain_held(self, port: Optional[int]) -> bool:
        """True when a vLLM outside any container was started for this port and holds it."""
        rows = [li for li in self.listeners or () if li.port == port]
        return bool(rows) and any(self.held(p, rows) for p in self.plain.get(port, ()))

    def rootless_held(self, port: Optional[int], proc: _Proc) -> bool:
        """True when the host port is known to lead to another container of this user."""
        uid, ips = proc.uid, {str(ip) for ip in self.container_ips(proc)}
        if any(_port(flag_value(h.argv, "-host-port")) == port and flag_value(h.argv, "-container-ip") not in ips
               for h in self.rootless_proxies if h.uid == uid):
            return True
        others = [h for h in self.slirps if h.uid == uid and self.tied(proc, h) is False]
        return any(port and first <= port <= last for h in self.pastas if h.uid == uid
                   for _, first, last, target in _pasta_maps(h.argv) if (first, last, target) != _EVERY_PORT) \
            or any(li.port == port for h in (*self.rootlessports, *others) if h.uid == uid for li in self.held_by(h))

    def guessed_ports(self, proc: _Proc) -> list:
        """(address, port) of up to _MAX_GUESSES ports of a rootless container's user, when its helper is unreadable."""
        net = self.net_id(proc.pid)
        mine = [h for h in (*self.rootlesskits, *self.rootlessports, *self.pastas, *self.slirps) if h.uid == proc.uid]
        hidden = any(
            h in self.rootlesskits
            or (h in self.rootlessports and self.net_id(h.pid) in (net, None) and self.inodes(h.pid) is None)
            or (h in self.pastas and self.tied(proc, h) is None)
            or (h in self.slirps and self.tied(proc, h) is not False)
            for h in mine)
        places: dict = {}
        for li in sorted(self.listeners or (), key=lambda li: li.port) if hidden else ():
            address = _address(li.ip, self.ips)
            if li.uid != proc.uid or li.port in self.forwarded(address) or self.rootless_held(li.port, proc):
                continue
            if li.port not in places and len(places) == _MAX_GUESSES:
                break
            places.setdefault(li.port, []).extend((address, "::1") if li.ip == "::" else (address,))
        return [(address, port) for port, addresses in places.items() for address in dict.fromkeys(addresses)]

    def pick_port(self, proc: _Proc, settings: dict, tls: bool) -> tuple:
        """(address, port, answer, tied, holds): where this vLLM answers, else its configured port, None if not its own.
        tied is False when another container of the same user may have answered; holds is Detection.holds_port."""
        port = settings["port"]
        own = None if proc.container and not proc.rootless else self.own_ports(proc)
        ips = self.container_ips(proc) if proc.container else set()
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
            return address, self.hint if answer else None, answer, False, False
        known = not isolated or exact in (_PASTA[0], _ROOTLESS_PROXY) or (bool(published) and not proc.rootless)
        places = list(published)
        if not published and not exact:
            places = likely = [(address, port)]
        places = sorted(places, key=lambda at: at[1] != self.hint)
        likely = sorted(likely, key=lambda at: at[1] != self.hint)
        if own and not proc.container:
            places += [(address, p) for p in own]
        if likely and not published and (port is None or settings["config_file"] or proc.container):
            places.append((address, self.hint))
        guesses = self.guessed_ports(proc) if proc.rootless and isolated and not published and not exact else []
        guesses = [at for at in guesses if at not in places]
        places += guesses

        def holds(at, answered):
            if proc.rootless and isolated:
                return self.holder(at[1], at[0], (proc.uid,)) == "ok"
            if isolated:
                return (answered or at in published) and self.holder(at[1], at[0], (0,)) == "ok"
            rows = self.answering(at[1], at[0])
            return bool(rows) and self.held(proc, rows) == rows

        def state(at):
            if at in published and not proc.rootless:
                return "ok"
            other = proc.rootless and at not in published and (
                self.rootless_held(at[1], proc) or (isolated and self.plain_held(at[1])))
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
                tied = at not in guesses or not self.crowded(proc, port, any_port=True)
                return at[0], at[1], answer, tied, tied and holds(at, True)
        if isolated and not proc.rootless and not published:
            for ip in sorted((i for i in ips - self.ips if not i.is_loopback), key=lambda i: (i.version, i)):
                usable = not ip.is_link_local and _attached(ip, self.routes)
                answer = self.ask(port, str(ip), tls) if usable else ""
                if answer:
                    return str(ip), port, answer, True, True
        found = state(likely[0]) if likely else "bad"
        refused = likely and any(self.denied(p, a, tls, known) for a, p in places if p == likely[0][1])
        if found == "bad" or refused or (isolated and not exact and (foreign or found == "none")):
            return address, None, "", True, False
        return likely[0][0], likely[0][1], "", True, holds(likely[0], False)

    def from_proc(self, proc: _Proc) -> tuple:
        """(detection, answer) for one process."""
        if proc.pid in self.seen:
            return self.seen[proc.pid]
        settings = launch_settings(proc.argv, proc.env)
        tls = _uses_tls(proc.argv)
        address, port, answer, tied, holds = self.pick_port(proc, settings, tls)
        if not _cmdline(self.proc_root, proc.pid):
            raise ProcessLookupError(proc.pid)
        if not tied:
            det = Detection(found=True, running=True, container=True, port=port, needs_key=answer == "key",
                            api_url=_api_url(address, port, tls), stable_url=port is not None,
                            identified=bool(answer))
            self.seen[proc.pid] = det, answer
            return det, answer
        det = _detection(settings, port, answer, address, tls, proc.container, proc.direct)
        det.running, det.pid, det.holds_port, det.trusted = True, proc.pid, holds, proc.trusted and holds
        if not proc.container:
            det.listen = self.bound(port, address, lambda rows: self.held(proc, rows))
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

    def from_unit(self, name: str, run, read, given: Optional[bool] = None) -> Optional[Detection]:
        """A detection from a unit's start command alone; an active unit counts as running.
        given is None unless it is the configured unit; an unsure start command counts only for that one."""
        try:
            props = _show(name, run)
            launch = _unit_launch(props, read, self.clock if given is None else _ScriptClock())
            if not launch or (launch.unsure and given is None):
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
            uid = _user_uid(props.get("User", ""))
            state = "bad" if taken else self.holder(port, address, (0, uid))
            answer = self.ask(port, address, tls) if running and state in ("ok", "") else ""
            port = None if state == "bad" or self.denied(port, address, tls, True) else port
            det = _detection(settings, port, answer, address, tls, container, launch.direct)
            det.holds_port = running and self.holder(port, address, (uid,)) == "ok"
            if running and not container:
                det.listen = self.bound(port, address, lambda rows: [li for li in rows if li.uid == uid])
        except Exception:
            return None
        _set_unit(det, name, props)
        det.process_user, det.running, det.trusted = det.unit_user, running, det.holds_port or not running
        det.trusted = det.trusted and (bool(given) or not launch.unsure)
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
    clock = _ScriptClock()
    procs, proxies, helpers = _scan(proc_root, run, read, want, unit_given, clock)
    now = _Pass(_port(str(port_hint)), proxies, helpers, proc_root, probe)
    now.clock = clock
    now.rootless = [p for p in procs if p.rootless]
    for proc in (p for p in procs if not p.container):
        now.plain.setdefault(launch_settings(proc.argv, proc.env)["port"], []).append(proc)
    procs = now.choose(procs)
    services = sorted((p for p in procs if p.own_unit), key=lambda p: p.unit != want)
    system = [p for p in procs if p.container and not p.rootless]
    others = [p for p in procs if not p.unit and p not in system]
    det = (now.best(services, want) or now.best(system, identified=True)
           or now.started([p for p in procs if p.unit and not p.own_unit], others))
    if not det and want:
        det = now.from_unit(want, run, read, unit_given)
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


def _open_safe(path: str, user: str = ""):
    """open() for a file that only root, this program's user or the given user can change, else OSError."""
    fh = open(path)
    try:
        if _safe_owner(os.fstat(fh.fileno()), user) and _safe_owner(os.stat(os.path.dirname(path)), user):
            return fh
        raise PermissionError(path)
    except BaseException:
        fh.close()
        raise


def _container_hides_vllm(args: list) -> bool:
    """True when a docker, podman or nerdctl command names no image, or one that may be vLLM's."""
    start = next((n for n, w in enumerate(args) if w in ("run", "create")), None)
    if start is None:
        return True
    for n in range(start + 1, len(args)):
        before = args[n - 1]
        switch = n == start + 1 or not before.startswith("-") or "=" in before or before in _CONTAINER_SWITCHES \
            or re.fullmatch(r"-[ditP]+", before)
        if switch and not args[n].startswith("-"):
            return "vllm" in args[n].lower() or bool(_VAR_RE.search(args[n]))
    return True


def _command_hides_vllm(argv: list, user: str, in_script: bool) -> bool:
    """True when a command may start vLLM in a way that cannot be seen: a container tool, wrapper or interpreter."""
    argv = list(itertools.dropwhile(lambda w: _ASSIGN_RE.fullmatch(w) or w in ("exec", "command"), argv))
    name = _base(argv[0]) if argv else ""
    if name in _CONTAINER_CMDS:
        return _container_hides_vllm(argv[1:])
    if name in (*_COMPOSE_CMDS, *_WRAPPER_CMDS) or _INTERPRETER_RE.fullmatch(name):
        return True
    if argv and _VAR_RE.search(argv[0]):
        return True
    if in_script and name in _SHELLS:
        return True
    first = ""
    if argv and argv[0].startswith("/") and os.path.isfile(argv[0]):
        with contextlib.suppress(OSError, UnicodeDecodeError), _open_safe(argv[0], user) as fh:
            first = fh.readline(256)
    return first.startswith("#!") and (in_script or not _runs_in_shell(first))


def _hides_vllm(props: dict, clock: _ScriptClock) -> bool:
    """True when a unit's start command, or its shell script, may start vLLM in a way that cannot be seen."""
    env, user = _unit_env(props, _open_safe), props.get("User", "")
    for line in props.get("ExecStart", "").splitlines():
        argv = _start_command(line, env)
        if _command_hides_vllm(argv, user, False):
            return True
        inline = next((n for n, w in enumerate(argv) if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", w)), 0)
        text, args = " ".join(argv[inline + 1:]) if inline and _base(argv[0]) in _SHELLS else "", []
        with clock.script():
            text, args = (text, args) if text else _script(line, props, env)
            commands = _script_commands(text, args, _ScriptEnv(env), clock)
            if any(_command_hides_vllm(words, user, True) for words in commands):
                return True
    return False


def _is_vllm_process(proc_root: str, pid: str) -> bool:
    return _server_args(_cmdline(proc_root, pid)) is not None


def _is_llama_process(proc_root: str, pid: str) -> bool:
    """True when the process's program file is llama-server, outside a container."""
    try:
        exe = os.readlink(os.path.join(proc_root, pid, "exe"))
    except OSError:
        return False
    return _base(re.sub(r" \(deleted\)$", "", exe)) == _LLAMA \
        and not _CONTAINER_RE.search(_read(os.path.join(proc_root, pid, "cgroup")))


def _service_runs(unit: str, server: _Server, is_process, clock: _ScriptClock, proc_root: str, run) -> tuple:
    """(answer, properties, launch) for a service. The answer is 'yes', 'no', 'missing' (no such service),
    'unknown' (systemd gives no answer) or '' when neither its command nor its process shows the server."""
    name = unit if unit.endswith(".service") else unit + ".service"
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*\.service", name) or "@." in name or name in _AGENT_UNITS:
        return "no", {}, None
    props = _show(name, run)
    if not props.get("LoadState"):
        return "unknown", props, None
    if props["LoadState"] != "loaded":
        return "missing" if props["LoadState"] == "not-found" else "no", props, None
    launch = _unit_launch(props, _open_safe, clock, server)
    if launch and not launch.unsure:
        return "yes", props, launch
    m = re.search(r"^MainPID=(\d+)$", _systemctl(["show", "-p", "MainPID", "--", name], run), re.M)
    if not m:
        return "unknown", props, launch
    user = props.get("User", "")
    allowed = {0, _user_uid(user)}
    for pid in os.listdir(proc_root) if m.group(1) != "0" else ():
        status = _read(os.path.join(proc_root, pid, "status")) if pid.isdigit() else ""
        ids = re.search(r"^Uid:((?:\s+\d+)+)", status, re.M)
        if ids and {int(u) for u in ids.group(1).split()} <= allowed \
                and _belongs(status, int(pid), m.group(1), user) and is_process(proc_root, pid):
            return "yes", props, launch
    return "", props, launch


def runs_vllm(unit: str, *, proc_root: str = "/proc", run=subprocess.run) -> str:
    """'yes' when a loaded service's command, script, main process or its direct child is vLLM, else 'no'.
    'unknown' when systemd gives no answer or the command or script may hide vLLM."""
    clock = _ScriptClock()
    try:
        said, props, launch = _service_runs(unit, _VLLM_SERVER, _is_vllm_process, clock, proc_root, run)
        if said:
            return "no" if said == "missing" else said
        return "unknown" if launch or clock.unreadable or _hides_vllm(props, clock) else "no"
    except Exception:
        return "unknown"


def runs_llama(unit: str, *, proc_root: str = "/proc", run=subprocess.run) -> str:
    """'yes' when a loaded service's command, script, main process or its direct child is llama-server, else 'no'.
    'missing' when there is no such service, 'unknown' when the check could not run."""
    clock = _ScriptClock()
    try:
        said = _service_runs(unit, _LLAMA_SERVER, _is_llama_process, clock, proc_root, run)[0]
        return said or ("unknown" if clock.ran_out else "no")
    except Exception:
        return "unknown"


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
    asked = raw[0].split("=", 1)[0] if raw else ""
    if asked in ("--runs-vllm", "--runs-llama"):
        answer = runs_vllm if asked == "--runs-vllm" else runs_llama
        print(answer(flag_value(raw, asked)), flush=True)
        return 0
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
