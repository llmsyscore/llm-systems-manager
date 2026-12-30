"""The agent installer runs from the source tree."""
import re
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
INSTALL = (HERE / "install.sh").read_text()
UPDATE = (HERE / "update.sh").read_text()


def _update_block() -> str:
    m = re.search(r"^if \$HAVE_AGENT && component_wanted \"agent\"; then\n.*?^fi\n", UPDATE, re.S | re.M)
    assert m
    return m.group(0)


def _run_update(tmp_path: Path, dry: int = 0) -> "tuple[str, str]":
    src, inst = tmp_path / "repo", tmp_path / "llm-systems-agent"
    (src / "agent/install").mkdir(parents=True)
    (src / "agent/llm-systems-agent.py").write_text("new")
    (src / "agent/install/install.sh").write_text(f'echo "$0 $*" >> "{tmp_path}/ran"\n')
    (inst / "src/agent/install").mkdir(parents=True)
    script = ("set -euo pipefail\nHAVE_AGENT=true RESTART_UNITS=() UPDATED_COMPONENTS=() AGT_V_OLD=1 AGT_V_NEW=2 SUDO=''\n"
              f"REPO_SRC='{src}' AGENT_INSTALL_DIR='{inst}' DRY_RUN={dry} LLMSYS_RUN_USER=x\n"
              "component_wanted() { :; }\nok() { :; }\nlog() { :; }\nwarn() { echo \"warn $*\"; }\nprompt_yn() { :; }\nchown() { :; }\n"
              + _update_block() + 'echo "QUEUED=${RESTART_UNITS[*]-}"\n')
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    ran = tmp_path / "ran"
    return r.stdout, ran.read_text() if ran.exists() else ""


def test_update_runs_the_installer_of_the_source_tree(tmp_path):
    out, ran = _run_update(tmp_path)
    assert ran == f"{tmp_path}/repo/agent/install/install.sh --update --own-source --skip-service-restart\n"
    # The installer hands the code over itself; nothing is staged here.
    assert not (tmp_path / "llm-systems-agent/src/agent/llm-systems-agent.py").exists()
    assert "QUEUED=llm-systems-agent.service" in out


def test_a_dry_run_names_the_same_installer(tmp_path):
    out, ran = _run_update(tmp_path, dry=1)
    assert f"would run: bash {tmp_path}/repo/agent/install/install.sh --update --own-source" in out and ran == ""


def test_python_uses_only_its_own_modules():
    # -c, -m and a script on stdin; -I leaves the current folder out.
    call = re.compile(r"""(?:(?<!")\bpython3?|"\$(?:PYTHON3|cand|_candidate|py)") +(?:-u +)?-(?:[cm]\b|[ \n])""")
    root = HERE.parents[1]
    for path in [root / "agent/install/install.sh", *sorted(HERE.glob("*.sh")), *sorted((root / "tools/packaging").rglob("scripts/**/*"))]:
        if not path.is_file() or path.name.startswith("ci-"):
            continue
        for n, line in enumerate(path.read_text().splitlines(True), 1):
            if re.search(r"^ *#|as_run_user|runuser", line) or re.match(r" *(echo|printf)\b[^|]*$", line):
                continue
            assert not call.search(line), f"{path.name}:{n}: {line}"


def test_full_install_runs_a_copy_of_the_source_tree(tmp_path):
    m = re.search(r"^stage_agent_installer\(\) \{\n.*?^\}\n", INSTALL, re.S | re.M)
    assert m
    src = tmp_path / "repo"
    (src / "agent/install").mkdir(parents=True)
    (src / "agent/venv").mkdir()
    (src / "agent/venv/big").write_text("x")
    (src / "agent/agent_config.yaml").write_text("SECRET: 1\n")
    sh = src / "agent/install/install.sh"
    sh.write_text("echo hi\n")
    sh.chmod(0o600)
    r = subprocess.run(["bash", "-c", f"set -euo pipefail\nREPO_SRC='{src}'\n{m.group(0)}stage_agent_installer\n"
                        'echo "$_AGENT_SRC_COPY"; echo "$AGENT_INSTALL_BIN"'], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    copy, installer = map(Path, r.stdout.split())
    try:
        assert str(copy).startswith("/tmp/llmsys-agent-src.") and copy.stat().st_mode & 0o777 == 0o755
        assert installer == copy / "agent/install/install.sh" and installer.stat().st_mode & 0o777 == 0o644
        assert not (copy / "agent/venv").exists() and not (copy / "agent/agent_config.yaml").exists()
    finally:
        installer.unlink()
        installer.parent.rmdir()
        (copy / "agent").rmdir()
        copy.rmdir()


def test_both_agent_installs_use_the_copy_and_it_is_cleaned_up():
    assert INSTALL.count("\n    stage_agent_installer\n") == 2 and INSTALL.count('AGENT_CMD=(bash "$AGENT_INSTALL_BIN"') == 2
    trap = next(ln for ln in INSTALL.splitlines() if ln.startswith("trap '_telemetry_on_exit"))
    assert '"$_AGENT_SRC_COPY"' in trap
    assert "$LLMSYS_INSTALL_DIR/agent/install/install.sh --manager-url" not in INSTALL
