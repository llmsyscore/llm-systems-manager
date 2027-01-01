"""Menu, start screen and --verbose of install.sh (#1580)."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from pty_helper import clean, run
from test_install_sh_flags import _prereqs_present

INSTALL = Path(__file__).resolve().parents[1] / "install.sh"
pytestmark = pytest.mark.skipif(not _prereqs_present(), reason="installer prereqs missing on this host")
ASK = "Choose 1-9 ("


def env(tmp_path, **extra):
    e = {k: v for k, v in os.environ.items() if not k.startswith("LLMSYS_") and k != "NO_COLOR"}
    (tmp_path / "tmp").mkdir(exist_ok=True)
    e.update(TERM="xterm", LANG="C.UTF-8", TMPDIR=str(tmp_path / "tmp"),
             LLMSYS_INSTALL_DIR=str(tmp_path / "opt"), LLMSYS_AGENT_DIR=str(tmp_path / "agent"), LLMSYS_AGENT_UNIT=str(tmp_path / "agent.service"),
             LLMSYS_RAW_BASE_URL="file:///nonexistent")
    e.update(extra)
    return e


def menu(tmp_path, *answers, args=(), **extra):
    rc, out = run(["bash", str(INSTALL), "--no-self-update", *args], [(ASK, a) for a in answers], env=env(tmp_path, **extra))
    return rc, clean(out)


def test_menu_is_grouped_and_quits_cleanly(tmp_path):
    rc, out = menu(tmp_path, "9")
    assert rc == 0, out
    order = ["LLM Systems Manager", "nothing installed yet", "Install ─", "1  Full system", "(recommended)", "6  InfluxDB only",
             "Already installed ─", "7  Update", "8  Uninstall", "9  Quit", "Choose 1-9 (1): "]
    assert [out.index(t) for t in order] == sorted(out.index(t) for t in order)
    assert "nothing was changed" in out and not list((tmp_path / "tmp").iterdir())


def test_bad_choice_asks_again(tmp_path):
    rc, out = menu(tmp_path, "12", "x", "9")
    assert rc == 0
    assert "12 isn't on the list. Enter a number from 1 to 9." in out and "x isn't on the list." in out


def test_installed_system_is_named_and_suggests_update(tmp_path):
    (tmp_path / "opt/llm-systems-manager").mkdir(parents=True)
    (tmp_path / "opt/RELEASE").write_text("v3.6.0\n")
    rc, out = menu(tmp_path, "9")
    assert rc == 0 and "v3.6.0 is installed" in out and "Choose 1-9 (7): " in out


def test_unstamped_release_file_shows_no_version(tmp_path):
    (tmp_path / "opt/llm-systems-manager").mkdir(parents=True)
    (tmp_path / "opt/RELEASE").write_text("$Format:%(describe:tags)$\n")
    rc, out = menu(tmp_path, "9")
    assert "$Format" not in out and "already installed here" in out


def test_enter_picks_the_default(tmp_path):
    up = tmp_path / "up/tools/installer"
    up.mkdir(parents=True)
    (up / "install.sh").write_text("_INSTALL_SH_REVISION=99999999999\necho \"ARGS: $*\"\n")
    rc, out = run(["bash", str(INSTALL)], [(ASK, "")], env=env(tmp_path, LLMSYS_RAW_BASE_URL=f"file://{tmp_path}/up"))
    assert rc == 0 and "ARGS: --mode 1" in out
    left = [p.name for p in (tmp_path / "tmp").iterdir()]
    assert not [n for n in left if n.startswith("llmsys-ui")], left


def test_mode_flag_with_bad_value_stops(tmp_path):
    rc, out = run(["bash", str(INSTALL), "--mode", "12"], env=env(tmp_path))
    assert rc == 1 and "Invalid mode '12'" in out and ASK not in out


def test_macos_refuses_linux_modes(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("uname", "echo Darwin"), ("sw_vers", "echo 15.1")):
        (bindir / name).write_text(f'#!{shutil.which("bash")}\n{body}\n')
        (bindir / name).chmod(0o755)
    rc, out = menu(tmp_path, "1", "9", PATH=f"{bindir}:{os.environ['PATH']}")
    assert rc == 0 and "macOS 15.1" in out and "Choose 1-9 (5): " in out
    assert "needs Linux" in out


def test_help_lists_verbose():
    r = subprocess.run(["bash", str(INSTALL), "--help"], capture_output=True, text=True)
    assert r.returncode == 0 and "--verbose" in r.stdout


def test_verbose_flag_is_accepted(tmp_path):
    rc, out = menu(tmp_path, "9", args=("--verbose",))
    assert rc == 0
