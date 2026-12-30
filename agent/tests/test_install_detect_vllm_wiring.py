# agent/tests/test_install_detect_vllm_wiring.py
"""install.sh wiring of detect_vllm.py: overrides, port skip, config keys, journal group, agent-user proposal."""
from __future__ import annotations

import http.server
import os
import pty
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parents[1]
INSTALL_SH = AGENT_DIR / "install" / "install.sh"
EXAMPLE = AGENT_DIR / "agent_config.yaml.example"
sys.path.insert(0, str(AGENT_DIR / "install"))
import detect_vllm as dv  # noqa: E402

FUNCS = ("_yaml_scalar", "_saved_vllm", "_vllm_saved_off", "_resolved_vllm_unit", "_vllm_unit_exists",
         "_vllm_detected", "_vllm_has_service", "_vllm_grant_wanted", "_run_detect_vllm_py", "_printable",
         "_vllm_owns_port", "_find_vllm_for_update", "_vllm_summary_line", "_vllm_set_overrides", "_grant_vllm_journal_access",
         "_propose_agent_user", "_detect_vllm", "_write_vllm_off", "_runs_vllm", "_choose_vllm_rights")
KEY_LINE = "This server needs an API key."


def _func(name: str) -> str:
    m = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", INSTALL_SH.read_text(), re.S | re.M)
    assert m, f"{name} not found in install.sh"
    return m.group(0)


def _lines(**over) -> str:
    """The detector's --sh output for a Detection with these fields."""
    said = over.pop("identified", None)
    tail = [] if said is None else [f"VLLM_DETECTED_IDENTIFIED={str(said).lower()}"]
    return "\n".join(dv._sh_lines(dv.Detection(**over)) + tail)


RUNNING = dict(found=True, running=True, pid=42, process_user="vllm", unit="my-vllm.service", unit_user="vllm",
               unit_state="active", host="0.0.0.0", port=8001, api_url="http://127.0.0.1:8001", stable_url=True,
               model="org/m", launch="direct")
STOPPED = dict(RUNNING, running=False, pid=None, unit_state="inactive")
CONTAINER = dict(found=True, running=True, pid=42, process_user="root", container=True, port=8005,
                 api_url="http://127.0.0.1:8005", stable_url=True, model="org/m", launch="direct")


def _script(tmp_path: Path, fake: str, body: str, pre: str) -> list:
    (tmp_path / "detect_vllm.py").write_text(fake)
    (tmp_path / "inst").mkdir(exist_ok=True)
    return ["bash", "-c", "\n".join([
        "set -euo pipefail",
        f"TMPL_DIR={tmp_path} INSTALLER_DIR={tmp_path} INSTALL_DIR={tmp_path}/inst CALLS={tmp_path}/calls SUDO=''",
        "AGENT_OS=linux ENABLE_VLLM=false INSTALL_VLLM=false VLLM_FLAG_EXPLICIT=false USER_ARG=llmsys",
        "VLLM_SYSTEMD_UNIT_OVERRIDE='' VLLM_API_URL_OVERRIDE='' VLLM_VENV_DIR=/opt/vllm",
        "_user_exists() { case \"$1\" in vllm|ana|llama|llmsys|root|0|1000) ;; *) return 1 ;; esac; }",
        "systemctl() { return 1; }", "_vllm_rule_installed() { return 1; }",
        "_granted_vllm_unit() { :; }", "_root_helper_ours() { return 1; }",
        "BUILD_SCRIPT=/none/build.sh; _only_root_can_change() { return 1; }; _build_script_notice() { :; }",
        "usermod() { echo \"usermod $*\" >> \"$CALLS\"; }",
        "_ok() { echo \"ok: $*\"; }", "_warn() { echo \"warn: $*\"; }",
        *(_func(f) for f in FUNCS), pre, body,
        'echo "ENABLE=$ENABLE_VLLM URL=$VLLM_API_URL_OVERRIDE UNIT=$VLLM_SYSTEMD_UNIT_OVERRIDE USER=$USER_ARG"',
    ])]


def _run(tmp_path: Path, out: str, pre: str = "", body: str = "_detect_vllm") -> subprocess.CompletedProcess:
    r = subprocess.run(_script(tmp_path, f"print({out!r})\n", body, pre), capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, timeout=30)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stderr == ""
    return r


# ---- detection to overrides ----

def test_running_sets_url_unit_enable(tmp_path):
    r = _run(tmp_path, _lines(**RUNNING))
    assert "Found vLLM: port 8001, model org/m, service my-vllm.service, running\n" in r.stdout
    assert "ENABLE=true URL=http://127.0.0.1:8001 UNIT=my-vllm.service USER=vllm" in r.stdout
    assert "vLLM runs as vllm; running the agent as the same user" in r.stdout
    assert KEY_LINE not in r.stdout


def test_stopped_still_enables(tmp_path):
    r = _run(tmp_path, _lines(**STOPPED))
    assert "Found vLLM: port 8001, model org/m, service my-vllm.service, stopped\n" in r.stdout
    assert "ENABLE=true URL=http://127.0.0.1:8001 UNIT=my-vllm.service" in r.stdout


def test_stopped_without_a_port_leaves_the_address_unset(tmp_path):
    r = _run(tmp_path, _lines(**dict(STOPPED, port=None, api_url="", stable_url=False, model="")))
    assert "Found vLLM: port unknown, model unknown, service my-vllm.service, stopped\n" in r.stdout
    assert "ENABLE=true URL= UNIT=my-vllm.service" in r.stdout


def test_container_sets_url_no_unit(tmp_path):
    r = _run(tmp_path, _lines(**CONTAINER))
    assert "Found vLLM: port 8005, model org/m, service none, in a container\n" in r.stdout
    assert "ENABLE=true URL=http://127.0.0.1:8005 UNIT= USER=llmsys" in r.stdout


def test_container_started_by_a_service_sets_no_unit_or_user(tmp_path):
    r = _run(tmp_path, _lines(**dict(CONTAINER, running=False, unit="vllm-docker.service", unit_user="ana")))
    assert "service vllm-docker.service, stopped\n" in r.stdout
    assert "ENABLE=true URL=http://127.0.0.1:8005 UNIT= USER=llmsys" in r.stdout


def test_unstable_address_is_named_and_not_saved(tmp_path):
    r = _run(tmp_path, _lines(**dict(CONTAINER, api_url="http://172.17.0.2:8000", port=8000, stable_url=False)))
    assert "port 8000, model org/m, service none, in a container (address not saved" in r.stdout
    assert "ENABLE=true URL= UNIT=" in r.stdout


def test_containers_that_cannot_be_told_apart(tmp_path):
    r = _run(tmp_path, _lines(found=True, running=True, container=True))
    assert "Found vLLM: port unknown, model unknown, service none, in a container\n" in r.stdout
    assert "ENABLE=true URL= UNIT= USER=llmsys" in r.stdout


def test_wrapped_service_name_reaches_sudo_rule_and_helper(tmp_path):
    r = _run(tmp_path, _lines(**dict(RUNNING, launch="wrapped", unit="inference.service")),
             body='_detect_vllm\necho "GRANT=$(_resolved_vllm_unit)"')
    assert "GRANT=inference.service" in r.stdout


def _privileges(tmp_path: Path, out: str, look: str = "_detect_vllm") -> dict:
    """The sudoers file and helpers that _apply_sudoers_and_wrapper installs after a look for vLLM."""
    placed = tmp_path / "placed"
    placed.mkdir()
    for f in ("llm-systems-agent.sudoers.tmpl", "llm-svcconfig-apply.sh.tmpl"):
        shutil.copy(AGENT_DIR / "install" / f, tmp_path / f)
    _run(tmp_path, out, "\n".join([
        "visudo() { return 0; }",
        f'install() {{ [[ "$*" == *" -d "* || "$1" == -d ]] || cp "${{@: -2:1}}" "{placed}/$(basename "${{@: -1}}")"; }}',
        f'mv() {{ command mv -f "{placed}/$(basename "$2")" "{placed}/$(basename "$3")"; }}',
        "_root_helpers_copy() { :; }",
        *(_func(f) for f in ("_resolved_llama_unit", "_choose_llama_rights", "_subst_tokens", "_install_root_file",
                             "_install_svcconfig_helper", "_render_sudoers", "_apply_sudoers_and_wrapper"))]),
        f"{look}\n_apply_sudoers_and_wrapper\n_grant_vllm_journal_access")
    return {f.name: f.read_text() for f in placed.iterdir()}


