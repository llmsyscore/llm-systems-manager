"""install.sh / update.sh / agent install.sh: consent wiring, EXIT-trap failure report, no re-prompt."""
import json
import re
from pathlib import Path

INSTALLER = Path(__file__).resolve().parents[1]
REPO = INSTALLER.parents[1]
INSTALL = (INSTALLER / "install.sh").read_text()
UPDATE = (INSTALLER / "update.sh").read_text()
AGENT = (REPO / "agent" / "install" / "install.sh").read_text()
LIB = (INSTALLER / "lib-common.sh").read_text()


def test_install_asks_once_after_lib_common_and_before_mode5():
    i_lib = INSTALL.index('. "$REPO_SRC/tools/installer/lib-common.sh"')
    i_consent = INSTALL.index("\n  telemetry_consent\n")
    i_mode5 = INSTALL.index('banner "Mode 5 — Agent installer"')
    assert i_lib < i_consent < i_mode5
    assert INSTALL.count("telemetry_consent\n") == 1


def test_exit_trap_reports_failed_stage():
    assert "_telemetry_on_exit" in INSTALL
    m = re.search(r"_telemetry_on_exit\(\) \{(.*?)\n\}", INSTALL, re.S)
    body = m.group(1)
    assert "failed:" in body and "LLMSYS_STAGE" in body
    assert "telemetry_report_as_user" in body
    assert re.search(r"trap '_telemetry_on_exit; rm -f", INSTALL)


def test_install_success_reports_ok():
    tail = INSTALL[INSTALL.index('ok "Installation succeeded'):]
    assert 'telemetry_report_as_user "$LLMSYS_RUN_USER" install script' in INSTALL
    assert "_TELEMETRY_DONE=1" in INSTALL
    assert "failed:health_checks" in tail


def test_mode5_marks_report_done_before_exit():
    block = INSTALL[INSTALL.index('banner "Mode 5 — Agent installer"'):]
    block = block[:block.index("esac")]
    assert block.index("_TELEMETRY_DONE=1") < block.index('exit "$_rc"')


def test_update_merges_keys_without_prompt():
    assert UPDATE.count("telemetry_consent") == 1
    assert 'telemetry_report_as_user "$LLMSYS_RUN_USER" update script' in UPDATE
    assert "read_toml_key install_report" in UPDATE


def test_agent_installer_writes_consent_file():
    assert "telemetry.json" in AGENT
    assert "LLMSYS_TELEMETRY" in AGENT
    assert "llmsyscore-reports" not in AGENT and "telemetry-receiver" not in AGENT
    assert '"endpoint"' not in AGENT
    assert "telemetry-report.sh" in AGENT


def test_update_skips_under_ci():
    line = next(l for l in UPDATE.splitlines() if "read_toml_key install_report" in l)
    assert '-z "${CI:-}"' in line


def test_root_callers_send_as_the_run_user_and_never_chown():
    for text in (INSTALL, UPDATE):
        assert "telemetry_chown" not in text
        assert re.search(r"\btelemetry_report (install|update) ", text) is None
    # The one chown -h is the installer's own hand-over of its folder on macOS.
    hand_over = re.search(r"^_prepare_install_dir\(\) \{\n.*?^\}\n", AGENT, re.S | re.M).group(0)
    assert AGENT.count("chown -h") == hand_over.count("chown -h") == 1
    assert '_run_as "$USER_ARG" "$_tele_py" -I - "$INSTALL_DIR/state"' in AGENT
    assert '_run_as "$USER_ARG" env LLMSYS_TELEMETRY=1' in AGENT


def test_exit_hook_needs_existing_data_dir():
    body = re.search(r"_telemetry_on_exit\(\) \{(.*?)\n\}", INSTALL, re.S).group(1)
    assert body.index('[[ -d "$d" && ! -L "$d" ]] || return 0') < body.index("telemetry_report_as_user")


