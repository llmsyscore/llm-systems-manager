# agent/tests/test_vllm_svcconfig.py
"""#125: vLLM svcconfig — ExecStart parse keeps positionals in the command
head; POST token stream + baked-unit mismatch refusal; LoRA opt-in guard."""
from __future__ import annotations

import os
import pwd
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests._vllm_load import load_vllm

vllm = load_vllm()

UNIT = """[Service]
ExecStart="/opt/vllm/bin/vllm" serve meta-llama/Llama-3-8B --host 127.0.0.1 --port 8000 --gpu-memory-utilization 0.9 --enable-lora
"""


HELPER_TMPL = Path(__file__).resolve().parents[1] / "install" / "llm-svcconfig-apply.sh.tmpl"


class _Host:
    """A temp host: /etc and vendor unit folders, drop-ins and the facts systemd reports about them."""

    def __init__(self, root):
        self.root, self.etc, self.lib = root, root / "etc", root / "lib"
        self.etc.mkdir()
        self.lib.mkdir()
        self.info = {"unit_path": "", "load_state": "loaded", "unit_user": pwd.getpwuid(os.geteuid()).pw_name, "systemctl_available": True}
        self.agent_dropin = self.etc / "vllm.service.d" / "50-llm-systems-agent.conf"

    def facts(self):
        return {**self.info, "drop_ins": sorted(str(f) for f in (self.etc / "vllm.service.d").glob("*.conf"))}

    def helper(self, version):
        (self.root / "helper").write_text(f"# SVCCONFIG_WRAPPER_VERSION={version}\n")

    def unit(self, text, vendor=False):
        path = (self.lib if vendor else self.etc) / "vllm.service"
        path.write_text(text)
        self.info["unit_path"] = str(path)
        return path

    def execstart(self, value, vendor=False, version=3):
        if vendor and version is not None:
            self.helper(version)
        return self.unit(f"[Unit]\nDescription=x\n\n[Service]\nUser=me\nExecStart={value}\nRestart=always\n", vendor)

    def dropin(self, text, name="override.conf"):
        folder = self.etc / "vllm.service.d"
        folder.mkdir(exist_ok=True)
        (folder / name).write_text(text)
        return folder / name


@pytest.fixture(autouse=True)
def host(tmp_path, monkeypatch):
    root = tmp_path / "host"
    root.mkdir()
    h = _Host(root)
    h.unit(UNIT)
    monkeypatch.setattr(vllm, "_unit_info", lambda unit: h.facts(), raising=False)
    monkeypatch.setattr(vllm, "_UNIT_ETC", str(h.etc), raising=False)
    monkeypatch.setattr(vllm, "_install_type", lambda: "script")
    monkeypatch.setattr(vllm, "_root_update_cmd", lambda: "sudo do-the-update")
    monkeypatch.setattr(vllm, "_vllm_svc_file_path", lambda: "/etc/systemd/system/vllm.service")
    monkeypatch.setattr(vllm, "_SVCCONFIG_WRAPPER", str(root / "helper"), raising=False)
    return h


def test_parse_execstart_head_and_flags():
    head, args = vllm._parse_vllm_execstart(UNIT)
    assert head == "/opt/vllm/bin/vllm serve meta-llama/Llama-3-8B"
    assert {"flag": "--host", "value": "127.0.0.1", "bool": False} in args
    assert {"flag": "--gpu-memory-utilization", "value": "0.9", "bool": False} in args
    assert {"flag": "--enable-lora", "value": None, "bool": True} in args


def test_parse_execstart_missing_returns_none():
    head, args = vllm._parse_vllm_execstart("[Service]\nUser=x\n")
    assert head is None and args == []


def test_tokens_roundtrip():
    head, args = vllm._parse_vllm_execstart(UNIT)
    toks = vllm._svcconfig_tokens(head, args)
    assert toks[:3] == ["/opt/vllm/bin/vllm", "serve", "meta-llama/Llama-3-8B"]
    assert "--enable-lora" in toks and "0.9" in toks


def test_tokens_reject_newline():
    assert vllm._svcconfig_tokens(
        "vllm serve m", [{"flag": "--x\n", "value": None, "bool": True}]) is None


