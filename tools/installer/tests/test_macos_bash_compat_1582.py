"""Scripts a macOS agent install runs must work in bash 3.2 (#1582)."""
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

INSTALLER = Path(__file__).resolve().parents[1]
CHECK = INSTALLER / "check-macos-bash-compat.sh"


def check(*paths):
    return subprocess.run(["bash", str(CHECK), *map(str, paths)], capture_output=True, text=True)


def test_macos_reachable_scripts_have_no_bash4_constructs():
    r = check()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "6 file(s)" in r.stdout and "skip" not in r.stderr


@pytest.mark.parametrize("line", [
    'v="${v,,}"', 'n=${#a[@]}; b="${v,,}"', "if (( $# > 0 )); then mapfile -t x < f; fi",
    "mapfile -t a < f  # linux-only, mostly", "local -n ref=x", "declare -l v", "a |& b",
    "read -N 1 c", "exec {fd}>out", "a) x ;;& b) y ;;"])
def test_check_flags_bash4_lines(tmp_path, line):
    f = tmp_path / "bad.sh"
    f.write_text(line + "\n")
    assert check(f).returncode == 1, line


@pytest.mark.parametrize("line", [
    "mapfile -t a < f  # linux-only", "  # uses ${v,,}", "x=1  # mapfile", "read -rp q a", 'echo "${a}" > f',
    'echo x ${a}>f', "echo '&lt;&gt;'"])
def test_check_passes_clean_and_linux_only_lines(tmp_path, line):
    f = tmp_path / "ok.sh"
    f.write_text(line + "\n")
    assert check(f).returncode == 0, line


def _do_not_track(name):
    text = (INSTALLER / name).read_text()
    return re.search(r"^telemetry_do_not_track\(\) \{\n.*?^\}\n", text, re.M | re.S).group(0)


def test_do_not_track_copies_are_identical_and_placed_before_use():
    text = (INSTALLER / "install.sh").read_text()
    fn = _do_not_track("install.sh")
    assert fn == _do_not_track("lib-common.sh")
    sourced = text.index('. "$REPO_SRC/tools/installer/lib-common.sh"')
    assert sourced < text.index(fn) < text.index("\n  telemetry_consent\n")


def test_do_not_track_values():
    script = (_do_not_track("lib-common.sh") + 'for v in 1 TRUE yes 0 false FALSE ""; do '
              'if DO_NOT_TRACK="$v" telemetry_do_not_track; then printf "on "; else printf "off "; fi; done')
    r = subprocess.run(["bash", "-euc", script], capture_output=True, text=True)
    assert r.stdout.split() == ["on", "on", "on", "off", "off", "off", "off"], r.stderr


def test_confirm_accepts_upper_case():
    script = f'. "{INSTALLER / "lib-common.sh"}"; confirm q n && echo yes'
    for answer, want in (("YES", "yes"), ("Y", "yes"), ("N", ""), ("", "")):
        r = subprocess.run(["bash", "-c", script], input=answer + "\n", capture_output=True, text=True)
        assert r.stdout.strip() == want, (answer, r.stderr)


@pytest.mark.parametrize("has_setsid", [True, False])
def test_report_retry_starts_with_and_without_setsid(tmp_path, has_setsid):
    root, data, bindir = tmp_path / "root", tmp_path / "data", tmp_path / "bin"
    (root / "tools/installer").mkdir(parents=True)
    data.mkdir()
    bindir.mkdir()
    (root / "tools/installer/telemetry-retry.sh").write_text(f'echo ran > "{tmp_path}/ran"\n')
    for tool in ("bash", "mktemp", "mv", "rm", "date", "nohup", "sleep", "tr"):
        (bindir / tool).symlink_to(shutil.which(tool))
    (bindir / "curl").symlink_to(shutil.which("false"))
    if has_setsid:
        (bindir / "setsid").write_text(f'#!{shutil.which("bash")}\necho used > "{tmp_path}/setsid"\nexec "$@"\n')
        (bindir / "setsid").chmod(0o755)
    script = (f'. "{INSTALLER / "lib-common.sh"}"; PATH="{bindir}"; '
              'telemetry_python() { echo python3; }; telemetry_payload() { echo "{}"; }; '
              f'_telemetry_report_run install script 5 ok "{data}" v1 "{root}" http://127.0.0.1:9; '
              f'for _ in 1 2 3 4 5 6 7 8 9 10; do [[ -s "{tmp_path}/ran" ]] && break; sleep 0.2; done')
    env = {k: v for k, v in os.environ.items() if k not in ("CI", "DO_NOT_TRACK")}
    r = subprocess.run(["bash", "-c", script], env={**env, "LLMSYS_TELEMETRY": "1"}, capture_output=True, text=True)
    assert (tmp_path / "ran").exists(), r.stdout + r.stderr
    assert (tmp_path / "setsid").exists() == has_setsid


def _run_as_mac(tmp_path, python_rc, tools):
    """install.sh preflight with a uname that says Darwin and only `tools` on PATH."""
    for tool in ("bash", "cat", "chmod", "dirname", "hostname", "mktemp", "rm", "sed", "sort", "tr", "wc", *tools):
        (tmp_path / tool).symlink_to(shutil.which(tool))
    for name, body in (("uname", "echo Darwin"),
                       ("python3", f'[[ "$1 $2" == "-I -" ]] && exit {python_rc}; echo "Python 3.9.6"')):
        (tmp_path / name).write_text(f'#!{shutil.which("bash")}\n{body}\n')
        (tmp_path / name).chmod(0o755)
    env = {**os.environ, "PATH": str(tmp_path)}
    for k in ("LLMSYS_SOURCE", "LLMSYS_RELEASE_TAG"):
        env.pop(k, None)
    return subprocess.run(["bash", str(INSTALLER / "install.sh"), "--mode", "5", "--no-self-update"], env=env,
                          capture_output=True, text=True, stdin=subprocess.DEVNULL)


def test_mac_missing_tools_names_the_homebrew_command(tmp_path):
    r = _run_as_mac(tmp_path, 0, ("git", "curl"))
    assert r.returncode == 1
    assert "brew install jq rsync" in r.stderr and "apt-" not in r.stderr


def test_mac_old_python_names_the_homebrew_command(tmp_path):
    for tool in ("jq", "rsync"):
        (tmp_path / tool).symlink_to(shutil.which("true"))
    r = _run_as_mac(tmp_path, 1, ("git", "curl"))
    assert r.returncode == 1
    assert "have Python 3.9.6" in r.stderr and "brew install python3" in r.stderr and "EL9" not in r.stderr