def test_sudo_rule_and_helper_name_the_wrapped_service(tmp_path):
    got = _privileges(tmp_path, _lines(**dict(RUNNING, launch="wrapped", unit="inference.service")))
    rules = got["llm-systems-agent"]
    alias = rules[rules.index("Cmnd_Alias LSA_VLLM"):]
    for op in ("start", "stop", "restart"):
        assert f"/usr/bin/systemctl {op} inference.service" in alias
    assert "LSA_LLAMA, LSA_PERF, LSA_VLLM\n" in rules and "vllm.service" not in rules
    assert "UNIT_PATH='/etc/systemd/system/inference.service'" in got["llm-vllm-svcconfig-apply"]


def test_no_sudo_rule_or_helper_without_vllm(tmp_path):
    got = _privileges(tmp_path, _lines())
    assert "LSA_VLLM" not in got["llm-systems-agent"] and "LSA_LLAMA" in got["llm-systems-agent"]
    assert "llm-vllm-svcconfig-apply" not in got and "llm-svcconfig-apply" in got


def test_detection_runs_before_the_sudoers_step():
    text = INSTALL_SH.read_text()
    assert text.index("\n    _detect_vllm\n") < text.rindex("\n  _apply_sudoers_and_wrapper || exit 1\n")


def test_nothing_found_unchanged(tmp_path):
    r = _run(tmp_path, _lines())
    assert "  ✗ vLLM not detected (no vllm.service unit)\n" in r.stdout
    assert "Found vLLM" not in r.stdout
    assert "ENABLE=false URL= UNIT= USER=llmsys" in r.stdout


def test_service_the_detector_does_not_recognise_still_enables(tmp_path):
    r = _run(tmp_path, _lines(), "systemctl() { [[ \"$1 $2\" == 'cat vllm.service' ]]; }")
    assert "✓ vLLM detected (unit vllm.service present)" in r.stdout
    assert "ENABLE=true URL= UNIT=" in r.stdout


def test_detector_gets_the_agents_defaults_or_the_saved_values(tmp_path):
    fake = "import sys\nprint('ARGS=' + repr(' '.join(sys.argv[1:])))\nprint('VLLM_DETECTED_FOUND=false')\n"
    cmd = _script(tmp_path, fake, 'eval "ARGS="; _detect_vllm; echo "ARGS=$ARGS"', "")
    r = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
    assert "ARGS=--port 8000 --unit vllm.service --sh" in r.stdout, r.stdout + r.stderr
    for url, port in (("http://localhost:8123/", 8123), ("http://localhost:8123/v1", 8123), ("host:8123", 8123),
                      ("http://[::1]:8123/v1/", 8123), ("http://localhost/v1:99", 8000)):
        (tmp_path / "inst" / "agent_config.yaml").write_text(f'VLLM_API_URL: "{url}"\nVLLM_SYSTEMD_UNIT: "saved"\n')
        r = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
        assert f"ARGS=--port {port} --unit saved.service --sh" in r.stdout, r.stdout + r.stderr


def test_saved_service_is_not_replaced(tmp_path):
    (tmp_path / "inst").mkdir()
    (tmp_path / "inst" / "agent_config.yaml").write_text('VLLM_SYSTEMD_UNIT: "saved.service"\n')
    r = _run(tmp_path, _lines(**RUNNING), body='_detect_vllm\necho "GRANT=$(_resolved_vllm_unit)"')
    assert "GRANT=saved.service" in r.stdout


def test_needs_key_prints_one_line(tmp_path):
    r = _run(tmp_path, _lines(**dict(RUNNING, needs_key=True)))
    assert r.stdout.count(KEY_LINE) == 1
    assert "VLLM_API_KEY in agent_config.yaml" in r.stdout


# ---- hostile values ----

HOSTILE = "a'\"b$(touch {0}/pwned)`touch {0}/pwned`\n-x\x1b]0;t\x07\u202e"


def test_hostile_model_and_unit_run_nothing(tmp_path):
    bad = HOSTILE.format(tmp_path)
    for unit in (bad, "-rf.service", "a b.service", "x\n.service", "a$(id).service", "a%n.service"):
        r = _run(tmp_path, _lines(**dict(RUNNING, model=bad, unit=unit)),
                 body='_detect_vllm\necho "GRANT=$(_resolved_vllm_unit)"')
        assert not (tmp_path / "pwned").exists()
        line = next(ln for ln in r.stdout.splitlines() if "Found vLLM" in ln)
        assert line.endswith(", running") and line.isascii() and line.isprintable()
        assert "UNIT= USER=" in r.stdout, unit
        assert "GRANT=vllm.service" in r.stdout


def test_resolved_unit_rejects_a_leading_dash_and_adds_the_suffix(tmp_path):
    for name, want in (("-x.service", "vllm.service"), ("mine", "mine.service"), ("a/b.service", "vllm.service")):
        r = _run(tmp_path, _lines(), f"VLLM_SYSTEMD_UNIT_OVERRIDE={name}", 'echo "GRANT=$(_resolved_vllm_unit)"')
        assert f"GRANT={want}\n" in r.stdout


# ---- a detection that fails ----

@pytest.mark.parametrize("fake", ["import nope\n", "def f(:\n", "", "import time\ntime.sleep(60)\n",
                                  "print('VLLM_DETECTED_FOUND=true')\nraise SystemExit(3)\n"])
def test_failed_detection_prints_one_line_and_goes_on(tmp_path, fake):
    pre = 'timeout() { command timeout -k 1 2 "${@:4}"; }'
    r = subprocess.run(_script(tmp_path, fake, "_detect_vllm", pre), capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, timeout=30)
    assert r.returncode == 0 and r.stderr == "", r.stdout + r.stderr
    assert r.stdout.count("vLLM could not be checked") == 1
    assert "ENABLE=false URL= UNIT= USER=llmsys" in r.stdout


def test_missing_python_or_detector_never_fails(tmp_path):
    r = _run(tmp_path, "", 'command() { [[ "$*" != "-v python3" ]] || return 1; builtin command "$@"; }')
    assert r.stdout.count("vLLM could not be checked") == 1
    r = _run(tmp_path, "", 'rm "$TMPL_DIR/detect_vllm.py"')
    assert r.stdout.count("vLLM could not be checked") == 1


def test_detector_is_time_limited_and_leaves_no_bytecode():
    assert 'timeout -k 5 30 python3 -I -B "$TMPL_DIR/detect_vllm.py"' in _func("_run_detect_vllm_py")


# ---- explicit flags ----

def _writer(tmp_path: Path, **env) -> str:
    blocks = re.findall(r"<<'PYEOF'\n(.*?)\nPYEOF", INSTALL_SH.read_text(), re.S)
    code = next(b for b in blocks if "vllm_unit) = sys.argv" in b)
    cfg = tmp_path / "agent_config.yaml"
    shutil.copy(EXAMPLE, cfg)
    unit, on = env.pop("unit", ""), env.pop("on", "true")
    argv = [str(cfg), "linux", "auto", "http://m", "http://ae", "u", "/opt/agent", "", "",
            "false", "false", "false", "false", "false", *[""] * 12, "false", "false", "false", on, unit]
    subprocess.run([sys.executable, "-c", code, *argv], check=True, capture_output=True, text=True,
                   env={**os.environ, **env})
    return cfg.read_text()