@pytest.fixture
def ctx():
    cfg = SimpleNamespace(
        VLLM_ENABLED=True,
        VLLM_LORA_ENABLED=False,
        VLLM_SYSTEMD_UNIT="vllm.service",
        VLLM_API_URL="http://localhost:8000",
    )
    context = SimpleNamespace(config=cfg, check_bearer=lambda *_: None)
    vllm.set_context(context)
    return context


def _wrapper_file(tmp_path, unit_path):
    wf = tmp_path / "llm-vllm-svcconfig-apply"
    wf.write_text(f"#!/usr/bin/env bash\nUNIT_PATH='{unit_path}'\n")
    return wf


BODY = {"binary": "/opt/vllm/bin/vllm serve m1",
        "args": [{"flag": "--port", "value": "8000", "bool": False}]}


def test_post_refuses_on_baked_unit_mismatch(ctx, tmp_path, monkeypatch):
    wf = _wrapper_file(tmp_path, "/etc/systemd/system/other.service")
    monkeypatch.setattr(vllm, "_VLLM_SVCCONFIG_WRAPPER", str(wf))
    monkeypatch.setattr(vllm.subprocess, "run",
                        lambda *a, **k: pytest.fail("wrapper must not run on mismatch"))
    r = vllm.vllm_svcconfig_post(dict(BODY))
    assert r["ok"] is False
    assert "baked for" in r["error"] and "vllm.service" in r["error"]


def test_post_proceeds_when_baked_unit_matches(ctx, tmp_path, monkeypatch):
    wf = _wrapper_file(tmp_path, "/etc/systemd/system/vllm.service")
    monkeypatch.setattr(vllm, "_VLLM_SVCCONFIG_WRAPPER", str(wf))
    calls = []
    monkeypatch.setattr(
        vllm.subprocess, "run",
        lambda *a, **k: calls.append((a, k)) or SimpleNamespace(returncode=0, stderr=b""))
    r = vllm.vllm_svcconfig_post(dict(BODY))
    assert r == {"ok": True}
    assert len(calls) == 1
    payload = calls[0][1]["input"].decode()
    assert payload.splitlines()[:3] == ["/opt/vllm/bin/vllm", "serve", "m1"]


def test_lora_guard_503_when_disabled(ctx):
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        vllm.vllm_lora_load({"lora_name": "a", "lora_path": "/x"})
    assert ei.value.status_code == 503


def test_openai_routes_registered():
    paths = {(m, p) for m, p, _ in vllm._ROUTES}
    assert ("POST", "/vllm/openai/chat/completions") in paths
    assert ("POST", "/vllm/openai/completions") in paths
    assert ("GET", "/vllm/server/svcconfig") in paths
    assert ("POST", "/vllm/server/svcconfig") in paths
    assert ("POST", "/vllm/lora/load") in paths
    assert ("POST", "/vllm/lora/unload") in paths


# ── #1421: every token of the start command is kept ──

PY = "/opt/v/bin/python"
ROUND_TRIPS = [
    ("vllm serve org/m --port 8000", 3),
    ("python -m vllm serve org/m --port 1", 5),
    ("python -m vllm.entrypoints.openai.api_server --model org/m", 3),
    ("vllm serve --port 8000 org/m", 2),
    ("vllm serve org/m --lora-modules a=/x b=/y", 3),
    ("vllm serve org/m --speculative-config '{\"a\": 1}'", 3),
    ("vllm serve ${MODEL} --port ${PORT}", 3),
]


@pytest.mark.parametrize("cmd,head_len", ROUND_TRIPS)
def test_round_trip(host, cmd, head_len):
    tokens = shlex.split("/opt/v/bin/" + cmd)
    host.execstart("/opt/v/bin/" + cmd)
    ex = vllm.read_exec("vllm.service")
    assert ex["ok"] and ex["editable"] and ex["reason"] == "" and ex["tokens"] == tokens
    head, args = vllm.split_exec(tokens)
    assert head == tokens[:head_len]
    assert vllm._shared.build_svcconfig_tokens(head, args) == tokens
    shown, shown_args = vllm._parse_vllm_execstart(f"[Service]\nExecStart=/opt/v/bin/{cmd}\n")
    assert vllm._svcconfig_tokens(shown, shown_args) == tokens


