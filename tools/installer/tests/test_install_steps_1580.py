"""install.sh from menu to summary, with stand-in sub-installers (#1580)."""
import getpass
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from pty_helper import clean, run
from test_config_questions_1580 import IP, SUDO, _AnyOrder
from test_install_sh_flags import _prereqs_present

INSTALLER = Path(__file__).resolve().parents[1]
REPO = INSTALLER.parents[1]
SECRET = "S3CRET-" + "x" * 30
pytestmark = pytest.mark.skipif(not _prereqs_present(), reason="installer prereqs missing on this host")

SUB = """#!/usr/bin/env bash
set -euo pipefail
. "$(dirname "$0")/lib-common.sh"
banner "{name} — packages"
echo "NOISE-{name}"
echo "{name}" >> "$FAKE/order"
[[ ! -e "$FAKE/fail-{name}" ]] || die "{name} broke"
[[ ! -e "$FAKE/warn-{name}" ]] || warn "{name} needs a look"
{extra}
"""
TITLES = {1: ["Account and files", "InfluxDB", "Alarm engine", "Manager", "Settings and certificates", "Start services",
              "Agent on this machine", "Final check"],
          2: ["Account and files", "Alarm engine", "Manager", "InfluxDB", "Settings and certificates", "Start services",
              "Agent on this machine", "Final check"],
          3: ["Account and files", "Manager", "Settings", "Start services", "Agent on this machine", "Final check"],
          4: ["Account and files", "Alarm engine", "InfluxDB", "Settings", "Start services", "Agent on this machine",
              "Final check"],
          6: ["Account", "InfluxDB", "Agent on this machine", "Final check"]}


class Host:
    def __init__(self, tmp):
        self.tmp, self.src, self.root, self.log = tmp, tmp / "src", tmp / "opt", tmp / "install.log"
        inst = self.src / "tools/installer"
        inst.mkdir(parents=True)
        for d in ("bin", "tmp", "src/config", "src/agent/install", "src/llm-systems-manager/backend",
                  "src/llm-systems-alarm-engine"):
            (tmp / d).mkdir(parents=True, exist_ok=True)
        for f in ("install.sh", "lib-common.sh", "config-questions.sh", "removed-paths.manifest", "toml_reconcile.py"):
            shutil.copy(INSTALLER / f, inst / f)
        with (inst / "lib-common.sh").open("a") as fh:
            fh.write('_tcp_open() { [[ ! -e "$FAKE/down" ]]; }\nprobe_url() { case "$1" in *8086*) echo 000 ;; *) echo 200 ;; esac; }\nsleep() { [[ "$1" != 0.* ]] || command sleep "$1"; }\n')
        shutil.copy(REPO / "config/llm-systems.toml.example", self.src / "config")
        extras = {"influxdb": f'echo "{SECRET}" > "${{LLMSYS_INFLUXDB_TOKEN_FILE}}"\n'
                              f'[[ "$LLMSYS_INSTALL_MODE" != 6 ]] || echo "token = {SECRET}" | ui_note "Copy these"',
                  "config-bootstrap": f'echo "token = {SECRET}" | ui_note "Engine tokens"\n'
                                      '[[ -z "$LLMSYS_UI_DIR" || ! -f "$LLMSYS_UI_DIR/answers" ]] '
                                      '|| cp "$LLMSYS_UI_DIR/answers" "$FAKE/answers"\n'
                                      'mkdir -p "$LLMSYS_INSTALL_DIR/config"; echo "x = 1" > "$LLMSYS_INSTALL_DIR/config/llm-systems.toml"'}
        for name in ("influxdb", "alarm-engine", "manager", "config-bootstrap"):
            self._script(inst / f"install-{name}.sh", SUB.format(name=name, extra=extras.get(name, "")))
        self._script(inst / "resolve-influxdb.sh", SUB.format(name="resolve", extra=""))
        self._script(self.src / "agent/install/install.sh", '#!/usr/bin/env bash\necho "AGENT-OUTPUT $*"\necho agent >> "$FAKE/order"\n'
                     '[[ ! -e "$FAKE/fail-agent" ]]\n')
        self._script(tmp / "bin/sudo", SUDO)
        self._script(tmp / "bin/systemctl", '#!/bin/bash\necho "$*" >> "$FAKE/systemctl"\n[[ ! -e "$FAKE/down" ]]\n')
        self._script(tmp / "bin/journalctl", '#!/bin/bash\necho "JOURNAL $*"\n')

    @staticmethod
    def _script(path, text):
        path.write_text(text)
        path.chmod(0o755)

    def env(self, **extra):
        e = {k: v for k, v in os.environ.items() if not k.startswith("LLMSYS_") and k not in ("NO_COLOR", "CI")}
        e.update(PATH=f"{self.tmp}/bin:{e['PATH']}", TERM="xterm", LANG="C.UTF-8", TMPDIR=str(self.tmp / "tmp"),
                 FAKE=str(self.tmp), LLMSYS_INSTALL_DIR=str(self.root), LLMSYS_AGENT_DIR=str(self.tmp / "agent-dir"), LLMSYS_AGENT_UNIT=str(self.tmp / "agent.service"),
                 LLMSYS_PRIMARY_IP=IP, LLMSYS_INSTALL_LOG=str(self.log), LLMSYS_TELEMETRY="0",
                 LLMSYS_CLONE_TMP=str(self.tmp / "staging"))
        e.update(extra)
        return e

    def argv(self, mode, *args):
        return ["bash", str(self.src / "tools/installer/install.sh"), "--source", "local", "--user", getpass.getuser(),
                "--mode", str(mode), *args]

    def live(self, mode, *answers, args=(), timeout=50, **env):
        rc, out = run(self.argv(mode, *args), _AnyOrder(answers), env=self.env(**env), timeout=timeout)
        return rc, clean(out)

    def plain(self, mode, *args, **env):
        r = subprocess.run(self.argv(mode, *args), env=self.env(**env), capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=50)
        return r.returncode, r.stdout + r.stderr


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