def test_final_block_creates_missing_data_dir_before_report():
    i_ok = INSTALL.index('telemetry_report_as_user "$LLMSYS_RUN_USER" install script "$MODE" ok')
    head = INSTALL[INSTALL.rindex("_TELEMETRY_DONE=1", 0, i_ok):i_ok]
    assert '[[ "$MODE" != "6" && ! -e "$LLMSYS_INSTALL_DIR/data" ]]' in head
    assert ('$SUDO install -d -m 0750 -o "$LLMSYS_RUN_USER" -g "$LLMSYS_RUN_GROUP" "$LLMSYS_INSTALL_DIR/data"'
            ' 2>/dev/null || true') in head


NOTICE = ("Anonymous install and crash reports are on after this upgrade; turn them off in "
          "Settings › Telemetry & analytics or set install_report = false in llm-systems.toml")


def test_update_asks_only_when_the_section_is_new_and_a_human_is_present():
    i_check = UPDATE.index("grep -q '^\\[manager.telemetry\\]' \"$_live_toml\"")
    i_consent = UPDATE.index("telemetry_consent")
    guard = UPDATE[UPDATE.rindex("if [[", 0, i_consent):i_consent]
    assert "(( ! ASSUME_YES ))" in guard
    assert i_check < i_consent < UPDATE.index("toml_reconcile.py\" merge")
    assert "-t 0" in guard
    assert NOTICE in UPDATE
    assert 'telemetry_write_answers "$_live_toml"' in UPDATE


def test_install_sh_revision_is_bumped():
    rev = int(re.search(r"^_INSTALL_SH_REVISION=(\d+)$", INSTALL, re.M).group(1))
    assert rev >= 20261014002


def test_agent_stages_a_readable_root_for_the_report():
    block = AGENT[AGENT.index("# Agent-only install report"):]
    assert '_run_as "$USER_ARG" test -r "$_tele_root/llm-systems-manager/backend/telemetry.py"' in block
    assert "mktemp -d /tmp/llmsys-telemetry.XXXXXX" in block
    assert '--root "$_tele_root"' in block
    assert '--version "$_tele_ver"' in block
    assert """_tele_ver="$(sed -nE 's/^VERSION = "(.*)"/\\1/p' "$SRC_DIR/llm-systems-agent.py" | head -1)\"""" in block


def test_agent_rerun_with_an_install_id_reports_update():
    i_check = AGENT.index('test -s "$INSTALL_DIR/state/install-id" 2>/dev/null && _tele_event=update')
    i_write = AGENT.index('_run_as "$USER_ARG" "$_tele_py" -I - "$INSTALL_DIR/state"')
    assert i_check < i_write
    assert '--event "$_tele_event" --channel script --mode 5' in AGENT


def test_agent_exit_hook_reports_the_failed_stage_once():
    body = re.search(r"_agent_tele_on_exit\(\) \{(.*?)\n\}", AGENT, re.S).group(1)
    assert "(( rc != 0 )) || return 0" in body
    assert '_agent_tele_report "failed:$_tele_stage"' in body
    assert "trap _agent_tele_on_exit EXIT" in AGENT
    report = re.search(r"_agent_tele_report\(\) \{(.*?)\n\}", AGENT, re.S).group(1)
    assert report.index("$_tele_sent && return 0") < report.index("_tele_sent=true") < report.index("telemetry-report.sh\" --event")
    for stage in ("files", "runtime", "config", "venv", "sudoers", "service", "finish"):
        assert f"_tele_stage={stage}" in AGENT, stage


def test_agent_report_carries_provider_and_outcome():
    report = re.search(r"_agent_tele_report\(\) \{(.*?)\n\}", AGENT, re.S).group(1)
    assert 'LLMSYS_TELEMETRY_PROVIDER="$_tele_provider"' in report
    assert '--outcome "$1"' in report
    assert AGENT.rstrip().endswith('_agent_tele_report "$_tele_outcome"')