def test_unpaired_tokens_get_their_own_row():
    _head, args = vllm.split_exec(shlex.split("vllm serve --port 8000 org/m"))
    assert args == [{"flag": "--port", "value": "8000", "bool": False}, {"flag": "org/m", "value": None, "bool": True}]


@pytest.mark.parametrize("switch", ["--enable-prefix-caching", "--no-enable-prefix-caching", "--enable_prefix_caching"])
def test_prefix_caching_switch_never_takes_the_model(switch):
    _head, args = vllm.split_exec(["vllm", "serve", switch, "org/m"])
    assert args == [{"flag": switch, "value": None, "bool": True}, {"flag": "org/m", "value": None, "bool": True}]


def test_binary_field_keeps_a_model_path_with_spaces(ctx, host):
    host.execstart(PY + ' -m vllm serve "/srv/my models/m" --port 1')
    got = vllm.vllm_svcconfig_get()
    assert shlex.split(got["binary"]) == [PY, "-m", "vllm", "serve", "/srv/my models/m"]


def test_get_adds_editable_and_reason_to_the_same_shape(ctx, host):
    host.execstart("/opt/v/bin/vllm serve ${MODEL} --port 1")
    assert vllm.vllm_svcconfig_get() == {
        "ok": True, "binary": "/opt/v/bin/vllm serve ${MODEL}",
        "args": [{"flag": "--port", "value": "1", "bool": False}], "editable": True, "reason": ""}


def _not_editable(words):
    ex = vllm.read_exec("vllm.service")
    assert ex["ok"] is True and ex["editable"] is False
    assert words in ex["reason"] and ex["reason"].endswith("Edit the service file by hand.")
    return ex


def test_multiline_not_editable(host):
    host.execstart("/opt/v/bin/vllm serve org/m \\\n  # note\n  --port 8000 \\\n  --enable-lora")
    ex = _not_editable("several lines")
    assert ex["tokens"] == ["/opt/v/bin/vllm", "serve", "org/m", "--port", "8000", "--enable-lora"]


@pytest.mark.parametrize("value", [
    "/opt/v/bin/vllm serve org/m\nExecStart=/bin/true", "/opt/v/bin/vllm serve org/m ; /bin/true"])
def test_two_execstarts_not_editable(host, value):
    host.execstart(value)
    assert _not_editable("more than one")["tokens"] == ["/opt/v/bin/vllm", "serve", "org/m"]


@pytest.mark.parametrize("prefix", ["-", "@", ":", "+", "!", "!!", "-:"])
def test_prefix_not_editable(host, prefix):
    host.execstart(prefix + "/opt/v/bin/vllm serve org/m")
    assert _not_editable("special character")["tokens"][0] == "/opt/v/bin/vllm"


def test_etc_unit_with_dropin_not_editable(host):
    host.execstart("/opt/v/bin/vllm serve org/old")
    host.dropin("[Service]\nExecStart=\nExecStart=/opt/v/bin/vllm serve org/new\n")
    assert _not_editable("override.conf")["tokens"][-1] == "org/new"


def test_etc_unit_with_an_unrelated_dropin_stays_editable(host):
    host.execstart("/opt/v/bin/vllm serve org/m")
    host.dropin("[Service]\nEnvironment=ExecStart=1\n")
    assert vllm.read_exec("vllm.service")["editable"] is True


@pytest.mark.parametrize("text", [
    "[Service]\nExecStart=\nExecStart=/opt/v/bin/vllm serve m\n",
    "[Service]\nExecStart = /opt/v/bin/vllm serve m\n",
    "[Service]\nEnvironment=A=1 \\\nExecStart=B=2\nExecStart=/opt/v/bin/vllm serve m\n"])
def test_line_the_helper_would_miss_not_editable(host, text):
    host.unit(text)
    assert _not_editable("")["tokens"] == ["/opt/v/bin/vllm", "serve", "m"]


