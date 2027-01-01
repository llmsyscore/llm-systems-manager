"""Questions asked first, saved, and written into the settings (#1580)."""
import base64
import getpass
import hashlib
import os
import re
import shutil
import stat
import subprocess
import tomllib
from pathlib import Path

import pytest

from pty_helper import clean, run

INSTALLER = Path(__file__).resolve().parents[1]
REPO = INSTALLER.parents[1]
IP = "192.0.2.10"
TOKEN = "A" * 50
SCOPED = "B" * 86 + "=="
SUDO = """#!/bin/bash
while [[ "$1" == -* ]]; do case "$1" in -u|-g) shift 2 ;; -v) exit 0 ;; --) shift; break ;; *) shift ;; esac; done
exec "$@"
"""


class Box:
    """A temp install folder in which the real scripts run as the current user."""

    def __init__(self, tmp_path, mode):
        self.tmp, self.mode, self.root = tmp_path, mode, tmp_path / "opt"
        self.toml = self.root / "config/llm-systems.toml"
        for d in ("opt/config", "opt/llm-systems-alarm-engine/data", "bin", "tmp"):
            (tmp_path / d).mkdir(parents=True)
        for f in ("llm-systems.toml.example", "unified_config.py.example"):
            shutil.copy(REPO / "config" / f, self.root / "config" / f)
        for name, body in (("sudo", SUDO), ("curl", "#!/bin/bash\nexit 7\n")):
            (tmp_path / "bin" / name).write_text(body)
            (tmp_path / "bin" / name).chmod(0o755)
        self.tokens = tmp_path / "tokens.env"
        self.tokens.write_text("")
        self.answers = tmp_path / "answers"

    def env(self, **extra):
        e = {k: v for k, v in os.environ.items() if not k.startswith("LLMSYS_") and k != "NO_COLOR"}
        user = getpass.getuser()
        e.update(PATH=f"{self.tmp}/bin:{e['PATH']}", TERM="xterm", LANG="C.UTF-8", TMPDIR=str(self.tmp / "tmp"),
                 LLMSYS_INSTALL_DIR=str(self.root), LLMSYS_RUN_USER=user,
                 LLMSYS_RUN_GROUP=subprocess.check_output(["id", "-gn"], text=True).strip(),
                 LLMSYS_PRIMARY_IP=IP, LLMSYS_INSTALL_MODE=str(self.mode),
                 LLMSYS_INFLUXDB_TOKEN_FILE=str(self.tokens), LLMSYS_TELEMETRY="0")
        e.update(extra)
        return e

    def ask(self, answers=(), call="cq_settings", **extra):
        """Asks on a terminal and saves the answers; prompts not listed get a bare Enter."""
        script = (f'set -euo pipefail\n. "{INSTALLER}/lib-common.sh"\n. "{INSTALLER}/config-questions.sh"\n'
                  f'detect_os; detect_sudo; cq_defaults\n{call} {self.mode}\ncq_save "{self.answers}"\n')
        return self._drive(["bash", "-c", script], answers, extra)

    def bootstrap(self, answers=(), script=INSTALLER / "install-config-bootstrap.sh", **extra):
        return self._drive(["bash", str(script)], answers, extra)

    def _drive(self, argv, answers, extra):
        return run(argv, _AnyOrder(answers), env=self.env(**extra), timeout=40)

    def bootstrap_answered(self, **extra):
        """Runs the bootstrap the way install.sh does, with saved answers and no terminal."""
        script = (f'. "{INSTALLER}/lib-common.sh"; ui_init; cp "{self.answers}" "$LLMSYS_UI_DIR/answers"; '
                  f'bash "{INSTALLER}/install-config-bootstrap.sh"; rc=$?; ui_notes; rm -rf "$LLMSYS_UI_DIR"; exit $rc')
        r = subprocess.run(["bash", "-c", script], env=self.env(**extra), capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=40)
        return r.returncode, r.stdout + r.stderr

    def settings(self):
        return tomllib.loads(self.toml.read_text())


class _AnyOrder(list):
    """Answers looked up by prompt text; every other prompt gets Enter."""
    any_order = True