def test_linux_start_without_health_marks_agent_start_failed():
    i_start = AGENT.index('$SUDO systemctl is-active --quiet llm-systems-agent.service')
    block = AGENT[i_start:AGENT.index("  else\n    PLIST_DEST=", i_start)]
    assert "$SUDO systemctl restart llm-systems-agent.service" in block
    assert block.index("restart llm-systems-agent") < block.index("_agent_health_ok")
    assert "_agent_health_ok" in block
    assert '_tele_outcome="failed:agent_start"' in block
    helper = re.search(r"_agent_health_ok\(\) \{(.*?)\n\}", AGENT, re.S).group(1)
    assert "AGENT_BIND_PORT" in helper and "AGENT_BIND_HOST" in helper
    assert "for scheme in http https" in helper


def _agent_report_harness(tmp_path, tail, env=None):
    import subprocess
    funcs = "\n".join(re.search(rf"\n({name}\(\) \{{.*?\n\}})", AGENT, re.S).group(1)
                      for name in ("_agent_tele_report", "_agent_tele_on_exit"))
    tmp_path.mkdir(parents=True, exist_ok=True)
    root = tmp_path / "tree"
    (root / "agent").mkdir(parents=True)
    (root / "agent" / "llm-systems-agent.py").write_text('VERSION = "v9"\n')
    (root / "llm-systems-manager" / "backend").mkdir(parents=True)
    (root / "llm-systems-manager" / "backend" / "telemetry.py").write_text("")
    (root / "tools" / "installer").mkdir(parents=True)
    log = tmp_path / "calls.txt"
    (root / "tools" / "installer" / "telemetry-report.sh").write_text(
        f'#!/usr/bin/env bash\necho "$LLMSYS_TELEMETRY_PROVIDER $*" >> "{log}"\n'
        f'echo "$LLMSYS_TELEMETRY_LLAMA_INSTALL/$LLMSYS_TELEMETRY_LLAMA_BACKEND/$LLMSYS_TELEMETRY_APPROVED/'
        f'$LLMSYS_TELEMETRY_MODELS" >> "{log}.env"\n')
    script = f"""set -euo pipefail
_run_as() {{ shift; "$@"; }}
SUDO="" USER_ARG=me SRC_DIR="{root}/agent" INSTALL_DIR="{tmp_path}/inst" VERSION=v0
ENABLE_LLAMA=false ENABLE_LMS=true ENABLE_VLLM=false LLMSYS_TELEMETRY="${{T:-1}}"
LLAMA_INSTALLED_THIS_RUN="${{LIT:-false}}" LLAMA_INSTALLED_METHOD="${{LIM:-}}" LLAMA_INSTALLED_BACKEND="${{LIB:-}}"
_tele_event=update _tele_outcome=ok _tele_stage=files _tele_sent=false
{funcs}
trap _agent_tele_on_exit EXIT
{tail}
"""
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", **(env or {})})
    return r, (log.read_text().splitlines() if log.exists() else [])


def test_agent_failed_run_sends_one_failed_report(tmp_path):
    r, calls = _agent_report_harness(tmp_path, "_tele_stage=venv\nfalse")
    assert r.returncode == 1
    assert len(calls) == 1
    assert calls[0].startswith("lms --event update --channel script --mode 5 --outcome failed:venv ")


def test_agent_finished_run_sends_one_report_and_no_failure(tmp_path):
    r, calls = _agent_report_harness(tmp_path, '_tele_appr=yes _tele_models=2+\n_agent_tele_report "$_tele_outcome"\nexit 0')
    assert r.returncode == 0, r.stderr
    assert len(calls) == 1 and " --outcome ok " in calls[0]
    assert (tmp_path / "calls.txt.env").read_text().splitlines() == ["none//yes/2+"]


def test_agent_facts_run_before_the_banner_only_for_a_started_ok_run():
    block = AGENT[AGENT.index("# Approval and models seen, for the install report"):
                  AGENT.index("── Agent Installation Complete")]
    assert '"$_tele_outcome" == ok' in block and '"$SKIP_START" != true' in block and '-z "${CI:-}"' in block
    assert block.index("trap '' INT") < block.index("_agent_tele_facts") < block.index("trap _tele_on_int INT")