@pytest.mark.parametrize("part", ["it\\'s", "';'", "\\;", "''", "a\\tb"])
def test_token_the_helper_cannot_write_not_editable(host, part):
    host.execstart(f"/opt/v/bin/vllm serve m --x {part}")
    _not_editable("unchanged")


@pytest.mark.parametrize("value,tokens", [
    ("a\"b c\"d", ["ab cd"]), ("'{\"a\": 1}'", ['{"a": 1}']), ("'x\\\"y'", ['x"y']), ("\\x41\\s1", ["A 1"]),
    ("\\d", ["\\d"]), ('"\\\\"', ["\\"]), ("\\xe2\\x82\\xac \\u20ac \\101", ["\u20ac", "\u20ac", "A"]),
    ("$N ${M} %h %%", ["$N", "${M}", "%h", "%%"])])
def test_words_split_as_systemd_does(host, value, tokens):
    host.execstart("/b/vllm serve " + value)
    assert vllm.read_exec("vllm.service")["tokens"] == ["/b/vllm", "serve", *tokens]


def test_unclosed_quote_is_a_plain_error(ctx, host):
    host.execstart('/opt/v/bin/vllm serve m --x "oops')
    got = vllm.vllm_svcconfig_get()
    assert got["ok"] is False and "quote" in got["error"]


def test_unreadable_file_is_a_plain_error(ctx, host):
    host.info["unit_path"] = str(host.etc / "gone.service")
    got = vllm.vllm_svcconfig_get()
    assert got["ok"] is False and "gone.service" in got["error"] and "Errno" not in got["error"]
    assert vllm.vllm_svcconfig_post(dict(BODY)) == {"ok": False, "error": got["error"]}


def test_vendor_unit_uses_fragment_path(host):
    path = host.execstart("/opt/v/bin/vllm serve org/m", vendor=True)
    ex = vllm.read_exec("vllm.service")
    assert ex["path"] == str(path) and ex["editable"] and ex["tokens"][-1] == "org/m"
    host.dropin("[Service]\nExecStart=\nExecStart=/opt/v/bin/vllm serve org/new\n", "50-llm-systems-agent.conf")
    ex = vllm.read_exec("vllm.service")
    assert ex["path"] == str(path) and ex["editable"] and ex["tokens"][-1] == "org/new"


def test_vendor_unit_with_a_later_dropin_not_editable(host):
    host.execstart("/opt/v/bin/vllm serve org/m", vendor=True)
    host.dropin("[Service]\nExecStart=\nExecStart=/opt/v/bin/vllm serve org/new\n")
    _not_editable("override.conf")


@pytest.fixture
def helper(host, monkeypatch):
    """Records svcconfig_apply calls; set .version for the installed helper version."""
    h = SimpleNamespace(calls=[], version=3)
    monkeypatch.setattr(vllm._shared, "wrapper_version", lambda w: h.version)
    monkeypatch.setattr(vllm._shared, "svcconfig_apply", lambda *a, **k: h.calls.append((a, k)) or {"ok": True})
    return h


def test_post_refuses_and_does_not_call_helper(ctx, host, helper):
    host.execstart("-/opt/v/bin/vllm serve org/m")
    r = vllm.vllm_svcconfig_post(dict(BODY))
    assert r["ok"] is False and r["error"].endswith("Edit the service file by hand.") and helper.calls == []


@pytest.mark.parametrize("body", [
    {"binary": PY + " -m org/new serve org/m", "args": []},
    {"binary": PY, "args": []},
    {"binary": "/opt/v/bin/vllm serve m", "args": [{"flag": "--x", "value": "it's", "bool": False}]}])
def test_post_refuses_a_command_that_would_break_the_service(ctx, host, helper, body):
    host.execstart(PY + " -m vllm serve org/m")
    r = vllm.vllm_svcconfig_post(body)
    assert r["ok"] is False and r["error"] and helper.calls == []


