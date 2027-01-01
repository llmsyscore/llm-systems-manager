"""The output helpers shared by lib-common.sh and install.sh (#1580)."""
import os
import re
import stat
import subprocess
import time
from pathlib import Path

import pytest

from pty_helper import clean, run

INSTALLER = Path(__file__).resolve().parents[1]
LIB = INSTALLER / "lib-common.sh"
START, END = "# >>> llmsys ui block", "# <<< llmsys ui block"


def block(name):
    text = (INSTALLER / name).read_text()
    assert text.count(START) == 1 and text.count(END) == 1, name
    return text[text.index(START):text.index(END)]


@pytest.fixture
def ui(tmp_path):
    """Runs a script after lib-common.sh and ui_init; ui.pty on a terminal, ui.plain without one."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    sudo = bindir / "sudo"
    sudo.write_text('#!/bin/bash\nwhile [[ "$1" == -* ]]; do [[ "$1" == -v ]] && exit 0; shift; done\nexec "$@"\n')
    sudo.chmod(0o755)
    log = tmp_path / "install.log"
    (tmp_path / "tmp").mkdir()

    class UI:
        pass

    def script(body, init="ui_init"):
        return (f'set -euo pipefail\n. "{LIB}"\n'
                "trap 'ui_exit $?' EXIT\ntrap 'exit 130' INT\n" + init + "\n" + body)

    def env(**extra):
        e = {k: v for k, v in os.environ.items()
             if k not in ("NO_COLOR", "LLMSYS_VERBOSE", "LC_ALL", "LC_CTYPE") and not k.startswith("LLMSYS_UI")}
        e.update(PATH=f"{bindir}:{e['PATH']}", TERM="xterm", LANG="C.UTF-8", TMPDIR=str(tmp_path / "tmp"),
                 LLMSYS_INSTALL_LOG=str(log))
        e.update(extra)
        return e

    def on_pty(body, answers=(), init="ui_init", env_extra=None, **kw):
        return run(script(body, init), answers, env=env(**(env_extra or {})), **kw)

    def plain(body, init="ui_init", env_extra=None):
        r = subprocess.run(["bash", "-c", script(body, init)], env=env(**(env_extra or {})),
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
        return r.returncode, r.stdout + r.stderr

    UI.pty, UI.plain, UI.log, UI.tmp = staticmethod(on_pty), staticmethod(plain), log, tmp_path / "tmp"
    return UI


def test_copies_are_identical():
    assert block("lib-common.sh") == block("install.sh")


def test_block_passes_the_bash32_check(tmp_path):
    f = tmp_path / "block.sh"
    f.write_text(block("lib-common.sh"))
    r = subprocess.run(["bash", str(INSTALLER / "check-macos-bash-compat.sh"), str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


def test_plain_step_line(ui):
    rc, out = ui.plain('ui_steps InfluxDB Manager; ui_begin InfluxDB; echo NOISE; echo NOISE2 >&2; ui_end; echo after')
    assert rc == 0
    assert re.search(r"^\[1/2\] InfluxDB \.\.\. ok \(\d+s\)$", out, re.M), out
    assert "NOISE" not in out and "\x1b" not in out and "after" in out
    assert "NOISE" in ui.log.read_text() and "NOISE2" in ui.log.read_text()


@pytest.mark.parametrize("init,extra", [("ui_init --verbose", {}), ("ui_init", {"LLMSYS_VERBOSE": "1"})])
def test_verbose_streams_output(ui, init, extra):
    rc, out = ui.plain("ui_steps InfluxDB; ui_begin InfluxDB; echo NOISE; ui_end", init, extra)
    assert rc == 0 and "NOISE" in out and "[1/1] InfluxDB" in out
    assert not ui.log.exists()


def test_live_step_shows_label_and_later_steps_then_tick(ui):
    rc, out = ui.pty('ui_steps Manager Settings; ui_begin Manager; banner "Manager — Python packages"; echo NOISE; '
                     "sleep 0.9; ui_end; ui_begin Settings; ui_end")
    text = clean(out)
    assert rc == 0 and "NOISE" not in text
    assert re.search(r"1/2  Manager  Python packages", text), text
    assert "·  2/2  Settings" in text
    assert re.search(r"✓  1/2  Manager +\d+s", text) and re.search(r"✓  2/2  Settings +\d+s", text)


@pytest.mark.parametrize("how", ["pty", "plain"])
def test_errexit_still_stops_a_step(ui, how):
    rc, out = getattr(ui, how)("ui_steps A; ui_begin A; f() { false; echo AFTER; }; f; ui_end; echo AFTER")
    assert rc == 1 and "AFTER" not in out and "AFTER" not in ui.log.read_text()


def test_failed_step_shows_its_last_lines_and_log_path(ui):
    body = ("ui_steps One Two; ui_begin One; echo EARLIER; ui_end; ui_begin Two; "
            'for i in $(seq 1 40); do echo "line-$i"; done; die "it broke"')
    rc, out = ui.pty(body)
    text = clean(out)
    assert rc == 1 and "✗  2/2  Two" in text and "it broke" in text and str(ui.log) in text
    assert "line-40" in text and "line-5\n" not in text and "EARLIER" not in text
    rc, out = ui.plain(body)
    assert rc == 1 and "[2/2] Two ... failed" in out and "line-5\n" in out and "EARLIER" not in out


def test_child_script_warning_is_listed_in_summary(ui, tmp_path):
    child = tmp_path / "child.sh"
    child.write_text(f'. "{LIB}"\nwarn "disk is small"\nwarn "  add space"\nlog hidden\n')
    rc, out = ui.pty(f'ui_steps A; ui_begin A; bash "{child}"; ui_end; echo ==; ui_warnings')
    tail = clean(out).split("==")[1]
    assert rc == 0 and "! disk is small" in tail and "add space" in tail and "hidden" not in clean(out)


def test_question_inside_a_step_is_visible_and_answerable(ui, tmp_path):
    child = tmp_path / "child.sh"
    child.write_text(f'. "{LIB}"\nui_ask NAME "Your name" nobody\necho "GOT=$NAME" > "{tmp_path}/got"\n'
                     f'if confirm "  Go on?" n; then echo yes >> "{tmp_path}/got"; fi\n')
    rc, out = ui.pty(f'ui_steps A B; ui_begin A; sleep 0.5; bash "{child}"; ui_end; ui_begin B; ui_end',
                     [("Your name (nobody): ", "ann"), ("Go on? (y/N): ", "Y")])
    assert rc == 0, out
    assert (tmp_path / "got").read_text() == "GOT=ann\nyes\n"


def test_validator_asks_again(ui):
    rc, out = ui.pty('v() { [[ "$1" == ok ]] || { echo "Type ok."; return 1; }; }; ui_ask X "Say it" "" v; echo "X=$X"',
                     [("Say it: ", "no"), ("Say it: ", "ok")])
    assert rc == 0 and "! Type ok." in clean(out) and "X=ok" in out


def test_secret_is_not_echoed_and_keeps_spaces(ui):
    rc, out = ui.pty('ui_secret P "Password" "Enter for none"; echo "len=${#P}"',
                     [("Password (Enter for none): ", " s3 cret ")])
    assert rc == 0 and "s3 cret" not in out and "len=9" in out


def test_confirm_asks_again_on_other_text(ui):
    rc, out = ui.pty('ui_confirm "Sure?" y && echo YES || echo NO', [("Sure? (Y/n): ", "maybe"), ("Sure? (Y/n): ", "n")])
    assert rc == 0 and "Answer y or n." in out and "NO" in out


@pytest.mark.parametrize("ask", ['ui_ask X "Say" d', 'ui_secret X "Say" h', 'ui_confirm "Say" y'])
def test_end_of_input_stops_with_an_error(ui, ask):
    t0 = time.monotonic()
    rc, out = ui.pty(f"{ask}; echo REACHED", close_after="Say (", timeout=10)
    assert rc == 1 and "No answer received" in out and "REACHED" not in out
    assert time.monotonic() - t0 < 5


def test_without_a_terminal_questions_take_their_defaults(ui):
    rc, out = ui.plain('ui_ask X q dflt; ui_secret S q h; ui_confirm q y && echo Y; ui_confirm q n || echo N; echo "[$X][$S]"')
    assert rc == 0 and out.split() == ["Y", "N", "[dflt][]"]


def test_ctrl_c_in_a_step_exits_130_and_leaves_no_process(ui):
    rc, out = ui.pty("ui_steps Slow; ui_begin Slow; echo started; sleep 47.13; ui_end", interrupt_at="1/1  Slow", timeout=15)
    text = clean(out)
    assert rc == 130 and "Cancelled" in text and "started" in ui.log.read_text()
    time.sleep(0.6)
    left = subprocess.run(["pgrep", "-af", r"sleep 47\.13"], capture_output=True, text=True).stdout
    assert not left and not list(ui.tmp.iterdir())


def test_live_line_fits_a_narrow_terminal(ui):
    body = ('ui_steps "Settings and certificates"; LLMSYS_UI_COLS=50; ui_begin "Settings and certificates"; '
            'banner "X — a label that is much longer than the room there is"; sleep 0.9; ui_end')
    rc, out = ui.pty(body)
    lines = [ln for ln in clean(out).split("\n") if re.match(r"  [⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]", ln)]
    assert rc == 0 and lines and max(map(len, lines)) < 50


@pytest.mark.parametrize("log", ["/proc/nope/x.log", None])
def test_private_folder_is_removed_when_output_fails(ui, log):
    """Saved answers must not outlive the run, whatever else goes wrong at the end."""
    env = {"LLMSYS_INSTALL_LOG": log} if log else {}
    rc, _ = ui.plain('ui_steps A; echo pw > "$LLMSYS_UI_DIR/answers"; ui_begin A; echo x; '
                     'mktemp() { return 1; }; exec 8>/dev/full 7>/dev/full; die broke', env_extra=env)
    assert rc == 1 and not [p for p in ui.tmp.iterdir() if p.name.startswith("llmsys-ui")]


def test_empty_warnings_are_not_listed(ui):
    rc, out = ui.plain('ui_steps A; ui_begin A; warn ""; warn real; ui_end; ui_warnings')
    assert rc == 0 and re.findall(r"^WARN.*$", out.split("Needs attention")[1], re.M) == ["WARN  real"]


def test_log_is_0600_and_previous_is_kept(ui):
    for word in ("first", "second"):
        assert ui.plain(f"ui_steps A; ui_begin A; echo {word}; ui_end")[0] == 0
    assert stat.S_IMODE(ui.log.stat().st_mode) == 0o600
    assert "second" in ui.log.read_text() and "first" in Path(f"{ui.log}.1").read_text()


def test_log_stays_in_temp_when_it_cannot_be_saved(ui):
    rc, out = ui.plain("ui_steps A; ui_begin A; echo word; die broke", env_extra={"LLMSYS_INSTALL_LOG": "/proc/nope/x.log"})
    path = re.search(r"Full log +(\S+)", out).group(1)
    assert rc == 1 and "word" in Path(path).read_text() and stat.S_IMODE(os.stat(path).st_mode) == 0o600


@pytest.mark.parametrize("how", ["pty", "plain"])
def test_note_text_is_not_in_the_log_and_is_shown_on_failure(ui, how):
    rc, out = getattr(ui, how)('ui_steps A B; ui_begin A; echo "token = T0K" | ui_note "Copy this"; ui_end; '
                               "ui_begin B; die later")
    assert rc == 1 and "Copy this" in out and "token = T0K" in out
    assert "T0K" not in ui.log.read_text()


def test_notes_are_shown_once(ui):
    rc, out = ui.plain("ui_steps A; ui_begin A; echo body | ui_note T; ui_end; ui_notes")
    assert rc == 0 and out.count("body") == 1


def test_no_color_and_ascii_locale(ui):
    rc, out = ui.pty("ok fine; ui_steps A; ui_begin A; ui_end", env_extra={"NO_COLOR": "1", "LANG": "C"})
    assert rc == 0 and "\x1b[3" not in out and "+ fine" in out and out.isascii()


def test_untrusted_ui_dir_falls_back_to_verbose(ui, tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    for bad in (str(link), "/usr", str(tmp_path / "missing")):
        r = subprocess.run(["bash", "-c", f'. "{LIB}"; echo "$LLMSYS_UI_MODE[$LLMSYS_UI_DIR]"; warn w; echo s | ui_note N'],
                           env={**os.environ, "LLMSYS_UI_DIR": bad, "LLMSYS_UI_MODE": "live", "LLMSYS_UI_CAPTURE": "1"},
                           capture_output=True, text=True)
        assert "verbose[]" in r.stdout and "s\n" in r.stdout
    assert not list(real.iterdir())


def test_stream_step_shows_its_output(ui):
    rc, out = ui.pty("ui_steps Agent; ui_stream Agent; echo NOISE; ui_end")
    assert rc == 0 and "NOISE" in out and re.search(r"✓  1/1  Agent +\d+s", clean(out))


def test_banner_sets_the_report_stage_and_steps_do_not(ui):
    rc, out = ui.plain('ui_steps A; banner "Mode 1 — Full system"; ui_begin A; echo "S=$LLMSYS_STAGE" > "$TMPDIR/s"; ui_end; '
                       'cat "$TMPDIR/s"; rm "$TMPDIR/s"')
    assert rc == 0 and "S=Mode 1 — Full system" in out