SPLIT = {2: [("Choice [1-3]", "2")], 3: [("AE management_token", "new")], 4: [("Choice [1-3]", "3")],
         6: [("Manager URL", "192.0.2.5")]}


def done_lines(out):
    return re.findall(r"✓  (\d+)/(\d+)  (.+?)  +\d", out)


@pytest.mark.parametrize("mode", [1, 2, 3, 4, 6])
def test_steps_shown_match_steps_run(host, mode):
    rc, out = host.live(mode, *SPLIT.get(mode, []))
    assert rc == 0, out
    got = done_lines(out)
    assert [t for _, _, t in got] == TITLES[mode]
    assert [n for n, _, _ in got] == [str(i + 1) for i in range(len(got))] and {t for _, t, _ in got} == {str(len(got))}
    assert "NOISE" not in out and "NOISE" in host.log.read_text()
    assert "AGENT-OUTPUT" in out
    assert not [p.name for p in (host.tmp / "tmp").iterdir() if p.name.startswith("llmsys-")]


@pytest.mark.parametrize("mode", [1, 2, 3, 4, 6])
def test_no_secret_in_the_log(host, mode):
    rc, out = host.live(mode, *SPLIT.get(mode, []))
    assert rc == 0 and SECRET in out
    assert SECRET not in host.log.read_text() and stat.S_IMODE(host.log.stat().st_mode) == 0o600


def test_all_questions_come_before_step_one(host):
    rc, out = host.live(1)
    questions = [m.start() for m in re.finditer(r"^  \? ", out, re.M)]
    assert rc == 0 and len(questions) >= 6 and max(questions) < out.index("1/8  Account and files")


def test_summary(host):
    (host.tmp / "warn-manager").touch()
    rc, out = host.live(1)
    tail = out[out.index("Installation complete"):]
    for want in ("Manager        running", "Alarm engine   running", "InfluxDB       running", "Agent          waiting for your approval",
                 "Needs attention", "! manager needs a look", f"http://{IP}:5000/", "Approve this machine", "Add more machines",
                 "Settings   ", f"Full log   {host.log}"):
        assert want in tail, want
    assert rc == 0 and tail.index("Needs attention") < tail.index("Next steps")


@pytest.mark.parametrize("mode", [1, 2, 3, 4, 6])
def test_next_steps_are_numbered_in_order(host, mode):
    rc, out = host.live(mode, *SPLIT.get(mode, []))
    tail = out[out.index("Next steps"):]
    nums = [int(n) for n in re.findall(r"^  (\d)\. ", tail, re.M)]
    assert rc == 0 and nums == list(range(1, len(nums) + 1)) and nums