def test_v3_helper_used_with_unit(ctx, host, helper):
    path = host.execstart("/opt/v/bin/vllm serve org/m", vendor=True)
    assert vllm.vllm_svcconfig_post({**BODY, "restart": True}) == {"ok": True}
    (wrapper, svc_path, tokens), kw = helper.calls[0]
    assert wrapper == vllm._SVCCONFIG_WRAPPER and svc_path == str(path)
    assert tokens == ["/opt/vllm/bin/vllm", "serve", "m1", "--port", "8000"]
    assert kw["unit"] == "vllm.service" and kw["restart_unit"] == "vllm.service"


def test_v2_helper_keeps_legacy_path(ctx, helper, tmp_path, monkeypatch):
    helper.version = 2
    monkeypatch.setattr(vllm, "_VLLM_SVCCONFIG_WRAPPER", str(_wrapper_file(tmp_path, "/etc/systemd/system/vllm.service")))
    assert vllm.vllm_svcconfig_post(dict(BODY)) == {"ok": True}
    (wrapper, svc_path, _tokens), kw = helper.calls[0]
    assert wrapper == vllm._VLLM_SVCCONFIG_WRAPPER and svc_path == "/etc/systemd/system/vllm.service"
    assert "unit" not in kw and kw["restart_unit"] is None


@pytest.fixture
def real_helper(host, monkeypatch, tmp_path):
    """The real helper template with a fake systemctl; .py is the program it accepts, .ops the restarts."""
    py, fake, script, ops = (tmp_path / n for n in ("python3", "systemctl", "helper.sh", "ops"))
    py.write_text("")
    ops.write_text("")
    fake.write_text(f"""#!/bin/bash
case "$3" in LoadState) echo loaded;; User) echo me;; FragmentPath) echo '{host.lib}/vllm.service';;
  ExecStart) echo '{{ path={py} ; argv[]={py} -m vllm serve ; }}';; esac
""")
    fake.chmod(0o755)
    script.write_text(HELPER_TMPL.read_text().replace("__UNIT_PATH__", "/none").replace("__SYSTEMCTL__", str(fake))
                      .replace("__ETC__", str(host.etc)))
    env = {k: v for k, v in os.environ.items() if k != "SUDO_USER"}

    def run(wrapper, payload, timeout, hint=""):
        with ops.open("a") as f:
            f.write(payload.decode().splitlines()[0].split()[0] + "\n")
        r = subprocess.run(["bash", wrapper], input=payload, capture_output=True, timeout=timeout, env=env)
        return {"ok": r.returncode == 0, "error": r.stderr.decode()}
    monkeypatch.setattr(vllm._shared, "_run_wrapper", run)
    monkeypatch.setattr(vllm, "_SVCCONFIG_WRAPPER", str(script))
    return SimpleNamespace(py=py, fake=fake, ops=ops)


@pytest.mark.parametrize("vendor", [False, True])
@pytest.mark.parametrize("rest", [
    '-m vllm serve org/m --port 1', '-m vllm serve --port 8000 org/m --lora-modules a=/x b=/y',
    "-m vllm serve ${MODEL} --speculative-config '{\"a\": 1}' --t %h/x 'a\\\\b' $EXTRA --q \"it's ok\""])
def test_real_helper_writes_the_same_command_back(ctx, host, real_helper, rest, vendor):
    path = host.execstart(f"{real_helper.py} {rest}", vendor, version=None)
    real_helper.fake.write_text(real_helper.fake.read_text().replace(f"{host.lib}/vllm.service", str(path)))
    before, got = vllm.read_exec("vllm.service"), vllm.vllm_svcconfig_get()
    assert before["editable"], before["reason"]
    assert vllm.vllm_svcconfig_post({"binary": got["binary"], "args": got["args"]}) == {"ok": True}
    assert host.agent_dropin.is_file() is vendor
    after = vllm.read_exec("vllm.service")
    assert after["tokens"] == before["tokens"] and after["editable"]