def test_writer_sets_url_unit_enable(tmp_path):
    out = _writer(tmp_path, unit="my-vllm.service", VLLM_API_URL_DET="http://127.0.0.1:8001")
    assert re.search(r"^VLLM_ENABLED: true$", out, re.M)
    assert re.search(r'^VLLM_API_URL: "http://127\.0\.0\.1:8001"$', out, re.M)
    assert re.search(r'^VLLM_SYSTEMD_UNIT: "my-vllm\.service"$', out, re.M)
    assert not re.search(r"^VLLM_AUTODETECT:", out, re.M)


def test_writer_without_vllm_is_unchanged(tmp_path):
    out = _writer(tmp_path, on="false", VLLM_API_URL_DET="", VLLM_AUTODETECT_DET="")
    assert out == _writer(tmp_path, on="false")
    assert re.search(r"^VLLM_ENABLED: false$", out, re.M)
    assert not re.search(r"^VLLM_(API_URL|SYSTEMD_UNIT|AUTODETECT):", out, re.M)


def test_no_vllm_writes_autodetect_false(tmp_path):
    out = _writer(tmp_path, on="false", VLLM_AUTODETECT_DET="false")
    assert re.search(r"^VLLM_AUTODETECT: false$", out, re.M)
    assert re.search(r"^VLLM_ENABLED: false$", out, re.M)
    text = INSTALL_SH.read_text()
    assert 'VLLM_API_URL_DET="$VLLM_API_URL_OVERRIDE"' in text
    m = re.search(r"^  _vllm_autodetect=\"\"\n.*?\n(?=  # The hardware)", text, re.S | re.M)
    assert m and 'VLLM_AUTODETECT_DET="$_vllm_autodetect"' in text
    for flags, want in (("VLLM_FLAG_EXPLICIT=true ENABLE_VLLM=false", "false"),
                        ("VLLM_FLAG_EXPLICIT=true ENABLE_VLLM=true", ""),
                        ("VLLM_FLAG_EXPLICIT=false ENABLE_VLLM=false", "")):
        r = subprocess.run(["bash", "-c", f"set -euo pipefail\n{flags}\n{m.group(0)}echo \"=$_vllm_autodetect\""],
                           capture_output=True, text=True, timeout=30)
        assert r.stdout == f"={want}\n", flags + r.stderr


def test_unit_suffix_added():
    text = INSTALL_SH.read_text()
    m = re.search(r"^# Adds \.service to a --vllm-unit.*?^fi\n", text, re.S | re.M)
    assert m
    for given, want in (("mine", "mine.service"), ("mine.service", "mine.service"), ("''", "")):
        r = subprocess.run(["bash", "-c", f"set -euo pipefail\nVLLM_SYSTEMD_UNIT_OVERRIDE={given}\n{m.group(0)}"
                            'echo "$VLLM_SYSTEMD_UNIT_OVERRIDE"'], capture_output=True, text=True, timeout=30)
        assert r.stdout == want + "\n"


def test_unit_flag_wins_over_the_detected_service(tmp_path):
    flag = "VLLM_SYSTEMD_UNIT_OVERRIDE=other.service"
    r = _run(tmp_path, _lines(**RUNNING), flag)
    assert "ENABLE=true URL= UNIT=other.service" in r.stdout
    assert "Using other.service" in r.stdout
    r = _run(tmp_path, _lines(**dict(RUNNING, unit="other.service")), flag)
    assert "ENABLE=true URL=http://127.0.0.1:8001 UNIT=other.service" in r.stdout
    assert "Using other.service" not in r.stdout


def test_unit_flag_naming_the_containers_service_keeps_the_address(tmp_path):
    docker = _lines(**dict(CONTAINER, unit="vllm-docker.service"))
    r = _run(tmp_path, docker, "VLLM_SYSTEMD_UNIT_OVERRIDE=vllm-docker.service")
    assert "ENABLE=true URL=http://127.0.0.1:8005 UNIT=vllm-docker.service" in r.stdout
    assert "Using" not in r.stdout


@pytest.mark.parametrize("over", [
    {}, dict(api_url="http://172.17.0.2:8000", port=8000, stable_url=False), dict(port=None, api_url="", stable_url=False),
    dict(unit="other.service"), dict(running=False), dict(container=False, identified=True)])
def test_unit_flag_still_leaves_out_other_addresses(tmp_path, over):
    r = _run(tmp_path, _lines(**dict(CONTAINER, **over)), "VLLM_SYSTEMD_UNIT_OVERRIDE=vllm-docker.service")
    assert "ENABLE=true URL= UNIT=vllm-docker.service" in r.stdout


# ---- saved settings on a later run ----

CONFIG = ("# top\nAGENT_OS: linux\n\nVLLM_ENABLED: true  # on\n# VLLM_AUTODETECT: true   # detection\n"
          'VLLM_API_URL: "http://localhost:8000"\nLMS_ENABLED: false\n\n')


def _off(tmp_path: Path, text: str) -> tuple:
    cfg = tmp_path / "inst" / "agent_config.yaml"
    cfg.parent.mkdir(exist_ok=True)
    cfg.write_text(text)
    r = _run(tmp_path, "", '_run_as() { shift; "$@"; }', "_write_vllm_off")
    return cfg, r.stdout


def test_no_vllm_on_a_rerun_turns_the_saved_settings_off(tmp_path):
    cfg, out = _off(tmp_path, CONFIG)
    assert cfg.read_text() == CONFIG.replace("VLLM_ENABLED: true", "VLLM_ENABLED: false").replace(
        "# VLLM_AUTODETECT: true", "VLLM_AUTODETECT: false")
    backups = list(cfg.parent.glob("agent_config.yaml.bak-*"))
    assert [b.read_text() for b in backups] == [CONFIG] and backups[0].name in out
    assert not list(cfg.parent.glob("*.tmp"))


def test_no_vllm_on_a_rerun_adds_missing_keys_and_skips_a_config_already_off(tmp_path):
    cfg, _ = _off(tmp_path, "AGENT_OS: linux")
    assert cfg.read_text() == "AGENT_OS: linux\nVLLM_AUTODETECT: false\nVLLM_ENABLED: false\n"
    for b in cfg.parent.glob("*.bak-*"):
        b.unlink()
    already = "VLLM_ENABLED: false\nVLLM_AUTODETECT: false\n"
    cfg, _ = _off(tmp_path, already)
    assert cfg.read_text() == already and not list(cfg.parent.glob("*.bak-*"))


def test_no_vllm_is_written_before_the_sudoers_step_on_rerun_and_update():
    text = INSTALL_SH.read_text()
    update, fresh = text[text.index("\nif $DO_UPDATE; then"):].split("\n_run_detect_llama_py() {", 1)
    for part in (update, fresh):
        assert part.index(" _write_vllm_off") < part.index("\n    _apply_sudoers_and_wrapper || exit 1\n"
                                                          if part is update else
                                                          "\n  _apply_sudoers_and_wrapper || exit 1\n")


OFF = ["VLLM_AUTODETECT: false\n", "VLLM_ENABLED: false\nVLLM_AUTODETECT: false\n",
       'VLLM_AUTODETECT: "False"\n', "VLLM_AUTODETECT: 'no'  # x\n", "VLLM_AUTODETECT: off\n"]
LOOKS = ["_detect_vllm", "_find_vllm_for_update"]
HAS_UNIT = "systemctl() { [[ \"$1 $2\" == 'cat vllm.service' ]]; }"


def _saved(tmp_path: Path, text: str) -> Path:
    cfg = tmp_path / "inst" / "agent_config.yaml"
    cfg.parent.mkdir()
    cfg.write_text(text)
    return cfg


@pytest.mark.parametrize("look", LOOKS)
def test_shipped_enabled_false_does_not_hide_a_running_vllm(tmp_path, look):
    text = EXAMPLE.read_text()
    assert re.search(r"^VLLM_ENABLED: false$", text, re.M)
    cfg = _saved(tmp_path, text)
    got = _privileges(tmp_path, _lines(**dict(RUNNING, unit_user="")), look)
    assert "/usr/bin/systemctl restart my-vllm.service" in got["llm-systems-agent"]
    assert "UNIT_PATH='/etc/systemd/system/my-vllm.service'" in got["llm-vllm-svcconfig-apply"]
    assert _calls(tmp_path) == GROUP and cfg.read_text() == text