def masked(box):
    return re.sub(r"\b[0-9a-f]{64}\b", "<random>", box.toml.read_text())


@pytest.fixture
def box(tmp_path):
    made = []

    def make(mode):
        d = tmp_path / f"box{len(made)}"
        d.mkdir()
        made.append(Box(d, mode))
        return made[-1]
    return make


@pytest.mark.parametrize("mode", [1, 2, 3, 4])
def test_defaults_match_the_unattended_settings(box, mode):
    a, b = box(mode), box(mode)
    rc, out = a.ask([("AE management_token", "new")] if mode == 3 else [])
    assert rc == 0, out
    rc, out = a.bootstrap_answered()
    assert rc == 0, out
    r = subprocess.run(["bash", str(INSTALLER / "install-config-bootstrap.sh")], env=b.env(), capture_output=True,
                       text=True, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stdout + r.stderr
    assert masked(a) == masked(b)
    assert stat.S_IMODE(a.toml.stat().st_mode) == 0o600


def test_each_manager_and_engine_answer_lands_in_its_setting(box):
    b = box(1)
    rc, out = b.ask([("Address people", "192.0.2.77"), ("Network allowed", "192.0.2.0/25"), ("Admin username", "boss"),
                     ("Admin password", "correct horse"), ("email alerts", "y"), ("Mail server", "mail.example.com"),
                     ("Mail username", "ops@example.com"), ("Mail app password", "abcd efgh"), ("Change ports", "y"),
                     ("Manager listen", "127.0.0.1"), ("Manager port", "5050"), ("Alarm engine listen", "127.0.0.2"),
                     ("Alarm engine port", "8181")])
    assert rc == 0, out
    assert "correct horse" not in out and "abcd efgh" not in out
    assert b.bootstrap_answered()[0] == 0
    c, text = b.settings(), b.toml.read_text()
    assert c["manager"]["host"] == "127.0.0.1" and c["manager"]["port"] == 5050
    assert "192.0.2.0/25" in c["manager"]["security"]["admin_cidrs"]
    assert c["alarm_engine"]["host"] == "127.0.0.2" and c["alarm_engine"]["port"] == 8181
    for v in ("boss", "192.0.2.77", "mail.example.com", "ops@example.com", "abcd efgh"):
        assert v in text, v
    assert "correct horse" not in text


def test_manager_only_answers_land(box):
    b = box(3)
    rc, out = b.ask([("Alarm engine URL", "192.0.2.20"), ("AE ingest_token", TOKEN), ("AE management_token", "C" * 64),
                     ("InfluxDB host", "192.0.2.30:9999")])
    assert rc == 0, out
    assert b.bootstrap_answered()[0] == 0
    c = b.settings()
    assert c["manager"]["alarm_engine_url"] == "http://192.0.2.20:8081"
    assert c["alarm_engine"]["ingest_token"] == TOKEN and c["alarm_engine"]["management_token"] == "C" * 64
    assert c["influxdb"]["host"] == "192.0.2.30" and c["influxdb"]["port"] == 9999


def test_engine_only_manager_url_lands(box):
    b = box(4)
    assert b.ask([("Manager URL", "192.0.2.40")])[0] == 0
    assert b.bootstrap_answered()[0] == 0
    assert b.settings()["alarm_engine"]["manager_url"] == "http://192.0.2.40:5000"


def test_bootstrap_run_by_itself_still_asks(box):
    b = box(1)
    rc, out = b.bootstrap([("Admin username", "solo")])
    assert rc == 0, out
    assert "solo" in b.toml.read_text()


def test_keep_settings_asks_nothing_more_and_leaves_file_unchanged(box):
    b = box(1)
    b.toml.write_text("keep = true\n")
    rc, out = b.ask([("Overwrite its program files", "y"), ("Replace the existing settings", "n")], call="cq_all")
    assert rc == 0, out
    assert "Admin username" not in out
    assert b.bootstrap_answered()[0] == 0
    assert b.toml.read_text() == "keep = true\n" and len(list(b.toml.parent.glob("*.bak*"))) == 0


def test_replaced_settings_are_backed_up(box):
    b = box(1)
    b.toml.write_text("old = true\n")
    assert b.ask([("Overwrite its program files", "y")], call="cq_all")[0] == 0
    assert b.bootstrap_answered()[0] == 0
    assert [p.read_text() for p in b.toml.parent.glob("*.bak*")] == ["old = true\n"]


def test_overwrite_defaults_to_no(box):
    b = box(1)
    rc, out = b.ask(call="cq_all")
    assert rc == 1 and "Aborted by user. Nothing was installed." in out and not b.answers.exists()


def test_password_with_shell_characters_survives(box):
    b, pw = box(1), " $`\"'\\ =#x y"
    assert b.ask([("Admin password", pw)])[0] == 0
    assert b.bootstrap_answered()[0] == 0
    salt, want = re.search(r"scrypt\$([\w+/=]+)\$([\w+/=]+)", b.toml.read_text()).groups()
    got = hashlib.scrypt(pw.encode(), salt=base64.b64decode(salt), n=2**14, r=8, p=1, dklen=32)
    assert got == base64.b64decode(want)


def _call(script, env):
    return subprocess.run(["bash", "-c", f'. "{INSTALLER}/lib-common.sh"; . "{INSTALLER}/config-questions.sh"; {script}'],
                          env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)


@pytest.mark.parametrize("check,value,good", [
    ("_cq_v_password", "", True), ("_cq_v_password", "short", False), ("_cq_v_password", "llmadmin", False),
    ("_cq_v_password", "tab\there", False), ("_cq_v_password", "pässwörd", True),
    ("_cq_v_port", "0", False), ("_cq_v_port", "65536", False), ("_cq_v_port", "x", False), ("_cq_v_port", "443", True),
    ("_cq_v_url", "", False), ("_cq_v_url", "192.0.2.x", False), ("_cq_v_url", "host", True),
    ("_cq_v_host", "a b", False), ("_cq_v_org", "a;b", False), ("_cq_v_choice", "4", False),
    ("_cq_v_influx_token", TOKEN, False), ("_cq_v_influx_token", SCOPED, True), ("_cq_v_influx_token", "", True), ("_cq_v_token", "bad token", False), ("_cq_v_mgmt_token", "", False),
    ("_cq_v_mgmt_token", "NEW", True), ("_cq_v_mgmt_token", "short", False)])
def test_checks(box, check, value, good):
    r = _call(f'{check} "$V"', box(1).env(V=value))
    assert (r.returncode == 0) == good
    assert bool(r.stdout.strip()) == (not good) and "ERROR" not in r.stdout and not r.stderr


def test_answers_file_is_private_and_literal(box, tmp_path):
    b = box(1)
    r = _call(f'cq_defaults; ADMIN_PW=\'$(touch {tmp_path}/pwned)\'; cq_save "{b.answers}"; '
              f'echo "PATH=/evil" >> "{b.answers}"; cq_defaults; cq_load "{b.answers}"; echo "$ADMIN_PW|$PATH"', b.env())
    assert r.stdout.startswith("$(touch ") and "|/evil" not in r.stdout
    assert not (tmp_path / "pwned").exists() and "unexpected line" in r.stderr
    assert stat.S_IMODE(b.answers.stat().st_mode) == 0o600
    r = _call(f'cq_defaults; SMTP_PASS=$\'a\\nb\'; cq_save "{b.answers}"', b.env())
    assert r.returncode == 1 and "line break: SMTP_PASS" in r.stderr


def test_answers_are_not_on_any_command_line(box):
    b = box(1)
    spy = b.tmp / "argv"
    for tool in ("python3", "sed", "chown", "chmod", "cp", "install", "rm", "openssl"):
        real = shutil.which(tool)
        (b.tmp / "bin" / tool).write_text(f'#!/bin/bash\nprintf "%s\\n" "$*" >> "{spy}"\nexec {real} "$@"\n')
        (b.tmp / "bin" / tool).chmod(0o755)
    assert b.ask([("Admin password", "sup3rsecret"), ("email alerts", "y"), ("Mail app password", "mailsecret")])[0] == 0
    assert b.bootstrap_answered()[0] == 0
    assert spy.read_text() and "sup3rsecret" not in spy.read_text() and "mailsecret" not in spy.read_text()


def test_mode3_management_token_cannot_be_skipped(box):
    b = box(3)
    rc, out = b.ask([("AE management_token", ""), ("AE management_token", "new")])
    assert rc == 0 and "required on a split install" in out
    assert re.search(r"^MGR_MGMT_TOKEN_PASTE=[0-9a-f]{64}$", b.answers.read_text(), re.M)
    assert "MGMT_GENERATED=1" in b.answers.read_text()


def test_mode3_enter_keeps_the_previous_management_token(box):
    b = box(3)
    b.toml.write_text('[alarm_engine]\nmanagement_token = "' + "D" * 64 + '"\n')
    rc, out = b.ask([("Overwrite its program files", "y")], call="cq_all")
    assert rc == 0 and "Enter keeps the current value" in out
    assert "MGR_MGMT_TOKEN_PASTE=" + "D" * 64 in b.answers.read_text()


def test_remote_influx_is_written_for_the_bootstrap(box):
    b = box(4)
    rc, out = b.ask([("Choice [1-3]", "9"), ("Choice [1-3]", "1"), ("Host or IP", "bad host"), ("Host or IP", "192.0.2.50"),
                     ("Operator (admin) token", ""), ("Metrics bucket scoped token", "nope"),
                     ("Metrics bucket scoped token", SCOPED)], call="cq_influx")
    assert rc == 0, out
    assert "Enter 1, 2 or 3." in out and "disallowed characters" in out
    script = (f'. "{INSTALLER}/lib-common.sh"; ui_init; cp "{b.answers}" "$LLMSYS_UI_DIR/answers"; '
              f'bash "{INSTALLER}/resolve-influxdb.sh"; rc=$?; rm -rf "$LLMSYS_UI_DIR"; exit $rc')
    r = subprocess.run(["bash", "-c", script], env=b.env(), capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stderr
    assert "INFLUX_HOST=http://192.0.2.50:8086" in b.tokens.read_text() and SCOPED in b.tokens.read_text()


def test_saved_token_file_does_not_hide_the_token_questions(box):
    """install.sh hands the sub-scripts a new token file, so an old one can't stand in for the answers."""
    b = box(4)
    (b.tmp / "bin/curl").write_text("#!/bin/bash\necho -n 200\n")
    b.root.joinpath("data").mkdir()
    b.tokens.write_text("INFLUX_METRICS_TOKEN=old\n")
    rc, out = b.ask([("Overwrite its program files", "y"), ("Metrics bucket scoped token", SCOPED)], call="cq_all")
    assert rc == 0, out
    assert "CQ_INFLUX=local-existing" in b.answers.read_text() and f"CQ_INFLUX_METRICS={SCOPED}" in b.answers.read_text()


def test_influx_without_tokens_goes_back_to_the_choice(box):
    b = box(4)
    rc, out = b.ask([("Choice [1-3]", "1"), ("Host or IP", "192.0.2.50"), ("Choice [1-3]", "3")], call="cq_influx")
    assert rc == 0 and clean(out).count("Where is InfluxDB?") == 2
    assert "CQ_INFLUX=skip" in b.answers.read_text()


def test_declining_the_last_question_installs_nothing(box):
    b = box(1)
    rc, out = b.ask([("Overwrite its program files", "y"), ("Ready to install", "n")], call="cq_all")
    assert rc == 0 and "The install did not start." in clean(out) and not b.answers.exists()


def test_start_answer_is_saved(box):
    b = box(1)
    assert b.ask([("Overwrite its program files", "y"), ("Start everything", "n")], call="cq_all")[0] == 0
    assert "CQ_START=0" in b.answers.read_text()


def test_unattended_path_still_reads_llmsys_cfg(box):
    b = box(1)
    r = subprocess.run(["bash", str(INSTALLER / "install-config-bootstrap.sh")],
                       env=b.env(LLMSYS_CFG_ADMIN_USER="cfguser", LLMSYS_CFG_SMTP_SERVER="cfg.example.com"),
                       capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stderr
    assert "cfguser" in b.toml.read_text()
    assert b.settings()["notifications"]["smtp"]["server"] == "cfg.example.com"