@pytest.mark.parametrize("applies", [0, 1, 2, 5])
def test_remove_agent_dropin_leaves_the_vendor_unit_as_it_was(ctx, host, real_helper, applies):
    path = host.execstart(f"{real_helper.py} -m vllm serve org/m", vendor=True, version=None)
    text = path.read_text()
    assert vllm.no_agent_dropin("vllm.service") is True
    head, args = vllm.split_exec(vllm.read_exec("vllm.service")["tokens"])
    for n in range(applies):
        assert vllm._svcconfig_write(head, args + [{"flag": "--n", "value": str(n), "bool": False}]) == {"ok": True}
        assert vllm.no_agent_dropin("vllm.service") is False
    assert vllm.remove_agent_dropin("vllm.service") is True
    assert real_helper.ops.read_text().split() == ["op=apply"] * applies + ["op=restore"] * min(applies, 2)
    assert not host.agent_dropin.parent.exists() and path.read_text() == text


def test_remove_agent_dropin_gives_up_after_three_tries(ctx, host, monkeypatch):
    host.execstart("/opt/v/bin/vllm serve m", vendor=True)
    host.dropin("x", "50-llm-systems-agent.conf")
    calls = []
    monkeypatch.setattr(vllm._shared, "svcconfig_op", lambda w, op, unit, **k: calls.append(op) or {"ok": True})
    assert vllm.remove_agent_dropin("vllm.service") is False and calls == ["restore"] * 3


def test_no_agent_dropin_is_false_for_an_etc_unit(ctx, host):
    assert vllm.no_agent_dropin("vllm.service") is False


# ── editable matches the root helper ──

def test_get_marks_bare_rows_positional(ctx, host, helper):
    host.execstart("/opt/v/bin/vllm serve --port 8000 org/m")
    got = vllm.vllm_svcconfig_get()
    assert got["args"] == [{"flag": "--port", "value": "8000", "bool": False},
                           {"flag": "org/m", "value": None, "bool": True, "positional": True}]
    vllm.vllm_svcconfig_post({"binary": got["binary"], "args": got["args"]})
    assert helper.calls[0][0][2] == ["/opt/v/bin/vllm", "serve", "--port", "8000", "org/m"]


LAUNCHES = [
    ("/v/bin/vllm serve m", True), ("/v/bin/python3.12 -m vllm serve m", True), ("/v/bin/python /v/bin/vllm serve m", True),
    ("/v/bin/python3 -m vllm.entrypoints.openai.api_server --model m", True),
    ("/v/bin/python -u -m vllm serve m", False), ("/usr/bin/env vllm serve m", False), ("/opt/run-vllm.sh serve m", False),
    ("/v/bin/python vllm serve m", False), ("/v/bin/python -m vllmx serve m", False), ("/v/bin/python", False),
    ("/v/bin/pythonw -m vllm serve m", False), ("/bin/bash -c vllm", False), ("/v/bin/python -m", False)]


@pytest.mark.parametrize("cmd,direct", LAUNCHES)
def test_launch_rule_matches_the_helper_and_the_detector(host, cmd, direct):
    import importlib.util
    spec = importlib.util.spec_from_file_location("detect_vllm_pin", HELPER_TMPL.parent / "detect_vllm.py")
    dv = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = dv
    spec.loader.exec_module(dv)
    argv = cmd.split()
    src = HELPER_TMPL.read_text()
    fn = src[src.index("_check_binary() {"):src.index("_validate_unit() {")]
    r = subprocess.run(["bash", "-c", f'_die() {{ exit 1; }}\n{fn}\n_check_binary "$1" "${{2:-}}" "${{3:-}}"', "x", *argv])
    assert vllm._direct_launch(argv) is direct
    assert (dv.is_direct_launch(argv) and r.returncode == 0) is direct
    host.execstart(cmd)
    if direct:
        assert vllm.read_exec("vllm.service")["editable"] is True
    else:
        _not_editable("vLLM directly")


@pytest.mark.parametrize("version", [0, 2])
def test_old_helper_with_a_vendor_unit_not_editable(ctx, host, monkeypatch, version):
    monkeypatch.setattr(vllm, "_root_update_cmd", lambda: "sudo do-the-update", raising=False)
    host.execstart("/opt/v/bin/vllm serve org/m", vendor=True, version=version)
    ex = vllm.read_exec("vllm.service")
    assert ex["ok"] and ex["editable"] is False and "root update" in ex["reason"] and "sudo do-the-update" in ex["reason"]
    assert vllm.vllm_svcconfig_post(dict(BODY)) == {"ok": False, "error": ex["reason"]}