def test_start_answer_is_honoured(host):
    rc, out = host.live(1, ("Start everything", "n"))
    calls = (host.tmp / "systemctl").read_text()
    assert rc == 0, out
    assert "start llm-systems-manager" not in calls
    assert "Services (left stopped)" in out and "Agent on this machine" not in out and "AGENT-OUTPUT" not in out
    assert "Manager        stopped" in out and "1. Start the services" in out


def test_started_by_default(host):
    assert host.live(1)[0] == 0
    calls = (host.tmp / "systemctl").read_text()
    assert "start llm-systems-manager" in calls and "start llm-systems-alarm-engine" in calls


def test_agent_answer_is_honoured(host):
    rc, out = host.live(3, *SPLIT[3], ("Install agent now", "n"))
    assert rc == 0 and "AGENT-OUTPUT" not in out and "Approve this machine" not in out


@pytest.mark.parametrize("mode", [1, 3])
def test_failed_agent_is_marked_and_the_rest_goes_on(host, mode):
    (host.tmp / "fail-agent").touch()
    rc, out = host.live(mode, *SPLIT.get(mode, []))
    assert rc == 0 and re.search(r"✗  \d/\d  Agent on this machine", out) and "The agent was not installed." in out
    assert "waiting for your approval" not in out and "Installation complete" in out


def test_reinstalled_agent_is_not_called_unapproved(host):
    (host.tmp / "agent-dir").mkdir()
    rc, out = host.live(1)
    assert rc == 0 and "Agent          installed" in out and "if it isn't yet" in out


def test_no_agent_offer_when_one_is_installed(host):
    (host.tmp / "agent.service").touch()
    rc, out = host.live(3, *SPLIT[3])
    assert rc == 0 and "Install agent now" not in out and "Agent on this machine" not in out


def test_agent_gets_the_address_given(host):
    rc, out = host.live(6, ("Manager URL", "192.0.2.5"))
    assert rc == 0 and "--manager-url http://192.0.2.5:5000" in out and "--role system_only" in out


@pytest.mark.parametrize("how", ["live", "plain"])
def test_failed_step_keeps_exit_code_and_shows_tokens_already_made(host, how):
    (host.tmp / "fail-alarm-engine").touch()
    if how == "live":
        rc, out = host.live(4, *SPLIT[4])
        assert "✗  2/7  Alarm engine" in out
    else:
        rc, out = host.plain(4)
        assert "Alarm engine ... failed" in out
    assert rc == 1 and "alarm-engine broke" in out and "Full log" in out and "Installation complete" not in out
    assert (host.tmp / "order").read_text().split() == ["alarm-engine"]
    (host.tmp / "fail-alarm-engine").unlink()
    (host.tmp / "down").touch()
    shutil.rmtree(host.root)
    rc, out = host.live(4, *SPLIT[4])
    assert rc == 1 and SECRET in out and "are not answering" in out and "JOURNAL" in out


def test_failure_report_names_the_stage(host):
    (host.tmp / "fail-manager").touch()
    lib = host.src / "tools/installer/lib-common.sh"
    lib.write_text(lib.read_text() + 'telemetry_pick_root() { echo /x; }\n'
                   'telemetry_report_as_user() { echo "$*" >> "$FAKE/report"; }\n')
    (host.root / "data").mkdir(parents=True)
    rc, out = host.live(1, ("Overwrite its program files", "y"), LLMSYS_TELEMETRY="1")
    assert rc == 1 and " failed:Mode_1_" in (host.tmp / "report").read_text()


def test_plain_run(host):
    (host.tmp / "warn-manager").touch()
    rc, out = host.plain(1)
    assert rc == 0, out
    assert re.search(r"^\[2/8\] InfluxDB \.\.\. ok \(\d+s\)$", out, re.M) and "NOISE" not in out and "\x1b" not in out
    assert "OK    Installation complete" in out and "WARN  manager needs a look" in out
    assert not (host.tmp / "answers").exists()