def test_agent_report_names_the_llama_install(tmp_path):
    for n, (method, want) in enumerate((("release_binary", "prebuilt"), ("conda", "prebuilt"), ("source", "source"))):
        d = tmp_path / str(n)
        r, calls = _agent_report_harness(d, "_tele_stage=venv\nfalse", {"LIT": "true", "LIM": method, "LIB": "vulkan"})
        assert r.returncode == 1 and len(calls) == 1
        assert (d / "calls.txt.env").read_text().splitlines() == [f"{want}/vulkan//"]


def test_no_runtime_hint_gives_runnable_commands():
    block = AGENT[AGENT.index("Recommended next step: install an inference runtime"):]
    assert "$INSTALL_DIR/src/agent/install/install.sh" not in block
    assert "--manager-url $MANAGER_URL --install-llama --llama-backend vulkan" in block
    assert "--manager-url $MANAGER_URL --install-llama=source --llama-backend cuda" in block
    assert "sudo bash <(curl" not in AGENT
    assert "LMS_ENABLED: true" in block


def test_agent_report_sends_nothing_without_consent_or_for_a_full_install(tmp_path):
    for n, env in enumerate(({"T": "0"}, {"LLMSYS_INSTALL_MODE": "1"})):
        r, calls = _agent_report_harness(tmp_path / str(n), "false", env)
        assert r.returncode == 1 and calls == [], env


def test_agent_ctrl_c_reports_cancelled_and_says_so(tmp_path):
    r, calls = _agent_report_harness(tmp_path, "_tele_stage=venv\nexit 130")
    assert r.returncode == 130
    assert len(calls) == 1 and " --outcome failed:cancelled " in calls[0]
    assert "sending the failure report" in r.stderr


def test_agent_failure_after_the_final_report_sends_nothing_more(tmp_path):
    r, calls = _agent_report_harness(tmp_path, '_agent_tele_report "$_tele_outcome"\nfalse')
    assert r.returncode == 1
    assert len(calls) == 1 and " --outcome ok " in calls[0]
    assert "sending the failure report" not in r.stderr


def test_macos_start_check_uses_the_configured_health_address():
    mac = AGENT[AGENT.index('launchctl load -w "$PLIST_DEST"'):AGENT.index("# 6b. Agent state dir")]
    assert "_agent_health_ok" in mac
    assert "127.0.0.1:8082/health" not in mac
    assert '_tele_outcome="failed:agent_start"' in mac