def test_without_systemctl_the_file_is_shown_but_not_editable(ctx, host, monkeypatch):
    host.info.update(load_state="", unit_path="", systemctl_available=False)
    monkeypatch.setattr(vllm, "_vllm_svc_file_path", lambda: str(host.etc / "vllm.service"))
    got = vllm.vllm_svcconfig_get()
    assert got["ok"] and got["binary"].endswith("serve meta-llama/Llama-3-8B")
    assert got["editable"] is False and "systemd" in got["reason"] and got["reason"].endswith("Edit the service file by hand.")


@pytest.mark.parametrize("facts,words", [
    ({"load_state": "not-found"}, "not loaded"), ({"unit_user": ""}, "root"), ({"unit_user": "root"}, "root"),
    ({"unit_user": "someone-else"}, "someone-else")])
def test_v3_helper_unit_rules_not_editable(host, facts, words):
    host.helper(3)
    host.info.update(facts)
    _not_editable(words)
    host.helper(2)
    assert vllm.read_exec("vllm.service")["editable"] is True


@pytest.mark.parametrize("switch", ["--enable-lora", "--disable-log-requests", "--no-enable-x", "--trust-remote-code",
                                    "--trust_remote_code"])
def test_switches_never_take_the_model(switch):
    _head, args = vllm.split_exec(["vllm", "serve", switch, "org/m"])
    assert args == [{"flag": switch, "value": None, "bool": True}, {"flag": "org/m", "value": None, "bool": True}]


# ── attached flag values, and the agent's own drop-in ──

@pytest.mark.parametrize("flag", ["--max-num-seqs=4", "--max_num_seqs=4", "--lora-modules=a=/x", "-sc={}"])
def test_a_flag_with_its_value_attached_never_takes_the_model(flag):
    tokens = ["vllm", "serve", flag, "org/m", "--port", "1"]
    head, args = vllm.split_exec(tokens)
    assert args == [{"flag": flag, "value": None, "bool": True}, {"flag": "org/m", "value": None, "bool": True},
                    {"flag": "--port", "value": "1", "bool": False}]
    assert vllm._shared.build_svcconfig_tokens(head, args) == tokens


def test_agent_dropin_is_matches_what_the_real_helper_wrote(ctx, host, real_helper):
    host.execstart(f"{real_helper.py} -m vllm serve org/m", vendor=True, version=None)
    assert vllm.agent_dropin_is("vllm.service", [str(real_helper.py)]) is False
    head, args = [str(real_helper.py), "-m", "vllm", "serve", "org/m"], [{"flag": "--j", "value": '{"a": 1}', "bool": False}]
    assert vllm._svcconfig_write(head, args) == {"ok": True}
    tokens = head + ["--j", '{"a": 1}']
    assert vllm.agent_dropin_is("vllm.service", tokens) is True
    assert vllm.agent_dropin_is("vllm.service", tokens + ["--x"]) is False
    host.agent_dropin.write_text(host.agent_dropin.read_text() + "Environment=A=1\n")
    assert vllm.agent_dropin_is("vllm.service", tokens) is False


# ── removing the agent's drop-in ──

@pytest.mark.parametrize("applies", [1, 2])
def test_remove_agent_dropin_reports_a_failed_daemon_reload(ctx, host, real_helper, applies):
    host.execstart(f"{real_helper.py} -m vllm serve org/m", vendor=True, version=None)
    for n in range(applies):
        assert vllm._svcconfig_write([str(real_helper.py), "-m", "vllm", "serve", "org/m"],
                                     [{"flag": "--n", "value": str(n), "bool": False}]) == {"ok": True}
    real_helper.fake.write_text(real_helper.fake.read_text() + '[[ "$1" != daemon-reload ]]\n')
    assert vllm.remove_agent_dropin("vllm.service") is False
    assert host.agent_dropin.exists() is (applies == 2)
    assert real_helper.ops.read_text().split().count("op=restore") == 1