@pytest.mark.parametrize("look", LOOKS)
@pytest.mark.parametrize("saved", OFF)
def test_autodetect_false_looks_for_nothing(tmp_path, saved, look):
    cfg = _saved(tmp_path, saved)
    got = _privileges(tmp_path, _lines(**RUNNING), "systemctl() { return 0; }\n" + look)
    assert "LSA_VLLM" not in got["llm-systems-agent"] and "llm-vllm-svcconfig-apply" not in got
    assert _calls(tmp_path) == "" and cfg.read_text() == saved


@pytest.mark.parametrize("look", LOOKS)
def test_enabled_true_with_autodetect_false_is_on(tmp_path, look):
    _saved(tmp_path, "VLLM_ENABLED: true\nVLLM_AUTODETECT: false\n")
    got = _privileges(tmp_path, _lines(**RUNNING), f"{HAS_UNIT}\n{look}")
    assert "/usr/bin/systemctl restart vllm.service" in got["llm-systems-agent"] and _calls(tmp_path) == GROUP


def test_skipped_probe_says_why(tmp_path):
    _saved(tmp_path, OFF[0])
    r = _run(tmp_path, _lines(**RUNNING))
    assert "skipping probe (turned off in agent_config.yaml)" in r.stdout and "ENABLE=false URL= UNIT=" in r.stdout


def test_update_keeps_a_saved_service_and_leaves_out_a_containers(tmp_path):
    cfg = _saved(tmp_path, 'VLLM_SYSTEMD_UNIT: "saved.service"\n')
    body = '_find_vllm_for_update\necho "GRANT=$(_resolved_vllm_unit)"'
    assert "GRANT=saved.service" in _run(tmp_path, _lines(**RUNNING), body=body).stdout
    cfg.write_text("")
    docker = _lines(**dict(CONTAINER, unit="vllm-docker.service"))
    assert "GRANT=vllm.service" in _run(tmp_path, docker, body=body).stdout


def test_unit_flag_wins_over_saved_off(tmp_path):
    (tmp_path / "inst").mkdir()
    (tmp_path / "inst" / "agent_config.yaml").write_text("VLLM_AUTODETECT: false\n")
    r = _run(tmp_path, _lines(**RUNNING), "VLLM_SYSTEMD_UNIT_OVERRIDE=my-vllm.service")
    assert "ENABLE=true URL=http://127.0.0.1:8001 UNIT=my-vllm.service" in r.stdout


def test_unreadable_config_is_read_through_sudo(tmp_path):
    cfg = tmp_path / "inst" / "agent_config.yaml"
    cfg.parent.mkdir()
    cfg.write_text("VLLM_AUTODETECT: false\n")
    cfg.chmod(0)
    r = _run(tmp_path, _lines(**RUNNING), "SUDO=asroot\nasroot() { [[ \"$1\" == cat ]] && echo 'VLLM_AUTODETECT: false'; }")
    assert "turned off in agent_config.yaml" in r.stdout


def test_vllm_flags_still_skip_the_probe():
    assert ("  if $VLLM_FLAG_EXPLICIT || $INSTALL_VLLM; then\n    echo\n"
            '    echo "  • vLLM — skipping probe (vllm flag set on CLI)"\n') in INSTALL_SH.read_text()


# ---- llama.cpp probe ----

LLAMA_FUNCS = ("_detect_llama", "_run_detect_llama_py", "_llama_summary_line", "_llama_notty_overrides",
               "_propose_agent_user", "_vllm_detected", "_vllm_owns_port", "_llama_port_answers")


def _llama_probe(tmp_path: Path, vllm: str, answering: str, only_vllm: str = "none") -> str:
    (tmp_path / "detect_llama.py").write_text("print('LLAMA_DETECTED_FOUND=false')\n")
    script = "\n".join([
        "set -euo pipefail", f"TMPL_DIR={tmp_path} USER_ARG=llmsys INSTALL_LLAMA=false ENABLE_LLAMA=false",
        "pgrep() { return 1; }", "brew() { return 1; }", "_first_existing() { return 1; }",
        "_user_exists() { return 0; }", "LLAMA_API_URL_OVERRIDE=''",
        f"_probe_http_code() {{ case \"$1\" in *:{answering}/*) echo 200 ;; *) echo 000 ;; esac; }}",
        f'_port_lists_only_vllm() {{ [[ "$1" == {only_vllm} ]]; }}',
        *(_func(f) for f in LLAMA_FUNCS), vllm, "_detect_llama",
        'echo "LLAMA=$ENABLE_LLAMA URL=$LLAMA_API_URL_OVERRIDE"'])
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def test_vllm_port_8080_not_llama(tmp_path):
    owns = _lines(**dict(RUNNING, port=8080, api_url="http://127.0.0.1:8080"))
    assert "LLAMA=false URL=" in _llama_probe(tmp_path, owns, "8080")
    assert "LLAMA=true URL=http://127.0.0.1:9931" in _llama_probe(tmp_path, owns, "9931")


def test_port_8080_is_still_llama_when_vllm_does_not_hold_it(tmp_path):
    for other in ("", _lines(), _lines(**dict(STOPPED, port=8080, api_url="http://127.0.0.1:8080")),
                  _lines(**dict(CONTAINER, port=8080, api_url="http://172.17.0.2:8080", stable_url=False))):
        assert "LLAMA=true URL=http://127.0.0.1:8080" in _llama_probe(tmp_path, other, "8080")


def test_second_vllm_is_not_llama(tmp_path):
    for port in ("8080", "9931", "8081"):
        assert "LLAMA=false URL=" in _llama_probe(tmp_path, _lines(**RUNNING), port, port)
    out = _llama_probe(tmp_path, "", "*", "8080")
    assert "LLAMA=true URL=http://127.0.0.1:9931" in out


@pytest.mark.parametrize("body,only", [
    ('{"data": [{"id": "a", "owned_by": "vllm"}, {"id": "b", "owned_by": "vllm"}]}', True),
    ('{"data": [{"id": "a", "owned_by": "llamacpp"}]}', False),
    ('{"data": [{"id": "a", "owned_by": "vllm"}, {"id": "b", "owned_by": "llamacpp"}]}', False),
    ('{"data": []}', False), ('{"data": [{"id": "a"}]}', False), ("nope", False), ("[" * 100000, False)])
def test_port_lists_only_vllm(body, only):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/v1/models" else 404)
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        script = "\n".join(["set -euo pipefail", "AGENT_OS=linux", _func("_port_lists_only_vllm"),
                            f"if _port_lists_only_vllm {srv.server_port}; then echo yes; else echo no; fi"])
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30,
                           env={**os.environ, "http_proxy": "http://127.0.0.1:1"})
    finally:
        srv.shutdown()
        srv.server_close()
    assert (r.stdout, r.stderr) == ("yes\n" if only else "no\n", "")


def test_vllm_is_looked_for_before_llama():
    text = INSTALL_SH.read_text()
    block = text[text.index("── Auto-detecting providers (role=auto)"):]
    assert block.index("\n  _run_detect_vllm_py\n") < block.index("\n    _detect_llama\n") \
        < block.index("\n    _detect_lms\n") < block.index("\n    _detect_vllm\n")


def test_vllm_on_1234_is_not_image_generation(tmp_path):
    for vllm, only, want in ((_lines(**dict(RUNNING, port=1234, api_url="http://127.0.0.1:1234")), 1, "false"),
                             (_lines(), 0, "false"), (_lines(), 1, "true")):
        script = "\n".join(["set -euo pipefail", "ENABLE_LMS=false ENABLE_IMGGEN=false",
                            "_proc_running() { return 1; }", "_probe_http_code() { echo 404; }",
                            f"_port_lists_only_vllm() {{ return {only}; }}",
                            _func("_vllm_detected"), _func("_vllm_owns_port"), _func("_detect_imggen"), vllm, "_detect_imggen",
                            'echo "IMG=$ENABLE_IMGGEN"'])
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                           timeout=30)
        assert f"IMG={want}" in r.stdout, r.stdout + r.stderr