def test_agent_real_ctrl_c_reports_cancelled(tmp_path):
    import signal
    import subprocess
    import time
    funcs = "\n".join(re.search(rf"\n({name}\(\) \{{.*?\n\}})", AGENT, re.S).group(1)
                      for name in ("_agent_tele_report", "_agent_tele_on_exit"))
    int_trap = re.search(r"\n(_tele_on_int\(\) \{ _tele_stage=cancelled; exit 130; \}\ntrap _tele_on_int INT)\n",
                         AGENT).group(1)
    root = tmp_path / "tree"
    (root / "agent").mkdir(parents=True)
    (root / "agent" / "llm-systems-agent.py").write_text('VERSION = "v9"\n')
    (root / "llm-systems-manager" / "backend").mkdir(parents=True)
    (root / "llm-systems-manager" / "backend" / "telemetry.py").write_text("")
    (root / "tools" / "installer").mkdir(parents=True)
    log = tmp_path / "calls.txt"
    (root / "tools" / "installer" / "telemetry-report.sh").write_text(f'#!/usr/bin/env bash\necho "$*" >> "{log}"\n')
    ready = tmp_path / "ready"
    script = f"""set -euo pipefail
_run_as() {{ shift; "$@"; }}
SUDO="" USER_ARG=me SRC_DIR="{root}/agent" INSTALL_DIR="{tmp_path}/inst" VERSION=v0
ENABLE_LLAMA=false ENABLE_LMS=false ENABLE_VLLM=false LLMSYS_TELEMETRY=1
LLAMA_INSTALLED_THIS_RUN=false LLAMA_INSTALLED_METHOD="" LLAMA_INSTALLED_BACKEND=""
_tele_event=install _tele_outcome=ok _tele_stage=venv _tele_sent=false
{funcs}
{int_trap}
trap _agent_tele_on_exit EXIT
touch "{ready}"
for _i in $(seq 1 200); do sleep 0.05; done
"""
    proc = subprocess.Popen(["bash", "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env={"PATH": "/usr/bin:/bin"})
    for _ in range(100):
        if ready.exists():
            break
        time.sleep(0.05)
    proc.send_signal(signal.SIGINT)
    _out, err = proc.communicate(timeout=20)
    assert proc.returncode == 130
    assert "sending the failure report" in err
    assert " --outcome failed:cancelled " in log.read_text()


def _group_ctrl_c(tmp_path, script, again=False):
    """Run a bash script in its own session and Ctrl-C its whole process group once it is ready
    (and a second time once the file AGAIN exists, when again is set)."""
    import contextlib
    import os
    import signal
    import subprocess
    import time

    def wait_for(path):
        for _ in range(100):
            if path.exists():
                break
            time.sleep(0.05)
        assert path.exists()

    files = {name: tmp_path / name.lower() for name in ("READY", "AGAIN", "CALLS")}
    for name, path in files.items():
        script = script.replace(name, str(path))
    proc = subprocess.Popen(["bash", "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=True, env={"PATH": "/usr/bin:/bin"})
    try:
        wait_for(files["READY"])
        time.sleep(0.5)
        os.killpg(proc.pid, signal.SIGINT)
        if again:
            wait_for(files["AGAIN"])
            os.killpg(proc.pid, signal.SIGINT)
        _out, err = proc.communicate(timeout=20)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    return proc.returncode, err


def _func(text, name):
    return re.search(rf"\n({name}\(\) \{{.*?\n\}})", text, re.S).group(1)


def test_agent_pip_filter_keeps_stderr_open_on_group_ctrl_c(tmp_path):
    script = f"""_run_as() {{ "$@"; }}
{_func(AGENT, "_pip_filter")}
_work() {{ sleep 10; echo next; }}
trap 'exit 130' INT
trap 'echo "exit handler ran rc=$?" >&2' EXIT
touch READY
_pip_filter _work
"""
    rc, err = _group_ctrl_c(tmp_path, script)
    assert rc == 130
    assert "exit handler ran rc=130" in err


def test_lib_pip_filter_keeps_stderr_open_on_group_ctrl_c(tmp_path):
    script = f"""{_func(LIB, "pip_filter")}
_work() {{ sleep 10; echo next; }}
trap 'exit 130' INT
trap 'echo "exit handler ran rc=$?" >&2' EXIT
touch READY
pip_filter _work
"""
    rc, err = _group_ctrl_c(tmp_path, script)
    assert rc == 130
    assert "exit handler ran rc=130" in err


def _update_exit_script(stub_sleep=0, restart_phase=0, restart_running=0, unit_failed="return 1"):
    int_trap = re.search(r"\ntrap _on_exit EXIT\n(trap 'exit 130' INT)\n", UPDATE).group(1)
    return f"""SUDO="" DRY_RUN=0 _restart_phase_reached={restart_phase} _restart_running={restart_running} _TOML_MERGE_TMP=""
STOPPED_UNITS=(a.service b.service c.service)
warn() {{ echo "$*" >&2; }}
_unit_failed() {{ {unit_failed}; }}
systemctl() {{ echo "$*" >> CALLS; touch AGAIN; sleep {stub_sleep}; }}
{_func(UPDATE, "_on_exit")}
trap _on_exit EXIT
{int_trap}
touch READY
sleep 10
"""


def test_update_ctrl_c_restarts_the_stopped_services(tmp_path):
    rc, err = _group_ctrl_c(tmp_path, _update_exit_script())
    assert rc == 130
    assert (tmp_path / "calls").read_text() == "start a.service\nstart b.service\nstart c.service\n"


def test_update_second_ctrl_c_does_not_stop_the_restart(tmp_path):
    rc, err = _group_ctrl_c(tmp_path, _update_exit_script(stub_sleep=1), again=True)
    assert rc == 130
    assert (tmp_path / "calls").read_text() == "start a.service\nstart b.service\nstart c.service\n"


def test_update_ctrl_c_in_the_restart_phase_names_the_services(tmp_path):
    rc, err = _group_ctrl_c(tmp_path, _update_exit_script(restart_phase=1, restart_running=1,
                                                          unit_failed='[[ $1 == b.service ]]'))
    assert rc == 130
    assert "sudo systemctl start a.service c.service" in err
    assert not (tmp_path / "calls").exists()


def test_update_failed_finish_after_the_restart_names_nothing(tmp_path):
    import subprocess
    script = _update_exit_script(restart_phase=1).replace("touch READY\nsleep 10\n", "exit 1\n")
    script = script.replace("CALLS", str(tmp_path / "calls"))
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=20,
                       env={"PATH": "/usr/bin:/bin"})
    assert r.returncode == 1
    assert "systemctl start" not in r.stderr
    assert not (tmp_path / "calls").exists()


def test_update_records_a_unit_before_stopping_it():
    for unit in ("llm-systems-manager.service", "llm-systems-alarm-engine.service", "llm-systems-agent.service"):
        assert f'STOPPED_UNITS+=("{unit}")\n      $SUDO systemctl stop {unit} \\\n' in UPDATE


def _install_exit_script(tmp_path, report_body):
    traps = re.search(r"\n(trap '_telemetry_on_exit; rm -f [^\n]*' EXIT)\n(trap 'LLMSYS_STAGE=cancelled; exit 130' INT)\n",
                      INSTALL)
    return f"""LLMSYS_STAGE=deps
telemetry_pick_root() {{ echo /nonexistent; }}
telemetry_report_as_user() {{ {report_body} }}
{traps.group(1)}
{traps.group(2)}
{_func(INSTALL, "_telemetry_on_exit")}
_TELEMETRY_DONE=0 LLMSYS_TELEMETRY=1 LLMSYS_RUN_USER=me MODE=1 REPO_SRC=/nonexistent _TELEMETRY_VERSION=v0
LLMSYS_INSTALL_DIR={tmp_path}/inst
mkdir -p {tmp_path}/inst/data
touch READY
sleep 10
"""


def test_install_ctrl_c_reports_cancelled(tmp_path):
    script = _install_exit_script(tmp_path, 'echo "$*" >> CALLS;')
    rc, err = _group_ctrl_c(tmp_path, script)
    assert rc == 130
    assert " failed:cancelled " in (tmp_path / "calls").read_text()


def test_install_second_ctrl_c_still_finishes_the_report(tmp_path):
    script = _install_exit_script(tmp_path, 'echo "$*" >> CALLS; touch AGAIN; sleep 1; echo finished >> CALLS;')
    rc, err = _group_ctrl_c(tmp_path, script, again=True)
    assert rc == 130
    assert "finished" in (tmp_path / "calls").read_text()


def test_agent_exit_hook_ignores_a_second_ctrl_c():
    assert "local rc=$?\n  trap '' INT\n" in _func(AGENT, "_agent_tele_on_exit")


def test_gpu_vendor_probe_reads_the_drm_vendor(tmp_path):
    import subprocess
    lines = AGENT.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("# GPU: PCI vendor"))
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == "done")
    probe = "\n".join(lines[start:end + 1]).replace("/sys/class/drm", str(tmp_path / "drm"))

    def run():
        return subprocess.run(["bash", "-c", probe + '\necho "v=$_gpu_vendor"'], capture_output=True,
                              text=True, timeout=20, env={"PATH": "/usr/bin:/bin"})

    r = run()
    assert r.stdout.endswith("v=\n")
    (tmp_path / "drm" / "card0" / "device").mkdir(parents=True)
    (tmp_path / "drm" / "card0" / "device" / "vendor").write_text("0x1002\n")
    r = run()
    assert r.stdout.endswith("v=AMD\n")


def test_hint_skips_an_explicit_system_only_role():
    i_cond = AGENT.index('[[ "$ROLE" != "system_only" || "$ROLE_WRITTEN" == "auto" ]]')
    i_if = AGENT.rindex('if [[ "$AGENT_OS" == "linux" ]] \\', 0, i_cond)
    i_hint = AGENT.index("This host has a $_gpu_vendor GPU")
    assert i_if < i_cond < i_hint


def test_rerun_that_installed_llama_writes_only_llama_keys(tmp_path):
    import subprocess
    m = re.search(r'elif \[\[ "\$LLAMA_INSTALLED_THIS_RUN" == true \]\]; then.*?<<\'PYEOF\'\n(.*?)\nPYEOF\n', AGENT, re.S)
    code = m.group(1)
    cfg = tmp_path / "agent_config.yaml"
    cfg.write_text('MANAGER_URL: "https://mgr.example:5000"\nLLAMA_ENABLED: false\n# LLAMA_BIN: ""\n'
                   '# LLAMA_LOG_FILE: "/old.log"\nLLAMA_LOG_FILE: "/live.log"\n'
                   '# LLAMA_BUILD_OPTS:\n#   backend: cpu\n#   jobs: 4\nLMS_ENABLED: true\n')
    cfg.chmod(0o600)
    subprocess.run(["python3", "-", str(cfg), "/opt/llama/bin/llama-server", "", "release_binary", "/opt/llama",
                    "vulkan", "", "", "/opt/llama/llama-server.log", ""], input=code, text=True, check=True)
    text = cfg.read_text()
    assert 'MANAGER_URL: "https://mgr.example:5000"' in text and "LMS_ENABLED: true" in text
    assert "LLAMA_ENABLED: true" in text
    assert 'LLAMA_BIN: "/opt/llama/bin/llama-server"' in text
    assert 'LLAMA_BUILD_METHOD: "release_binary"' in text
    assert "LLAMA_BUILD_OPTS:\n  backend: vulkan\n#   jobs: 4" in text
    assert "LLAMA_CONFIG_INI" not in text
    assert '# LLAMA_LOG_FILE: "/old.log"\nLLAMA_LOG_FILE: "/opt/llama/llama-server.log"' in text
    assert oct(cfg.stat().st_mode & 0o777) == "0o600"
    assert not (tmp_path / "agent_config.yaml.tmp").exists()


def test_rerun_llama_config_write_keeps_a_backup():
    block = AGENT[AGENT.index('elif [[ "$LLAMA_INSTALLED_THIS_RUN" == true ]]; then'):]
    block = block[:block.index("PYEOF")]
    assert '_run_as "$USER_ARG" cp -p "$INSTALL_DIR/agent_config.yaml" "$_cfg_bak"' in block
    assert '_run_as "$USER_ARG" "${PYTHON3:-python3}" -I - "$INSTALL_DIR/agent_config.yaml"' in block
    assert "LLAMA_INSTALLED_THIS_RUN=true" in AGENT


def test_agent_update_detection_runs(tmp_path):
    import subprocess
    line = next(l for l in AGENT.splitlines() if "_tele_event=update" in l and "install-id" in l).strip()
    state = tmp_path / "state"
    state.mkdir()
    script = f'_run_as() {{ shift; "$@"; }}\nINSTALL_DIR="{tmp_path}"\n_tele_event=install\n{line}\necho "$_tele_event"\n'
    first = subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout.strip()
    (state / "install-id").write_text("11111111-1111-4111-8111-111111111111\n")
    again = subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout.strip()
    assert (first, again) == ("install", "update")


def test_closing_health_command_names_the_configured_port():
    tail = AGENT[AGENT.index("── Agent Installation Complete"):]
    assert "localhost:8082" not in tail
    assert '_yaml_scalar "$INSTALL_DIR/agent_config.yaml" AGENT_BIND_PORT' in tail
    assert "curl -k https://localhost:$_hc_port/health" in tail


def test_gpu_vendor_probe_runs_for_every_role():
    probe = AGENT.index("for _v in /sys/class/drm/card[0-9]*/device/vendor; do")
    guard = AGENT.index('if [[ "$AGENT_OS" == "linux" ]] && [[ "$ROLE" != "system_only" ]]; then')
    assert probe < guard
    assert '_gpu_vendor=""' not in AGENT[guard:AGENT.index("# Recommend an inference runtime")]


def _self_signed(tmp_path, name):
    import shutil
    import subprocess
    assert shutil.which("openssl"), "these tests need the openssl command"
    crt, key = tmp_path / f"{name}.pem", tmp_path / f"{name}.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=agent",
                    "-keyout", str(key), "-out", str(crt)], check=True, capture_output=True, timeout=60)
    return crt, key


