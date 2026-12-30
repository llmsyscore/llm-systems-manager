# agent/tests/test_install_llama_rights.py
"""install.sh: the llama service the sudo rules name, and an update whose root steps use the installer's own copies."""
from __future__ import annotations

import getpass
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

AGENT_DIR = Path(__file__).resolve().parents[1]
INSTALL_SH = AGENT_DIR / "install" / "install.sh"
SUDOERS = AGENT_DIR / "install" / "llm-systems-agent.sudoers.tmpl"
FUNCS = ("_yaml_scalar", "_printable", "_saved_vllm", "_resolved_llama_unit", "_granted_llama_unit", "_choose_llama_rights")
ROOT_UPDATE = "bash <(curl -fsSL https://get.llmsysmanager.com/install.sh) --mode 5 -- --update"


def _func(name: str) -> str:
    m = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", INSTALL_SH.read_text(), re.S | re.M)
    assert m, f"{name} not found in install.sh"
    return m.group(0)


def _bash(script: str, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", "set -euo pipefail\n" + script], capture_output=True, text=True, timeout=60, **kw)


# ---- which service ----

def _rights(tmp_path: Path, said: str, name: str = "", granted: str = "", flag: str = "", sudo: str = "") -> tuple:
    """(service the rules name, services asked about, messages). With sudo, only that command can read the config."""
    rules, asked = tmp_path / "rules", tmp_path / "asked"
    (tmp_path / "agent_config.yaml").write_text(f'LLAMA_SYSTEMD_UNIT: "{name}"\n' if name else "AGENT_ROLE: auto\n")
    if sudo:
        (tmp_path / "agent_config.yaml").chmod(0)
    if granted:
        rules.write_text(SUDOERS.read_text().replace("${LLAMA_UNIT}", granted))
    r = _bash("".join(_func(f) for f in FUNCS).replace("/etc/sudoers.d/llm-systems-agent", str(rules))
              + f"SUDO='{sudo}' INSTALL_DIR='{tmp_path}' LLAMA_SYSTEMD_UNIT_OVERRIDE='{flag}'\n"
              + f'_warn() {{ echo "warn: $*"; }}\n_runs_llama() {{ echo "$1" >> "{asked}"; printf {said}; }}\n'
              + f'asroot() {{ ( chmod 600 "{tmp_path}/agent_config.yaml"; trap \'chmod 0 "{tmp_path}/agent_config.yaml"\' EXIT; "$@" ); }}\n'
              + '_choose_llama_rights\necho "UNIT=$LLAMA_RIGHTS_UNIT"\n')
    assert r.returncode == 0 and r.stderr == "", r.stderr
    said_text, unit = r.stdout.rsplit("UNIT=", 1)
    return unit.strip(), asked.read_text().split() if asked.exists() else [], said_text


@pytest.mark.parametrize("flag", [False, True])
@pytest.mark.parametrize("said,granted,want", [
    ("yes", "", "mine.service"), ("yes", "old.service", "mine.service"),
    ("no", "", "llama_server.service"), ("no", "mine.service", "llama_server.service"),
    ("no", "old.service", "llama_server.service"),
    ("missing", "", "llama_server.service"), ("missing", "mine.service", "llama_server.service"),
    ("unknown", "", "llama_server.service"), ("unknown", "mine.service", "mine.service"),
    ("unknown", "old.service", "old.service"), ("unknown", "llm-systems-agent.service", "llama_server.service")])
def test_a_named_service_must_run_llama_server(tmp_path, said, granted, want, flag):
    unit, asked, text = _rights(tmp_path, said, "" if flag else "mine.service", granted, "mine.service" if flag else "")
    assert (unit, asked) == (want, ["mine.service"])
    assert text.count("warn: ") == (said != "yes")
    if said in ("no", "missing"):
        assert "service mine.service" in text and ROOT_UPDATE in text
    assert ("start command" in text) == (said == "no") and ("After you add it" in text) == (said == "missing")
    assert ("stays as it was" in text) == (said == "unknown")


@pytest.mark.skipif(os.geteuid() == 0, reason="needs a user other than root")
def test_a_config_only_sudo_can_read_still_names_the_service(tmp_path):
    assert _rights(tmp_path, "yes", "mine.service", "mine.service", sudo="asroot") == ("mine.service", ["mine.service"], "")
    (tmp_path / "agent_config.yaml").chmod(0o600)
    unit, _, text = _rights(tmp_path, "no", "llama", sudo="asroot")
    assert unit == "llama_server.service" and "'llama' is not a full service name" in text


def test_the_projects_own_service_is_not_asked_about(tmp_path):
    for name in ("", "llama_server.service"):
        assert _rights(tmp_path, "no", name, "old.service") == ("llama_server.service", [], "")


def test_a_name_that_is_no_service_name_is_named_in_the_warning(tmp_path):
    unit, asked, text = _rights(tmp_path, "yes", "llama-server")
    assert (unit, asked) == ("llama_server.service", [])
    assert text.count("warn: ") == 1 and "'llama-server' is not a full service name" in text


@pytest.mark.parametrize("fake,want", [
    ("print('yes')", "yes"), ("print('no')", "no"), ("print('missing')", "missing"), ("print('unknown')", "unknown"),
    ("import nope", "unknown"), ("print('yes'); raise SystemExit(3)", "unknown"), ("import time; time.sleep(60)", "unknown")])
def test_runs_llama_answer(tmp_path, fake, want):
    (tmp_path / "detect_vllm.py").write_text(fake + "\n")
    r = _bash(f"SUDO='' INSTALLER_DIR='{tmp_path}'\n" 'timeout() { command timeout -k 1 2 "${@:4}"; }\n'
              + _func("_runs_llama") + "_runs_llama x.service")
    assert r.stdout == want


def test_runs_llama_asks_the_running_installers_detector_as_root():
    r = _bash("SUDO=asroot INSTALLER_DIR=/mine\nasroot() { echo \"$*\" >&3; }\n" + _func("_runs_llama")
              + "{ _runs_llama x.service >/dev/null; } 3>&1")
    assert r.stdout == "timeout -k 5 30 python3 -I -B /mine/detect_vllm.py --runs-llama x.service\n"


# ---- a whole update ----

SYSTEMCTL = """#!/bin/bash
[[ -e "$FAKE/silent" ]] && exit 1
case "$*" in
  "show mine.service "*)
    printf 'LoadState=loaded\\nUser=\\nExecStart={ path=%s ; argv[]=%s -m x ; ignore_errors=no ; }\\n' "$(<"$FAKE/exec")" "$(<"$FAKE/exec")" ;;
  "show gone.service "*) echo LoadState=not-found ;;
  "show -p MainPID -- mine.service") echo MainPID=0 ;;
esac
"""
# Runs a command the way sudo would, without the ownership change; every one is written down.
SUDO = """#!/bin/bash
[[ "$1" == -v ]] && exit 0
printf '%s\\n' "$*" >> "$FAKE/root"
args=()
while (( $# )); do case "$1 ${2:-}" in "-o root"|"-g root") shift 2 ;; *) args+=("$1"); shift ;; esac; done
[[ ! -e "$FAKE/closed" ]] || { chmod 700 "$(<"$FAKE/closed")"; trap 'chmod 0 "$(<"$FAKE/closed")"' EXIT; }
"${args[@]}"
"""


class Host:
    """An installed agent with a staged src/ tree, and the installer that updates it."""

    def __init__(self, tmp_path: Path):
        self.fake, self.inst = tmp_path / "fake", tmp_path / "opt" / "llm-systems-agent"
        self.sd, self.sudoers = tmp_path / "sd", tmp_path / "sudoers"
        self.sbin, self.own = tmp_path / "sbin", tmp_path / "installer" / "agent"
        for d in (self.fake, self.inst / "venv" / "bin", self.inst / "data", self.sd, self.sudoers, self.sbin):
            d.mkdir(parents=True)
        for name, text in (("systemctl", SYSTEMCTL), ("sudo", SUDO), ("visudo", "#!/bin/sh\nexit 0\n")):
            (self.fake / name).write_text(text)
            (self.fake / name).chmod(0o755)
        pip = self.inst / "venv" / "bin" / "pip"
        pip.write_text(f'#!/bin/sh\necho "$*" >> "{self.fake}/pip"\n')
        pip.chmod(0o755)
        (self.fake / "exec").write_text("/usr/bin/llama-server")
        self.staged = self.inst / "src" / "agent"
        for tree in (self.own, self.staged):
            shutil.copytree(AGENT_DIR, tree, ignore=shutil.ignore_patterns(
                "venv", "tests", "data", "logs", "state", "src", "__pycache__", "agent_config.yaml", "*.bak*"))
            sh = tree / "install" / "install.sh"
            sh.write_text(sh.read_text().replace("/etc/systemd/system", str(self.sd)).replace(
                "/etc/sudoers.d/llm-systems-agent", str(self.sudoers / "llm-systems-agent")).replace(
                "/usr/local/sbin", str(self.sbin)))
        (self.inst / "agent_config.yaml").write_text("AGENT_ROLE: auto\nVLLM_AUTODETECT: false\n")
        (self.sd / "llm-systems-agent.service").write_text(f"[Service]\nUser={getpass.getuser()}\n")
        self.grant("llama_server.service")

    def grant(self, unit: str) -> None:
        (self.sudoers / "llm-systems-agent").write_text(SUDOERS.read_text().replace("${LLAMA_UNIT}", unit))

    def close_rules(self) -> None:
        """Only sudo can look into the rules folder from now on."""
        (self.fake / "closed").write_text(str(self.sudoers))
        self.sudoers.chmod(0)

    def configure(self, line: str) -> None:
        with (self.inst / "agent_config.yaml").open("a") as fh:
            fh.write(line + "\n")

    def update(self, *args: str, tree: "Path | None" = None) -> subprocess.CompletedProcess:
        env = dict(os.environ, FAKE=str(self.fake), PATH=f"{self.fake}:{os.environ['PATH']}",
                   LLMSYS_IGNORE_NATIVE_PACKAGE="1", LLMSYS_TELEMETRY="0")
        return subprocess.run(["bash", str((tree or self.own) / "install" / "install.sh"), "--update", "--no-pull",
                               "--install-dir", str(self.inst), *args], capture_output=True, text=True, env=env,
                              cwd=self.inst, stdin=subprocess.DEVNULL, timeout=120)

    def rules(self) -> str:
        self.sudoers.chmod(0o700)
        return (self.sudoers / "llm-systems-agent").read_text()

    def root_commands(self) -> list:
        f = self.fake / "root"
        return f.read_text().splitlines() if f.exists() else []


@pytest.fixture
def host(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("needs a user other than root")
    h = Host(tmp_path)
    yield h
    h.sudoers.chmod(0o700)


def test_update_uses_the_installers_own_copies_for_root_steps(host):
    ran = host.fake / "ran"
    code = f"open({str(ran)!r}, 'a').write(__name__)\n"
    future = "from __future__ import annotations\n"
    for name in ("detect_llama.py", "detect_lms.py", "detect_vllm.py", "merge_perf_unit.py"):
        f = host.staged / "install" / name
        assert future in f.read_text()
        f.write_text(f.read_text().replace(future, future + code, 1))
    for f in host.staged.glob("install/*.tmpl"):
        f.write_text(f.read_text() + "# CHANGED\n")
    for f in host.staged.glob("install/examples/*.service"):
        f.write_text(f.read_text() + "\n# CHANGED\n")
    (host.staged / "install" / "removed-paths.manifest").write_text("file|1|keep.txt\n")
    (host.own / "install" / "removed-paths.manifest").write_text("file|1|old.txt\n")
    # The system's python runs with its own modules.
    for name in ("shutil.py", "tempfile.py", "json.py"):
        (host.inst / name).write_text(code)
    py = host.inst / "venv" / "bin" / "python3"
    py.write_text(f"#!/bin/sh\necho venv >> {ran}\nexec python3 \"$@\"\n")
    py.chmod(0o755)
    (host.inst / "keep.txt").write_text("k")
    (host.inst / "old.txt").write_text("o")
    (host.sd / "performance.service").write_text("[Service]\nType=oneshot\nExecStart=/usr/bin/true\n")
    host.configure('LLAMA_SYSTEMD_UNIT: "mine.service"')
    (host.staged / "providers" / "_shared.py").write_text("# staged\n")
    with (host.staged / "agent_config.yaml.example").open("a") as fh:
        fh.write("NEW_STAGED_KEY: 1\n")

    r = host.update()
    assert r.returncode == 0, r.stdout + r.stderr
    assert not ran.exists(), ran.read_text() + r.stdout
    assert "systemctl restart mine.service" in host.rules()
    written = [host.sudoers / "llm-systems-agent", host.sbin / "llm-svcconfig-apply",
               host.sd / "llm-systems-agent.service", host.sd / "performance.service"]
    assert all("CHANGED" not in f.read_text() for f in written)
    assert "ExecStart=/usr/bin/true" in written[3].read_text() and "✓ merged" in r.stdout
    assert (host.inst / "keep.txt").exists() and not (host.inst / "old.txt").exists()
    # The agent's own code, config keys and requirements come from the staged tree.
    assert (host.inst / "providers" / "_shared.py").read_text() == "# staged\n"
    assert "NEW_STAGED_KEY: 1" in (host.inst / "agent_config.yaml").read_text()
    assert f"-r {host.staged}/install/requirements.txt" in (host.fake / "pip").read_text()
    assert list((host.inst / "src").iterdir()) == []
    # The one command run as root in the agent's folder gives its user what is not its own yet.
    inside = [c for c in host.root_commands() if str(host.inst) in c]
    assert len(inside) == 1 and re.match(r"env PATH=\S+ find \S+ ! -user \S+ .* -execdir chown --no-dereference ", inside[0])


@pytest.mark.parametrize("name,program,want,says", [
    ("mine.service", "/usr/bin/llama-server", "mine.service", ""),
    ("mine.service", "/usr/bin/other", "llama_server.service", "service mine.service was not recognized"),
    ("gone.service", "", "llama_server.service", "service gone.service is not installed"),
    ("llm-systems-agent.service", "", "llama_server.service", "service llm-systems-agent.service was not recognized")])
def test_update_checks_the_configured_service(host, name, program, want, says):
    (host.fake / "exec").write_text(program)
    host.configure(f"LLAMA_SYSTEMD_UNIT: {name}")
    host.grant(name)
    r = host.update()
    assert r.returncode == 0, r.stdout + r.stderr
    rules = host.rules()
    assert [f"systemctl {op} {want}," in rules for op in ("start", "stop", "restart")] == [True] * 3
    assert (name in rules) == (name == want) and says in r.stdout
    assert f"UNIT_PATH='{host.sd}/{want}'" in (host.sbin / "llm-svcconfig-apply").read_text()


@pytest.mark.parametrize("before", ["mine.service", "llama_server.service"])
def test_update_keeps_the_rules_when_the_check_cannot_run(host, before):
    (host.fake / "silent").touch()
    host.configure("LLAMA_SYSTEMD_UNIT: mine.service")
    host.grant(before)
    r = host.update("--skip-service-refresh", "--skip-service-restart")
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"systemctl start {before}," in host.rules() and "stays as it was" in r.stdout


@pytest.mark.parametrize("closed", [False, True])
def test_an_installer_older_than_the_new_code_changes_nothing(host, closed):
    tmpl = host.staged / "install" / "llm-svcconfig-apply.sh.tmpl"
    tmpl.write_text(re.sub(r"(WRAPPER(?:_MIN)?_VERSION)=\d+", r"\1=99", tmpl.read_text()))
    before = host.rules()
    if closed:
        host.close_rules()

    def files():
        return sorted((str(f), f.lstat().st_mtime_ns) for f in host.inst.rglob("*"))
    tree = files()
    r = host.update()
    assert r.returncode == 1 and "this installer is older" in r.stderr and ROOT_UPDATE in r.stderr
    assert files() == tree and "Nothing was changed" in r.stderr
    assert not [c for c in host.root_commands() if "chown" in c]
    assert host.rules() == before and list(host.sbin.iterdir()) == []
    assert not (host.inst / "providers").exists() and host.staged.exists()
    # A template that is only newer, with a minimum this installer meets, is fine.
    tmpl.write_text(tmpl.read_text().replace("MIN_VERSION=99", "MIN_VERSION=2"))
    assert host.update().returncode == 0


def test_update_refreshes_rules_only_sudo_can_see(host):
    host.close_rules()
    r = host.update()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Refreshing sudoers" in r.stdout and (host.sbin / "llm-svcconfig-apply").exists()


def test_update_from_the_agents_folder_names_the_command_to_run(host):
    r = host.update(tree=host.staged)
    assert r.returncode == 1 and ROOT_UPDATE in r.stderr
    assert host.root_commands() == [] and not (host.inst / "providers").exists()


def test_self_update_needs_no_root(host):
    shutil.copy(host.staged / "install" / "llm-svcconfig-apply.sh.tmpl", host.sbin / "llm-svcconfig-apply")
    (host.sbin / "llm-svcconfig-apply").chmod(0o755)
    r = host.update("--from-self-update", tree=host.staged)
    assert r.returncode == 0, r.stdout + r.stderr
    assert host.root_commands() == [] and (host.inst / "providers" / "vllm.py").exists()
    assert (host.inst / "install" / "detect_vllm.py").exists()


def test_self_update_prints_the_current_installer(host):
    (host.sd / "llama_server.service").write_text("[Service]\n")
    host.configure("LLAMA_ENABLED: true")
    r = host.update("--from-self-update", tree=host.staged)
    assert r.returncode == 1 and ROOT_UPDATE in r.stderr
    assert "sudo bash" not in r.stderr and str(host.inst) not in r.stderr


def test_printed_commands_never_run_an_installer_from_the_agents_folder():
    printed = [ln for ln in INSTALL_SH.read_text().splitlines() if re.search(r"\becho\b.*install\.sh", ln)]
    assert printed and not [ln for ln in printed if "SRC_DIR" in ln or "INSTALL_DIR" in ln]