# ---- pip-install offer ----

def _run_tty(tmp_path: Path, out: str) -> str:
    """Runs _detect_vllm with a terminal on stdin that answers n once."""
    leader, follower = pty.openpty()
    try:
        os.write(leader, b"n\n")
        r = subprocess.run(_script(tmp_path, f"print({out!r})\n", "_detect_vllm", ""), stdin=follower,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30)
    finally:
        os.close(leader)
        os.close(follower)
    assert r.returncode == 0, r.stdout
    return r.stdout


def test_offer_skipped_when_found(tmp_path):
    assert "Install vLLM now" not in _run_tty(tmp_path, _lines(**dict(RUNNING, unit_user="")))
    assert "Install vLLM now" in _run_tty(tmp_path, _lines())


# ---- journal group ----

def _calls(tmp_path: Path) -> str:
    f = tmp_path / "calls"
    return f.read_text() if f.exists() else ""


GROUP = "usermod -aG systemd-journal llmsys\n"


def _update_block() -> str:
    """The --update lines between the --no-vllm write and the code refresh, without the sudoers step."""
    text = INSTALL_SH.read_text()
    look = re.search(r"^  # Root --update: a vLLM.*?^  fi\n", text, re.S | re.M)
    group = re.search(r"^  # Root --update: log access.*?^  fi\n", text, re.S | re.M)
    assert look and group
    assert (text.index("\nif $DO_UPDATE; then") < text.index("\n    _write_vllm_off") < text.index(look.group(0))
            < text.index("\n    _apply_sudoers_and_wrapper || exit 1\n") < text.index(group.group(0))
            < text.index('_section "Updating agent code"'))
    return look.group(0) + group.group(0)


@pytest.mark.parametrize("saved,found,self_update,want", [
    ("VLLM_ENABLED: true\n", False, "false", GROUP), ("VLLM_ENABLED: true\n", True, "true", ""),
    ("VLLM_ENABLED: false\n", True, "false", GROUP), ("VLLM_ENABLED: false\n", False, "false", ""),
    ("VLLM_ENABLED: false\n", True, "true", ""), ("VLLM_AUTODETECT: false\n", True, "false", "")])
def test_update_adds_journal_group(tmp_path, saved, found, self_update, want):
    cfg = _saved(tmp_path, saved)
    _run(tmp_path, _lines(**RUNNING) if found else _lines(), f"FROM_SELF_UPDATE={self_update}\n{'' if found else HAS_UNIT}",
         _update_block())
    assert _calls(tmp_path) == want and cfg.read_text() == saved


def test_update_survives_a_failed_detection_silently(tmp_path):
    r = _run(tmp_path, "nothing", "FROM_SELF_UPDATE=false", _update_block())
    assert r.stdout.startswith("ENABLE=false") and _calls(tmp_path) == ""


# ---- what counts as found, and what is granted ----

FAKE = dict(found=True, running=True, pid=42, process_user="ana", port=8000, api_url="http://127.0.0.1:8000",
            stable_url=True, model="org/m", launch="direct")
GRANT_STEPS = "_apply_sudoers_and_wrapper\n_grant_vllm_journal_access"


@pytest.mark.parametrize("said", [{}, {"identified": False}])
def test_process_that_never_answers_does_not_count(tmp_path, said):
    out = _lines(**FAKE, **said)
    r = _run(tmp_path, out)
    assert "ENABLE=false URL= UNIT= USER=llmsys" in r.stdout and "Found vLLM" not in r.stdout
    assert "a vLLM process runs here but doesn't answer yet" in r.stdout
    r = _run(tmp_path, out, "FROM_SELF_UPDATE=false", _update_block())
    assert "ENABLE=false" in r.stdout and _calls(tmp_path) == ""
    owns = '_vllm_owns_port 8000 && echo OWNS || echo no'
    assert "OWNS" not in _run(tmp_path, out, body=f"_run_detect_vllm_py\n{owns}").stdout


@pytest.mark.parametrize("look", LOOKS)
@pytest.mark.parametrize("over", [dict(FAKE), dict(FAKE, identified=True), dict(CONTAINER, identified=True),
                                  dict(CONTAINER, unit="vllm-docker.service")])
def test_no_sudo_rule_or_log_access_without_a_service(tmp_path, over, look):
    got = _privileges(tmp_path, _lines(**over), look)
    assert "LSA_VLLM" not in got["llm-systems-agent"] and "llm-vllm-svcconfig-apply" not in got
    assert _calls(tmp_path) == ""


def test_answering_process_is_saved(tmp_path):
    r = _run(tmp_path, _lines(**FAKE, identified=True))
    assert "ENABLE=true URL=http://127.0.0.1:8000 UNIT= USER=llmsys" in r.stdout


@pytest.mark.parametrize("over", [dict(running=False, pid=None, unit_state="inactive"), dict(identified=False)])
@pytest.mark.parametrize("look", LOOKS)
def test_stopped_or_loading_service_still_counts(tmp_path, over, look):
    got = _privileges(tmp_path, _lines(**dict(RUNNING, unit_user="", **over)), look)
    assert "restart my-vllm.service" in got["llm-systems-agent"] and _calls(tmp_path) == GROUP


@pytest.mark.parametrize("saved,pre,want", [
    ("", "ENABLE_VLLM=true VLLM_FLAG_EXPLICIT=true", True), ("", "INSTALL_VLLM=true", True),
    ("VLLM_ENABLED: true\n", "", False), ("VLLM_ENABLED: true\n", "systemctl() { return 0; }", True),
    ("VLLM_ENABLED: true\n", "_vllm_rule_installed() { return 0; }", True),
    ('VLLM_ENABLED: true\nVLLM_SYSTEMD_UNIT: "mine"\n', "", True), ('VLLM_SYSTEMD_UNIT: "mine"\n', "", False),
    ("VLLM_ENABLED: true\n", "VLLM_SYSTEMD_UNIT_OVERRIDE=mine.service", True),
    ("", "systemctl() { return 0; }; _vllm_rule_installed() { return 0; }", False)])
def test_grants_need_vllm_on_and_a_service(tmp_path, saved, pre, want):
    _saved(tmp_path, saved)
    r = _run(tmp_path, _lines(), pre, "if _vllm_grant_wanted; then echo WANTED; fi")
    assert ("WANTED" in r.stdout) is want


def test_installed_rule_is_read_through_sudo():
    script = (f"{_func('_vllm_rule_installed')}\nSUDO=asroot\nasroot() {{ shift; echo \"$*\"; }}\n_vllm_rule_installed")
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert r.stdout == "-q ^Cmnd_Alias LSA_VLLM /etc/sudoers.d/llm-systems-agent\n"


NO_VLLM = "VLLM_FLAG_EXPLICIT=true VLLM_SYSTEMD_UNIT_OVERRIDE=my-vllm.service FROM_SELF_UPDATE=false"


def _no_vllm_steps(tmp_path: Path, steps: str) -> None:
    """Runs these install.sh steps with --no-vllm --vllm-unit and checks that nothing is granted."""
    got = _privileges(tmp_path, _lines(**RUNNING), f'{NO_VLLM}\n_run_as() {{ shift; "$@"; }}\n{steps}')
    assert "LSA_VLLM" not in got["llm-systems-agent"] and "llm-vllm-svcconfig-apply" not in got
    assert _calls(tmp_path) == ""


def test_no_vllm_wins_over_the_unit_flag_on_update(tmp_path):
    cfg = _saved(tmp_path, "VLLM_ENABLED: true\n")
    _no_vllm_steps(tmp_path, "_write_vllm_off\n" + _update_block())
    assert cfg.read_text() == "VLLM_ENABLED: false\nVLLM_AUTODETECT: false\n"