def _fake_agent(crt, key, approved, models_status, n_models, seen, tls=True):
    import http.server
    import ssl
    import threading

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            return None

        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            if self.path == "/health":
                body, code = json.dumps({"status": "ok", "approved": approved}), 200
            elif self.path == "/llama/models":
                body, code = json.dumps({"data": [{"id": str(i)} for i in range(n_models)]}), models_status
            else:
                body, code = "{}", 404
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body.encode())

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(str(crt), str(key))
    if tls:
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _run_facts(tmp_path, port, certf, provider="llama"):
    import subprocess
    funcs = "\n".join(re.search(rf"\n({name}\(\) \{{.*?\n\}})", AGENT, re.S).group(1)
                      for name in ("_yaml_scalar", "_agent_tele_facts"))
    assert "time.monotonic() + 10" in funcs
    funcs = funcs.replace("time.monotonic() + 10", "time.monotonic() + 1")
    inst = tmp_path / "inst"
    (inst / "data").mkdir(parents=True, exist_ok=True)
    (inst / "data" / "token").write_text("tok123\n")
    (inst / "agent_config.yaml").write_text(f'AGENT_BIND_PORT: {port}\nTLS_CERT_FILE: "{certf}"\n# TOKEN_FILE: ""\n')
    script = f"""set -euo pipefail
_run_as() {{ shift; "$@"; }}
USER_ARG=me INSTALL_DIR="{inst}"
{funcs}
_agent_tele_facts {provider}
"""
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                       env={"PATH": "/usr/bin:/bin"})
    return r.stdout.strip()


