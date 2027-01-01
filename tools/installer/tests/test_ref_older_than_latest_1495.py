"""install.sh: an older --ref pin names the latest release and offers it (#1495)."""
import os
import pty
import select
import subprocess
import time
from pathlib import Path

INSTALL = Path(__file__).resolve().parents[1] / "install.sh"
TEXT = INSTALL.read_text()


def _func(name):
    start = TEXT.index(f"{name}() {{")
    return TEXT[start:TEXT.index("\n}\n", start) + 3]


BLOCK = TEXT[TEXT.index("# ── Older --ref pin"):TEXT.index("# ── Update short-circuit")]
UI = TEXT[TEXT.index("# >>> llmsys ui block"):TEXT.index("# <<< llmsys ui block")]
STUBS = (
    UI +
    "_b_ok()   { echo \"OK: $*\"; }\n"
    "_b_log()  { echo \"LOG: $*\"; }\n"
    "_b_warn() { echo \"WARN: $*\"; }\n"
    "_b_resolve_latest_release_tag() { [[ -n \"${FAKE_LATEST:-}\" ]] && echo \"$FAKE_LATEST\"; }\n"
)
SCRIPT = ("set -euo pipefail\n" + STUBS + _func("_b_tag_older") + "\n" + BLOCK
          + 'echo "TAG=${LLMSYS_RELEASE_TAG:-}"\n')


def older(a, b):
    r = subprocess.run(["bash", "-c", _func("_b_tag_older") + f'\n_b_tag_older "{a}" "{b}"'],
                       capture_output=True, text=True, timeout=10)
    return r.returncode == 0


def run_block(env, stdin_tty=False, answer=None):
    env = dict(os.environ, UPDATE="0", UNINSTALL="0", **env)
    if not stdin_tty:
        r = subprocess.run(["bash", "-c", SCRIPT], env=env, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=20)
        return r.returncode, r.stdout + r.stderr
    master, slave = pty.openpty()
    proc = subprocess.Popen(["bash", "-c", SCRIPT], stdin=slave, stdout=slave, stderr=slave,
                            env=env, close_fds=True)
    os.close(slave)
    out, sent, deadline = b"", answer is None, time.time() + 20
    try:
        while time.time() < deadline:
            ready, _, _ = select.select([master], [], [], 0.5)
            if ready:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                out += chunk
                if not sent and b"instead?" in out:
                    os.write(master, answer)
                    sent = True
            elif proc.poll() is not None:
                break
    finally:
        os.close(master)
    try:
        rc = proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        rc = -9
    return rc, out.decode("utf-8", "replace")


def test_tag_older_compares_numerically():
    assert older("v3.5.0", "v3.5.1")
    assert older("v3.9.0", "v3.10.0")
    assert older("v2.10.4", "v3.0.0")
    assert older("v3.5", "v3.5.1")
    assert not older("v3.5.1", "v3.5.1")
    assert not older("v3.6.0", "v3.5.1")
    assert not older("v3.5.1-rc1", "v3.5.2")
    assert not older("main", "v3.5.1")


def test_older_ref_no_terminal_warns_and_keeps_pin():
    rc, out = run_block({"LLMSYS_RELEASE_TAG": "v3.5.0", "FAKE_LATEST": "v3.5.1"})
    assert rc == 0, out
    assert "WARN: release v3.5.0 is older than the latest release, v3.5.1" in out
    assert "no terminal to ask on" in out
    assert "TAG=v3.5.0" in out


def test_older_ref_terminal_enter_switches_to_latest():
    rc, out = run_block({"LLMSYS_RELEASE_TAG": "v3.5.0", "FAKE_LATEST": "v3.5.1"},
                        stdin_tty=True, answer=b"\n")
    assert rc == 0, out
    assert "Install the latest (v3.5.1) instead? (Y/n): " in out
    assert "OK: installing the latest release, v3.5.1" in out
    assert "TAG=v3.5.1" in out


def test_older_ref_terminal_yes_switches_to_latest():
    for answer in (b"y\n", b"YES\n"):
        rc, out = run_block({"LLMSYS_RELEASE_TAG": "v3.5.0", "FAKE_LATEST": "v3.5.1"},
                            stdin_tty=True, answer=answer)
        assert rc == 0, out
        assert "TAG=v3.5.1" in out


def test_older_ref_terminal_other_answers_keep_pin():
    for answer in (b"n\n", b"No\n", b"N\n", b"q\n", b"\x04"):
        rc, out = run_block({"LLMSYS_RELEASE_TAG": "v3.5.0", "FAKE_LATEST": "v3.5.1"},
                            stdin_tty=True, answer=answer)
        assert rc == 0, (answer, out)
        assert "LOG: installing v3.5.0 as asked" in out, (answer, out)
        assert "TAG=v3.5.0" in out, (answer, out)


def test_local_git_checkout_skips_the_check(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "tools" / "installer").mkdir(parents=True)
    (tmp_path / "tools" / "installer" / "lib-common.sh").write_text("")
    rc, out = run_block({"LLMSYS_RELEASE_TAG": "v3.5.0", "FAKE_LATEST": "v3.5.1",
                         "_REPO_ROOT_FROM_THIS": str(tmp_path)})
    assert rc == 0, out
    assert "WARN" not in out
    assert "TAG=v3.5.0" in out


def test_help_and_docs_describe_the_check():
    assert "If TAG is older than the latest release" in TEXT
    root = INSTALL.parents[2]
    assert "a newer release exists, the installer says so" in (root / "docs/INSTALL_SCRIPT.md").read_text()
    assert "When you install (not update) with `--ref`" in (root / "docs/DEPLOYMENT.md").read_text()


def test_current_or_newer_ref_is_quiet():
    for tag in ("v3.5.1", "v3.6.0"):
        rc, out = run_block({"LLMSYS_RELEASE_TAG": tag, "FAKE_LATEST": "v3.5.1"})
        assert rc == 0, out
        assert "WARN" not in out
        assert f"TAG={tag}" in out


def test_latest_lookup_failure_keeps_pin_quietly():
    rc, out = run_block({"LLMSYS_RELEASE_TAG": "v3.5.0", "FAKE_LATEST": ""})
    assert rc == 0, out
    assert "WARN" not in out
    assert "TAG=v3.5.0" in out


def test_update_and_uninstall_skip_the_check():
    for flag in ("UPDATE", "UNINSTALL"):
        env = dict(os.environ, UPDATE="0", UNINSTALL="0", LLMSYS_RELEASE_TAG="v3.5.0",
                   FAKE_LATEST="v3.5.1")
        env[flag] = "1"
        r = subprocess.run(["bash", "-c", SCRIPT], env=env, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=20)
        assert r.returncode == 0, r.stderr
        assert "WARN" not in r.stdout + r.stderr


def test_check_runs_after_trampoline_and_before_staging():
    assert TEXT.index("# ── Self-update trampoline") < TEXT.index("# ── Older --ref pin")
    assert TEXT.index("# ── Older --ref pin") < TEXT.index("# ── Update short-circuit")
    assert TEXT.index("# ── Older --ref pin") < TEXT.rindex('_b_stage_source_tree "$LLMSYS_CLONE_TMP"')