@pytest.mark.parametrize("saved", ["VLLM_ENABLED: true\n", ""])
def test_no_vllm_wins_over_the_unit_flag_on_install_and_rerun(tmp_path, saved):
    text = INSTALL_SH.read_text()
    probe = re.search(r"^  if \$VLLM_FLAG_EXPLICIT \|\| \$INSTALL_VLLM; then\n.*?^  fi\n", text, re.S | re.M)
    off = re.search(r"^# A re-run with --no-vllm.*?^fi\n", text, re.S | re.M)
    assert probe and off
    if saved:
        cfg = _saved(tmp_path, saved)
    steps = f"_cfg_is_new={'false' if saved else 'true'}\n_run_detect_vllm_py\n{probe.group(0)}{off.group(0)}"
    _no_vllm_steps(tmp_path, steps)
    if saved:
        assert cfg.read_text() == "VLLM_ENABLED: false\nVLLM_AUTODETECT: false\n"


def test_functions_used_by_update_are_defined_before_it():
    text = INSTALL_SH.read_text()
    start = text.index("\nif $DO_UPDATE; then")
    for name in ("_run_detect_vllm_py", "_find_vllm_for_update", "_grant_vllm_journal_access", "_saved_vllm", "_vllm_saved_off",
                 "_write_vllm_off", "_run_as", "_runs_vllm", "_granted_vllm_unit", "_choose_vllm_rights",
                 "_root_helper_ours", "_install_root_file", "_install_svcconfig_helper", "_render_sudoers",
                 "_root_helpers_copy"):
        assert text.index(f"\n{name}() {{") < start, name


# ---- a service only the config names ----

def _rights(tmp_path: Path, said: str, pre: str = "", rule: str = "", look: str = "_detect_vllm",
            saved: str = 'VLLM_ENABLED: true\nVLLM_SYSTEMD_UNIT: "ssh.service"\n') -> tuple:
    """(the service allowed or '', the calls) when the detector says this about ssh.service; `rule` was allowed before."""
    _saved(tmp_path, saved)
    pre = "\n".join([
        f'_runs_vllm() {{ echo "asked $1" >> "$CALLS"; [[ "$1" == ssh.service ]] && printf %s {said} || printf yes; }}',
        f"_vllm_rule_installed() {{ [[ -n '{rule}' ]]; }}", f"_granted_vllm_unit() {{ printf %s '{rule}'; }}",
        "_root_helper_ours() { return 0; }",
        'rm() { [[ "$*" != *svcconfig-apply* ]] || echo "rm $*" >> "$CALLS"; }',
        '_warn() { echo "warn: $*" >> "$CALLS"; }', pre])
    got = _privileges(tmp_path, _lines(), f"{pre}\n{look}")
    rules = got["llm-systems-agent"]
    m = re.search(r"systemctl stop (\S+),", rules.split("Cmnd_Alias LSA_VLLM", 1)[1]) if "LSA_VLLM" in rules else None
    unit, helper, calls = m.group(1) if m else "", got.get("llm-vllm-svcconfig-apply", ""), _calls(tmp_path)
    assert (f"UNIT_PATH='/etc/systemd/system/{unit}'" in helper) if unit else not helper
    assert ("rm -f /usr/local/sbin/llm-vllm-svcconfig-apply" in calls) is (not unit)
    return unit, calls


@pytest.mark.parametrize("look", LOOKS)
@pytest.mark.parametrize("said,rule,want,warned", [
    ("yes", "", "ssh.service", ""), ("no", "", "", "service ssh.service does not run vLLM"),
    ("unknown", "", "", "could not be checked"), ("no", "ssh.service", "", "service ssh.service does not run vLLM"),
    ("unknown", "ssh.service", "ssh.service", "could not be checked"),
    ("no", "my-vllm.service", "my-vllm.service", "ssh.service does not run vLLM"),
    ("unknown", "my-vllm.service", "my-vllm.service", "could not be checked"),
    ("no", "vllm.service", "vllm.service", "ssh.service does not run vLLM")])
def test_a_service_from_the_config_must_run_vllm(tmp_path, look, said, rule, want, warned):
    unit, calls = _rights(tmp_path, said, rule=rule, look=look)
    assert unit == want
    assert calls.count("warn: ") == (1 if warned else 0) and warned in calls
    assert GROUP in calls


def test_the_unit_flag_needs_no_check(tmp_path):
    unit, calls = _rights(tmp_path, "no", "VLLM_SYSTEMD_UNIT_OVERRIDE=ssh.service", look=":")
    assert unit == "ssh.service" and "asked" not in calls


@pytest.mark.parametrize("pre", ["VLLM_FLAG_EXPLICIT=true ENABLE_VLLM=true", "INSTALL_VLLM=true"])
@pytest.mark.parametrize("said,want", [("no", ""), ("unknown", ""), ("yes", "ssh.service")])
def test_the_other_flags_do_not_vouch_for_the_configs_service(tmp_path, pre, said, want):
    unit, calls = _rights(tmp_path, said, pre, look=":")
    assert unit == want and "asked ssh.service" in calls


@pytest.mark.parametrize("pre", ["VLLM_FLAG_EXPLICIT=true ENABLE_VLLM=true", "INSTALL_VLLM=true"])
def test_the_other_flags_still_allow_the_default_service(tmp_path, pre):
    unit, calls = _rights(tmp_path, "no", pre, look=":", saved="")
    assert unit == "vllm.service" and "asked" not in calls


# ---- a step that fails ----

SBIN, RULES = "/usr/local/sbin/", "/etc/sudoers.d/llm-systems-agent"


def _old(rule: str) -> str:
    return f"# Managed by llm-systems-agent installer. old {rule}\n"


def _apply_with_failure(tmp_path: Path, step: str, broken: "str | tuple", rule: str = "", unit: str = "mine.service") -> tuple:
    """(succeeded, files by name) of a run where install or mv fails for the file or files `broken`."""
    root = tmp_path / "root"
    folders = [root / "etc/sudoers.d", root / "usr/local/sbin"]
    for d in folders:
        d.mkdir(parents=True)
    for f in ("llm-systems-agent", "llm-svcconfig-apply", "llm-vllm-svcconfig-apply") if rule else ():
        (folders[f != "llm-systems-agent"] / f).write_text(_old(rule))
    for f in ("llm-systems-agent.sudoers.tmpl", "llm-svcconfig-apply.sh.tmpl"):
        shutil.copy(AGENT_DIR / "install" / f, tmp_path / f)
    funcs = "".join(_func(f) for f in (
        "_resolved_llama_unit", "_choose_llama_rights", "_subst_tokens", "_root_helper_ours", "_root_helpers_copy", "_install_root_file",
        "_install_svcconfig_helper", "_render_sudoers", "_apply_sudoers_and_wrapper"))
    for d in ("/etc/sudoers.d", "/usr/local/sbin"):
        funcs = funcs.replace(d, f"{root}{d}")
    broken = "|".join(f"{root}{b}" for b in ([broken] if isinstance(broken, str) else broken))
    fail = f'case "${{@: -1}}" in {broken}) return 1 ;; esac'
    pre = "\n".join([
        "visudo() { return 0; }", funcs, f"VLLM_FLAG_EXPLICIT=true ENABLE_VLLM=true VLLM_SYSTEMD_UNIT_OVERRIDE={unit}",
        "install() {", fail if step == "install" else ":",
        '  local a=(); while (( $# )); do case "$1" in -o|-g) shift 2 ;; *) a+=("$1"); shift ;; esac; done',
        '  command install "${a[@]}"; }',
        f'mv() {{ {fail if step == "mv" else ":"}; command mv "$@"; }}'])
    r = _run(tmp_path, "", pre, "if _apply_sudoers_and_wrapper 2>/dev/null; then echo RC=0; fi")
    return "RC=0" in r.stdout, {f.name: f.read_text() for d in folders for f in d.iterdir()}