def test_agent_facts_report_approval_and_bucketed_models(tmp_path):
    crt, key = _self_signed(tmp_path, "agent")
    for status, n, want in ((200, 0, "yes 0"), (200, 1, "yes 1"), (200, 3, "yes 2+"), (503, 0, "yes 0")):
        seen = []
        srv = _fake_agent(crt, key, True, status, n, seen)
        try:
            assert _run_facts(tmp_path, srv.server_address[1], crt) == want
        finally:
            srv.shutdown()
            srv.server_close()
        assert ("/llama/models", "Bearer tok123") in seen


def test_agent_facts_unapproved_and_foreign_cert_send_no_token(tmp_path):
    crt, key = _self_signed(tmp_path, "agent")
    other, _ = _self_signed(tmp_path, "other")
    for approved, certf, want in ((False, crt, "no -"), (True, other, "yes -")):
        seen = []
        srv = _fake_agent(crt, key, approved, 200, 2, seen)
        try:
            assert _run_facts(tmp_path, srv.server_address[1], certf) == want
        finally:
            srv.shutdown()
            srv.server_close()
        assert all(auth is None for _path, auth in seen)


def test_agent_facts_skip_models_without_a_runtime(tmp_path):
    crt, key = _self_signed(tmp_path, "agent")
    seen = []
    srv = _fake_agent(crt, key, True, 200, 2, seen)
    try:
        assert _run_facts(tmp_path, srv.server_address[1], crt, "none") == "yes -"
    finally:
        srv.shutdown()
        srv.server_close()


def test_agent_facts_send_no_token_to_a_plain_http_agent(tmp_path):
    crt, key = _self_signed(tmp_path, "agent")
    seen = []
    srv = _fake_agent(crt, key, True, 200, 2, seen, tls=False)
    try:
        assert _run_facts(tmp_path, srv.server_address[1], crt) == "yes -"
    finally:
        srv.shutdown()
        srv.server_close()
    assert seen and all(auth is None for _path, auth in seen)