def test_verbose_run_shows_everything(host):
    for rc, out in (host.plain(1, "--verbose"), host.live(1, ("Overwrite its program files", "y"), args=["--verbose"])):
        assert rc == 0 and "NOISE-influxdb" in out and "[2/8] InfluxDB" in out and "Installation complete" in out


def test_ctrl_c_during_a_step(host):
    sub = host.src / "tools/installer/install-manager.sh"
    sub.write_text(sub.read_text() + "command sleep 30\n")
    rc, out = run(host.argv(1), _AnyOrder([]), env=host.env(), timeout=40, interrupt_at="4/8  Manager  packages")
    assert rc == 130 and "Cancelled during: Manager" in clean(out)
    assert "NOISE-manager" in host.log.read_text()
    left = subprocess.run(["pgrep", "-af", str(host.tmp)], capture_output=True, text=True).stdout
    assert not left and not [p for p in (host.tmp / "tmp").iterdir() if p.name.startswith("llmsys-ui")]


def test_old_library_streams_and_keeps_its_questions(host):
    """v3.6.0 scripts print and ask their own way; nothing may hide that."""
    inst = host.src / "tools/installer"
    lib = (inst / "lib-common.sh").read_text()
    a, b = lib.index("# >>> llmsys ui block"), lib.index("# <<< llmsys ui block")
    old = ("log() { printf '[INFO]  %s\\n' \"$*\"; }\nok() { printf '[ OK ]  %s\\n' \"$*\"; }\n"
           "LLMSYS_WARN_COUNT=0\nwarn() { LLMSYS_WARN_COUNT=$((LLMSYS_WARN_COUNT+1)); printf '[WARN]  %s\\n' \"$*\" >&2; }\n"
           "err() { printf '[ERR ]  %s\\n' \"$*\" >&2; }\ndie() { err \"$*\"; exit 1; }\n"
           "banner() { LLMSYS_STAGE=\"$*\"; printf '\\n── %s\\n' \"$1\"; }\n")
    (inst / "lib-common.sh").write_text(lib[:a] + old + lib[b:])
    (inst / "config-questions.sh").unlink()
    for f in inst.glob("install-*.sh"):
        f.write_text(re.sub(r".*ui_note.*\n", "", f.read_text()))
    cb = inst / "install-config-bootstrap.sh"
    cb.write_text(cb.read_text() + 'read -rp "  Manager port [5000]: " p; echo "PORT=$p"\n')
    rc, out = run(host.argv(1), [("Manager port [5000]: ", "5055"), ("Start them now? (Y/n): ", ""),
                                 ("Start the agent now? (Y/n): ", "")], env=host.env(), timeout=50)
    assert rc == 0, out
    assert "PORT=5055" in out and "NOISE-manager" in out and "Installation complete" in out
    assert "command not found" not in out


def _old_release(host):
    """The v3.6.0 library with the stand-in sub-scripts; skipped where the tag isn't fetched."""
    r = subprocess.run(["git", "-C", str(REPO), "show", "v3.6.0:tools/installer/lib-common.sh"], capture_output=True, text=True)
    if r.returncode:
        pytest.skip("v3.6.0 is not in this checkout")
    inst = host.src / "tools/installer"
    tail = (inst / "lib-common.sh").read_text().split("\n_tcp_open() {", 1)[1]
    (inst / "lib-common.sh").write_text(r.stdout + "\n_tcp_open() {" + tail)
    (inst / "config-questions.sh").unlink()
    for f in inst.glob("install-*.sh"):
        f.write_text(re.sub(r".*ui_note.*\n", "", f.read_text()))
    (inst / "install-manager.sh").write_text((inst / "install-manager.sh").read_text() + 'warn "old warning"\n')
    return inst


def test_v360_library_on_a_terminal(host):
    _old_release(host)
    host.root.mkdir()
    rc, out = run(host.argv(1), [("config backed up)? [y/N] ", "y"), ("Start them now? (Y/n): ", ""),
                                 ("Start the agent now? (Y/n): ", "")], env=host.env(), timeout=50)
    assert rc == 0, out
    assert re.search(r"\d more warning\(s\) are further up", out)
    assert "[WARN]  old warning" in clean(out) and "Installation complete" in out and "command not found" not in out