@pytest.mark.parametrize("step,suffix", [("install", ".new"), ("mv", "")])
@pytest.mark.parametrize("rule", ["", "old.service", "mine.service"])
def test_no_vllm_rule_when_its_helper_cannot_be_installed(tmp_path, step, suffix, rule):
    ok, got = _apply_with_failure(tmp_path, step, f"{SBIN}llm-vllm-svcconfig-apply{suffix}", rule)
    assert ok and set(got) == {"llm-systems-agent", "llm-svcconfig-apply"}
    assert "LSA_VLLM" not in got["llm-systems-agent"] and "LSA_LLAMA" in got["llm-systems-agent"]


@pytest.mark.parametrize("step,suffix", [("install", ".new"), ("mv", "")])
@pytest.mark.parametrize("rule", ["", "old.service"])
def test_nothing_changes_when_the_llama_helper_cannot_be_installed(tmp_path, step, suffix, rule):
    ok, got = _apply_with_failure(tmp_path, step, f"{SBIN}llm-svcconfig-apply{suffix}", rule)
    assert not ok and set(got.values()) == ({_old(rule)} if rule else set())


@pytest.mark.parametrize("step,suffix", [("install", ".new"), ("mv", "")])
@pytest.mark.parametrize("rule", ["", "old.service", "mine.service"])
def test_old_rule_and_helpers_stay_when_the_rules_cannot_be_installed(tmp_path, step, suffix, rule):
    ok, got = _apply_with_failure(tmp_path, step, RULES + suffix, rule)
    assert not ok and set(got.values()) == ({_old(rule)} if rule else set()) and len(got) == (3 if rule else 0)


def test_a_run_without_a_failure_leaves_only_the_new_files(tmp_path):
    ok, got = _apply_with_failure(tmp_path, "mv", "/none", "old.service")
    assert ok and set(got) == {"llm-systems-agent", "llm-svcconfig-apply", "llm-vllm-svcconfig-apply"}
    assert "stop mine.service" in got["llm-systems-agent"] and "/mine.service'" in got["llm-vllm-svcconfig-apply"]


@pytest.mark.parametrize("step,suffix", [("install", ".new"), ("mv", "")])
def test_old_rule_keeps_its_helper_when_the_vllm_helper_and_the_rules_fail(tmp_path, step, suffix):
    ok, got = _apply_with_failure(tmp_path, step, (f"{SBIN}llm-vllm-svcconfig-apply{suffix}", RULES + suffix), "old.service")
    assert not ok
    assert got["llm-systems-agent"] == got["llm-vllm-svcconfig-apply"] == _old("old.service")


def test_failed_llama_helper_names_the_way_out():
    fn = _func("_apply_sudoers_and_wrapper")
    assert fn.index("could not install $sbin/llm-svcconfig-apply") < fn.index("add --no-sudoers") \
        < fn.index("svcconfig helper installed")
    assert re.search(r"^    --no-sudoers\)", INSTALL_SH.read_text(), re.M)


def test_uninstall_removes_only_our_root_helpers(tmp_path):
    text = INSTALL_SH.read_text()
    m = re.search(r"^    for _helper in .*?^    done\n", text, re.S | re.M)
    assert m and text.index("\nif $DO_UNINSTALL; then") < text.index("removed /etc/sudoers.d/llm-systems-agent") < m.start()
    assert text.index("\n_root_helper_ours() {") < text.index("\nif $DO_UNINSTALL; then")
    names = ("llm-svcconfig-apply", "llm-vllm-svcconfig-apply")
    for ours in (names, names[:1], names[1:], ()):
        for n in names:
            (tmp_path / n).write_text("# Managed by llm-systems-agent installer. x\n" if n in ours else "#!/bin/sh\n")
        script = "set -euo pipefail\nSUDO=''\n" + _func("_root_helper_ours") + m.group(0).replace("/usr/local/sbin", str(tmp_path))
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
        assert r.returncode == 0 and r.stdout.count("✓ removed") == len(ours), r.stderr
        assert [n for n in names if (tmp_path / n).exists()] == [n for n in names if n not in ours]


def test_vllm_service_needs_no_check(tmp_path):
    unit, calls = _rights(tmp_path, "no", HAS_UNIT, saved="VLLM_ENABLED: true\n")
    assert unit == "vllm.service" and "asked" not in calls


def test_a_found_service_needs_no_check(tmp_path):
    got = _privileges(tmp_path, _lines(**dict(RUNNING, unit_user="")), "_runs_vllm() { printf no; }\n_detect_vllm")
    assert "stop my-vllm.service" in got["llm-systems-agent"]


@pytest.mark.parametrize("steps", ["_write_vllm_off\n_find_vllm_for_update", "_write_vllm_off"])
def test_no_vllm_drops_the_rule_and_the_helper(tmp_path, steps):
    unit, calls = _rights(tmp_path, "yes", 'VLLM_FLAG_EXPLICIT=true\n_run_as() { shift; "$@"; }', "ssh.service", steps)
    assert unit == "" and "asked" not in calls and GROUP not in calls


@pytest.mark.parametrize("fake,want", [
    ("print('yes')", "yes"), ("print('no')", "no"), ("print('unknown')", "unknown"), ("print('yes no')", "unknown"),
    ("import nope", "unknown"), ("print('yes'); raise SystemExit(3)", "unknown"), ("import time; time.sleep(60)", "unknown")])
def test_runs_vllm_answer(tmp_path, fake, want):
    r = _run(tmp_path, "", 'timeout() { command timeout -k 1 2 "${@:4}"; }\n'
             f'cat > "$INSTALLER_DIR/detect_vllm.py" <<< "{fake}"', 'echo "SAID=$(_runs_vllm x.service)"')
    assert f"SAID={want}\n" in r.stdout


def test_runs_vllm_asks_the_running_installers_detector_as_root(tmp_path):
    _run(tmp_path, "", "SUDO=asroot INSTALLER_DIR=/mine TMPL_DIR=/theirs\nasroot() { echo \"$*\" > \"$CALLS\"; }",
         "_runs_vllm x.service")
    assert _calls(tmp_path) == "timeout -k 5 30 python3 -I -B /mine/detect_vllm.py --runs-vllm x.service\n"
    text = INSTALL_SH.read_text()
    assert text.count("INSTALLER_DIR=") == 1 and '\nINSTALLER_DIR="$TMPL_DIR"\n' in text
    # The templates stay with the running installer too: set once, never moved by --update.
    assert re.findall(r"^\s*TMPL_DIR=.*", text, re.M) == [
        'TMPL_DIR="$SRC_DIR/install"', '  TMPL_DIR="$SRC_DIR/install" _compute_required_install_files']


def test_the_real_detector_answers_no_for_the_agents_own_service(tmp_path):
    r = _run(tmp_path, "", f"INSTALLER_DIR={AGENT_DIR / 'install'}", 'echo "SAID=$(_runs_vllm llm-systems-agent.service)"')
    assert "SAID=no\n" in r.stdout


def test_granted_unit_and_helper_check_read_the_installed_files(tmp_path):
    rules, helper = tmp_path / "rules", tmp_path / "helper"
    funcs = (_func("_vllm_rule_installed") + _func("_granted_vllm_unit") + _func("_root_helper_ours")).replace(
        "/etc/sudoers.d/llm-systems-agent", str(rules))
    script = f"set -euo pipefail\nSUDO=''\n{funcs}echo \"U=$(_granted_vllm_unit)\"\nif _root_helper_ours {helper}; then echo OURS; fi"

    def out():
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, check=True).stdout

    assert out() == "U=\n"
    tmpl = (AGENT_DIR / "install/llm-systems-agent.sudoers.tmpl").read_text()
    rules.write_text(tmpl.replace("${VLLM_UNIT}", "mine@1.service"))
    helper.write_text("#!/bin/sh\n")
    assert out() == "U=mine@1.service\n"
    shutil.copy(AGENT_DIR / "install/llm-svcconfig-apply.sh.tmpl", helper)
    assert out() == "U=mine@1.service\nOURS\n"
    rules.write_text(tmpl.replace("${VLLM_UNIT}", "*"))
    helper.rename(tmp_path / "real")
    helper.symlink_to(tmp_path / "real")
    assert out() == "U=\n"


def test_install_adds_journal_group_only_with_vllm(tmp_path):
    _run(tmp_path, _lines(), body="_detect_vllm\n_grant_vllm_journal_access")
    assert _calls(tmp_path) == ""
    _run(tmp_path, _lines(**dict(RUNNING, unit_user="")), body="_detect_vllm\n_grant_vllm_journal_access")
    assert _calls(tmp_path) == "usermod -aG systemd-journal llmsys\n"
    text = INSTALL_SH.read_text()
    assert text.rindex("\n_grant_vllm_journal_access\n") > text.rindex("\n  _apply_sudoers_and_wrapper || exit 1\n")


# ---- agent user ----

def test_llama_and_lms_users_win(tmp_path):
    for pre, want in (("LLAMA_DETECTED_UNIT_USER=llama", "llama"), ("LLAMA_DETECTED_UNIT_USER=1000", "vllm"), ("LMS_DETECTED_PROCESS_USER=ana", "ana"),
                      ("LLAMA_DETECTED_UNIT_USER=root", "vllm"), ("USER_ARG_EXPLICIT=true", "llmsys")):
        assert f"USER={want}\n" in _run(tmp_path, _lines(**RUNNING), pre).stdout, pre


def test_vllm_user_waits_for_lm_studio(tmp_path):
    r = _run(tmp_path, _lines(**RUNNING), body="_run_detect_vllm_py\n_propose_agent_user")
    assert "USER=llmsys" in r.stdout


def test_root_numeric_and_unmanaged_users_never_proposed(tmp_path):
    for over in (dict(unit_user="root"), dict(unit_user="0"), dict(unit_user="1000"),
                 dict(unit_user="", process_user="ana"), dict(unit="", unit_user="", process_user="ana")):
        r = _run(tmp_path, _lines(**dict(RUNNING, **over)))
        assert "USER=llmsys" in r.stdout and "runs as" not in r.stdout, over


def _run_precheck(tmp_path: Path, vllm: str, flags: str = "") -> str:
    text = INSTALL_SH.read_text()
    m = re.search(r"^# Fresh auto installs: else vLLM's user.*?^fi\n", text, re.S | re.M)
    assert m and text.index(m.group(0)) < text.index('while ! _user_exists "$USER_ARG"; do')
    return _run(tmp_path, vllm, f"USER_ARG=newuser ROLE=auto\n{flags}", m.group(0)).stdout


def test_vllm_user_proposed_before_account_step(tmp_path):
    assert "USER=vllm" in _run_precheck(tmp_path, _lines(**RUNNING))
    for flags in ("VLLM_FLAG_EXPLICIT=true", "INSTALL_VLLM=true", "ROLE=system_only", "USER_ARG_EXPLICIT=true"):
        assert "USER=newuser" in _run_precheck(tmp_path, _lines(**RUNNING), flags), flags
    assert "USER=newuser" in _run_precheck(tmp_path, _lines())


# ---- files and closing note ----

def test_detect_vllm_shipped_and_copied_in_both_paths():
    text = INSTALL_SH.read_text()
    assert '"$TMPL_DIR/detect_vllm.py"\n' in _func("_compute_required_install_files")
    assert '_copy_in "$TMPL_DIR" "$INSTALL_DIR/install" detect_llama.py detect_lms.py detect_vllm.py\n' in text
    assert text.count('_run_as "$USER_ARG" cp "$SRC_DIR/install/detect_vllm.py" "$INSTALL_DIR/install/detect_vllm.py"') == 1
    assert text.count('chmod 0644 "$INSTALL_DIR/install/detect_vllm.py"') == 2


def test_closing_note_counts_vllm():
    text = INSTALL_SH.read_text()
    m = re.search(r"^if \[\[ \"\$AGENT_OS\" == \"linux\" \]\] \\\n(?:.*\\\n)*.*\"\$_gpu_vendor\".*\\\n(.*); then$",
                  text, re.M)
    assert m and '"$ENABLE_VLLM" != "true"' in m.group(1)
    assert '_vllm_detected && _vllm_found="detected"' in text


def test_closing_note_puts_the_setting_before_the_update():
    note = INSTALL_SH.read_text().split("After installing LM Studio or vLLM yourself", 1)[1][:900]
    assert note.index("VLLM_ENABLED: true") < note.index("--update")
    assert "restart the agent" not in note


# ---- time limit of the other detectors ----

@pytest.mark.parametrize("name,var", [("_run_detect_llama_py", "LLAMA"), ("_run_detect_lms_py", "LMS")])
def test_other_detectors_are_time_limited(tmp_path, name, var):
    f = tmp_path / f"detect_{var.lower()}.py"
    pre = f"set -euo pipefail\nTMPL_DIR={tmp_path}\n{_func(name)}\n"
    end = f'\n{name}\necho "FOUND=${{{var}_DETECTED_FOUND}}"'

    def run(code, stub=""):
        f.write_text(code)
        r = subprocess.run(["bash", "-c", pre + stub + end], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=30)
        assert r.returncode == 0, r.stderr
        return r.stdout

    found = f"print('{var}_DETECTED_FOUND=true')\n"
    assert run(found) == "FOUND=true\n"
    limited = 'timeout() { [[ "$1 $2 $3" == "-k 5 30" ]] || return 9; shift 3; command timeout -k 1 1 "$@"; }'
    assert run(found.replace(")", ", flush=True)") + "import time\ntime.sleep(60)\n", limited) == "FOUND=\n"
    no_timeout = 'command() { [[ "$*" != "-v timeout" ]] || return 1; builtin command "$@"; }\ntimeout() { return 127; }'
    assert run(found, no_timeout) == "FOUND=true\n"
    # Without the timeout command python3 holds the limit, here cut from 30 s to 1 s.
    by_python = no_timeout + ('\npython3() { [[ "$1 $2 $4" == "-I -c 30" ]] || return 9; '
                              'builtin command python3 -I -c "$3" 1 "${@:5}"; }')
    assert run(found, by_python) == "FOUND=true\n"
    assert run(found.replace(")", ", flush=True)") + "import time\ntime.sleep(60)\n", by_python) == "FOUND=\n"


# ---- config rewrites ----

def _llama_rewrite() -> str:
    text = INSTALL_SH.read_text()
    code = next(b for b in re.findall(r"<<'PYEOF'\n(.*?)\nPYEOF", text, re.S) if "_set('LLAMA_ENABLED', 'true')" in b)
    assert "vllm" not in code.lower()
    return code


@pytest.mark.parametrize("which", ["vllm", "llama"])
@pytest.mark.parametrize("broken", [False, True])
def test_rewrite_ignores_leftovers_and_links_and_cleans_up(tmp_path, which, broken):
    code = _llama_rewrite() if which == "llama" else re.search(
        r"<<'PYEOF'[^\n]*\n(.*?)\nPYEOF", _func("_write_vllm_off"), re.S).group(1)
    if broken:
        code = "import os\ndef _no(*a): raise OSError('no')\nos.replace = _no\n" + code
    victim, folder = tmp_path / "victim", tmp_path / "inst"
    victim.write_text("keep")
    folder.mkdir()
    cfg = folder / "agent_config.yaml"
    old = "LLAMA_ENABLED: false\nVLLM_ENABLED: true\n"
    cfg.write_text(old)
    cfg.chmod(0o640)
    (folder / "agent_config.yaml.tmp").symlink_to(victim)
    r = subprocess.run([sys.executable, "-I", "-c", code, str(cfg), *([""] * 9 if which == "llama" else [])],
                       capture_output=True, text=True, timeout=30, preexec_fn=lambda: os.umask(0o077))
    assert (r.returncode != 0) is broken, r.stderr
    assert (cfg.read_text() == old) is broken and victim.read_text() == "keep"
    assert cfg.stat().st_mode & 0o777 == 0o640 and not cfg.is_symlink()
    assert sorted(p.name for p in folder.iterdir()) == ["agent_config.yaml", "agent_config.yaml.tmp"]