def test_v360_library_counts_only_unlisted_warnings(host):
    _old_release(host)
    rc, out = host.plain(1, LLMSYS_PRIMARY_IP=IP, LLMSYS_SOURCE="local")
    listed = out[out.index("Needs attention"):out.index("Next steps")] if "Needs attention" in out else ""
    assert rc == 0 and "worth a look" not in out and listed.count("further up") <= 1


def test_v360_library_declining_the_start_is_not_an_agent_failure(host):
    _old_release(host)
    rc, out = run(host.argv(1), [("Start them now? (Y/n): ", "n")], env=host.env(), timeout=50)
    assert rc == 0, out
    assert "The agent was not installed. Its output is above." not in out and "Skipping agent install" in out


def test_sudo_that_always_asks_shows_full_output(host):
    """The live line would wipe a password prompt, so such a run is verbose."""
    sudo = host.tmp / "bin/sudo"
    sudo.write_text(SUDO.replace("#!/bin/bash\n", '#!/bin/bash\n[[ "$1 $2" != "-n true" ]] || exit 1\n'))
    if os.geteuid() == 0:
        pytest.skip("root needs no sudo")
    rc, out = host.live(1)
    assert rc == 0 and "NOISE-influxdb" in out and "Admin username" in out


def test_answers_are_gone_after_the_settings_step(host):
    sub = host.src / "agent/install/install.sh"
    sub.write_text(sub.read_text() + 'ls "$LLMSYS_UI_DIR" > "$FAKE/ui-files"\n')
    assert host.live(1)[0] == 0
    assert "answers" not in (host.tmp / "ui-files").read_text().split()


def test_apt_asks_nothing_inside_a_step(tmp_path):
    lib = INSTALLER / "lib-common.sh"
    script = (f'. "{lib}"; SUDO=""; apt_lock_notice() {{ :; }}; '
              'apt-get() { echo "$* F=${DEBIAN_FRONTEND:-}"; }; env() { while [[ "$1" == *=* ]]; do local "${1?}"; export "${1%%=*}"; shift; done; "$@"; }; '
              'LLMSYS_UI_CAPTURE=1; apt_get install x; LLMSYS_UI_CAPTURE=""; apt_get install x')
    env = {k: v for k, v in os.environ.items() if k != "DEBIAN_FRONTEND"}
    out = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True).stdout.splitlines()
    assert "--force-confold" in out[0] and "F=noninteractive" in out[0]
    assert "force-conf" not in out[1] and out[1].endswith("F=")


def test_no_bare_read_prompt_outside_the_block():
    for f in INSTALLER.glob("*.sh"):
        if f.name in ("update.sh", "uninstall.sh") or f.name.startswith(("ci-", "brew-")):
            continue
        bad = [ln for ln in f.read_text().splitlines() if re.search(r"\bread(\s+-\w+)*\s+-[a-z]*p\b", ln)]
        assert not bad, (f.name, bad)


def test_root_only_files_are_read_with_sudo():
    """A reinstall by an account with sudo must be able to reuse the saved InfluxDB token."""
    for f in INSTALLER.glob("*.sh"):
        bad = [ln for ln in f.read_text().splitlines() if re.search(r"(?<!<)<\s*/root/", ln)]
        assert not bad, (f.name, bad)


@pytest.mark.parametrize("name,var", [("install-alarm-engine.sh", "AE_DIR"), ("install-manager.sh", "MGR_DIR")])
def test_half_made_venv_is_completed(tmp_path, name, var):
    """A run stopped while the venv was being made must not block the next one."""
    text = (INSTALLER / name).read_text()
    i = text.index(f'if [[ ! -x "${var}/venv/bin/python3"')
    block = text[i:text.index("\nfi\n", i) + 4]
    (tmp_path / "venv/bin").mkdir(parents=True)
    (tmp_path / "venv/bin/python3").symlink_to(shutil.which("python3"))
    script = f'log() {{ :; }}; as_run_user() {{ echo "RUN $*"; }}; {var}="{tmp_path}"; {block}'
    out = subprocess.run(["bash", "-euc", script], capture_output=True, text=True).stdout
    assert "RUN python3 -m venv" in out
    (tmp_path / "venv/bin/pip").symlink_to(shutil.which("true"))
    assert "RUN" not in subprocess.run(["bash", "-euc", script], capture_output=True, text=True).stdout
