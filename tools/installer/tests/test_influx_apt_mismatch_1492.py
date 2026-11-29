"""apt update retries on a mismatched package list, InfluxDB falls back to signed download files, and uninstall removes the service user reliably (#1492)."""
import os
import stat
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
LIB = HERE / "lib-common.sh"
INFLUX = (HERE / "install-influxdb.sh").read_text()
UNINSTALL = (HERE / "uninstall.sh").read_text()
MISMATCH = ("E: Failed to fetch https://repos.example/Packages.gz  File has unexpected size (33985 != 34093). "
            "Mirror sync in progress?")
BASE = "https://dl.influxdata.com/influxdb/releases"
PINNED = {"LLMSYS_APT_MISMATCH_WAIT": "0", "LLMSYS_APT_MISMATCH_TRIES": "4",
          "LLMSYS_INFLUXDB_FALLBACK_VERSION": "2.10.1", "LLMSYS_INFLUXDB_CLI_FALLBACK_VERSION": "2.9.1",
          "LLMSYS_INFLUXDB_DL_BASE": BASE, "LLMSYS_PKG_MGR": "apt", "LLMSYS_APT_STAMP": ""}


def fake(b, name, body="exit 0"):
    b.mkdir(exist_ok=True)
    f = b / name
    f.write_text(f"#!/usr/bin/env bash\n{body}\n")
    f.chmod(f.stat().st_mode | stat.S_IEXEC)


def run(script, b, extra_env=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("LLMSYS_")}
    env.update(PINNED, PATH=f"{b}:{os.environ['PATH']}")
    env.update(extra_env or {})
    return subprocess.run(["/bin/bash", "-c", f'. "{LIB}"; SUDO=""; set -e; {script}'],
                          env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)


# ── apt update retry ─────────────────────────────────────────────────────────

def counting_apt(b, tmp_path, fail_times, message=MISMATCH):
    """apt-get that fails `fail_times` updates with `message`, then succeeds; logs each call."""
    log = tmp_path / "calls"
    fake(b, "apt-get", f'echo "$*" >> "{log}"\n'
         f'if [[ "$*" == *update* ]] && (( $(grep -c update "{log}") <= {fail_times} )); then echo "{message}"; exit 100; fi\n'
         'echo "Hit:1 http://repo stable InRelease"')
    fake(b, "fuser", "exit 1")
    fake(b, "sudo", 'while [[ "$1" == -* ]]; do shift; done; exec "$@"')
    return log


def test_mismatch_is_retried_until_apt_succeeds(tmp_path):
    b = tmp_path / "bin"
    log = counting_apt(b, tmp_path, 2)
    r = run("apt_update_with_clock_recovery", b)
    assert r.returncode == 0, r.stderr
    assert log.read_text().count("update") == 3
    assert "attempt 2 of 4" in r.stderr and "attempt 3 of 4" in r.stderr


def test_mismatch_gives_up_after_the_last_attempt_and_says_so(tmp_path):
    b = tmp_path / "bin"
    log = counting_apt(b, tmp_path, 99)
    r = run('apt_update_with_clock_recovery || echo "rc=$? mismatch=$_APT_LAST_MISMATCH"', b)
    assert "rc=100 mismatch=1" in r.stdout
    assert log.read_text().count("update") == 4
    assert "Mirror sync in progress" in r.stderr


def test_other_apt_failures_are_not_retried(tmp_path):
    b = tmp_path / "bin"
    log = counting_apt(b, tmp_path, 99, "E: Could not resolve 'repos.example'")
    r = run('apt_update_with_clock_recovery || echo "rc=$? mismatch=$_APT_LAST_MISMATCH"', b)
    assert "rc=100 mismatch=0" in r.stdout
    assert log.read_text().count("update") == 1
    assert "attempt" not in r.stderr


def test_clock_skew_still_reaches_the_clock_recovery(tmp_path):
    b = tmp_path / "bin"
    log = counting_apt(b, tmp_path, 99, "E: Release file is not valid yet (invalid for another 1h 2min 3s)")
    r = run("apt_update_with_clock_recovery", b)
    assert r.returncode != 0
    assert "clock skew detected and stdin is not a TTY" in r.stderr
    assert log.read_text().count("update") == 1


def test_mismatch_patterns():
    for text, hit in [(MISMATCH, True), ("E: Hash Sum mismatch", True), ("E: Could not resolve", False)]:
        r = subprocess.run(["/bin/bash", "-c", f'. "{LIB}"; apt_index_mismatch "$1"', "_", text])
        assert (r.returncode == 0) is hit, text


def test_apt_mark_updated_writes_the_stamp(tmp_path):
    stamp = tmp_path / "stamp"
    stamp.write_text("")
    r = run('apt_mark_updated; echo "u=$_APT_UPDATED"', tmp_path, {"LLMSYS_APT_STAMP": str(stamp)})
    assert "u=1" in r.stdout
    assert stamp.read_text().strip() == "updated"


# ── download-file fallback ───────────────────────────────────────────────────

def test_download_file_names(tmp_path):
    def names(mgr, arch):
        r = run(f"influx_download_files {mgr} {arch}", tmp_path)
        return r.returncode, r.stdout.split()
    assert names("apt", "x86_64") == (0, ["influxdb2_2.10.1-1_amd64.deb", "influxdb2-client-2.9.1-amd64.deb"])
    assert names("apt", "aarch64") == (0, ["influxdb2_2.10.1-1_arm64.deb", "influxdb2-client-2.9.1-arm64.deb"])
    assert names("dnf", "x86_64") == (0, ["influxdb2-2.10.1.x86_64.rpm", "influxdb2-client-2.9.1.x86_64.rpm"])
    assert names("dnf", "aarch64") == (0, ["influxdb2-2.10.1.aarch64.rpm", "influxdb2-client-2.9.1.aarch64.rpm"])
    assert names("apt", "armv7l")[0] != 0


def fallback_env(b, tmp_path, gpg_rc=0, arch="x86_64", installed=False, fail_url="", fail_dearmor=""):
    """Fakes for curl/gpg/apt-get/dnf/dpkg-query/rpm; every call is logged to tmp_path/calls."""
    log = tmp_path / "calls"
    (tmp_path / "tmp").mkdir(exist_ok=True)
    fake(b, "uname", f"echo {arch}")
    fake(b, "curl", f'echo "curl $*" >> "{log}"; o=""; u=""; while (( $# )); do case "$1" in -o) o="$2"; shift;; http*) u="$1";; esac; shift; done; '
         f'[[ -n "{fail_url}" && "$u" == *"{fail_url}"* ]] && exit 22; echo data > "$o"')
    fake(b, "gpg", f'echo "gpg $*" >> "{log}"; [[ " $* " == *" --dearmor "* && -n "{fail_dearmor}" ]] && exit 2; '
         f'[[ " $* " == *" --verify "* ]] && {{ [[ " $* " == *OLDKEY* ]] && {{ echo "gpg: BAD signature" >&2; exit 1; }}; '
         f'(( {gpg_rc} )) && echo "gpg: BAD signature" >&2; exit {gpg_rc}; }}; '
         'while (( $# )); do [[ "$1" == -o ]] && echo k > "$2"; shift; done; exit 0')
    fake(b, "apt-get", f'echo "apt-get $*" >> "{log}"')
    fake(b, "dnf", f'echo "dnf $*" >> "{log}"')
    fake(b, "dpkg-query", f'echo {"installed" if installed else "not-installed"}')
    fake(b, "rpm", f'exit {0 if installed else 1}')
    fake(b, "fuser", "exit 1")
    return log


def fallback(b, tmp_path, mgr="apt", keyring=None):
    env = {"LLMSYS_PKG_MGR": mgr, "TMPDIR": str(tmp_path / "tmp")}
    ring = keyring or tmp_path / "no-keyring.gpg"
    return run(f'LLMSYS_INFLUXDB_APT_KEYRING="{ring}"; install_influxdb_from_downloads warn "repo failed"', b, env)


def test_fallback_downloads_verifies_and_installs_with_apt(tmp_path):
    b = tmp_path / "bin"
    log = fallback_env(b, tmp_path)
    r = fallback(b, tmp_path)
    assert r.returncode == 0, r.stderr
    calls = log.read_text()
    for f in ("influxdb2_2.10.1-1_amd64.deb", "influxdb2-client-2.9.1-amd64.deb"):
        assert f" {BASE}/{f}\n" in calls
        assert f" {BASE}/{f}.asc\n" in calls
    verifies = [ln for ln in calls.splitlines() if " --verify " in ln]
    assert len(verifies) == 2
    for ln in verifies:
        assert "--no-default-keyring" in ln and "--homedir" in ln and "--keyring" in ln and "/key.gpg" in ln
    install = [ln for ln in calls.splitlines() if ln.startswith("apt-get") and " install " in ln][0]
    assert "influxdb2_2.10.1-1_amd64.deb" in install and "influxdb2-client-2.9.1-amd64.deb" in install
    assert list((tmp_path / "tmp").iterdir()) == []


def test_fallback_reuses_the_apt_keyring_when_present(tmp_path):
    b = tmp_path / "bin"
    keyring = tmp_path / "influxdata-archive.gpg"
    keyring.write_text("key")
    log = fallback_env(b, tmp_path)
    r = fallback(b, tmp_path, keyring=keyring)
    assert r.returncode == 0, r.stderr
    calls = log.read_text()
    assert "influxdata-archive.key" not in calls
    assert all(f"--keyring {keyring}" in ln for ln in calls.splitlines() if " --verify " in ln)


def test_fallback_uses_dnf_on_rpm_systems(tmp_path):
    b = tmp_path / "bin"
    log = fallback_env(b, tmp_path, arch="aarch64")
    r = fallback(b, tmp_path, mgr="dnf")
    assert r.returncode == 0, r.stderr
    calls = log.read_text()
    assert "influxdata-archive.key" in calls
    install = [ln for ln in calls.splitlines() if ln.startswith("dnf install")][0]
    assert "influxdb2-2.10.1.aarch64.rpm" in install and "influxdb2-client-2.9.1.aarch64.rpm" in install


def test_fallback_keeps_packages_that_are_already_installed(tmp_path):
    b = tmp_path / "bin"
    for mgr in ("apt", "dnf"):
        log = fallback_env(b, tmp_path, installed=True)
        r = fallback(b, tmp_path, mgr=mgr)
        assert r.returncode == 0, r.stderr
        assert "already installed" in r.stdout
        assert "download files instead" not in r.stdout + r.stderr
        assert not log.exists() or "curl" not in log.read_text()


def test_fallback_refuses_a_bad_signature_and_shows_gpg(tmp_path):
    b = tmp_path / "bin"
    log = fallback_env(b, tmp_path, gpg_rc=1)
    r = fallback(b, tmp_path)
    assert r.returncode != 0
    assert "doesn't pass InfluxData's signature check" in r.stderr
    assert "BAD signature" in r.stderr
    assert " install " not in log.read_text()
    assert "repo failed; installing InfluxDB from InfluxData's download files instead (v2.10.1)" in r.stderr


def test_fallback_retries_a_stale_apt_keyring_with_the_current_key(tmp_path):
    b = tmp_path / "bin"
    keyring = tmp_path / "OLDKEY-influxdata-archive.gpg"
    keyring.write_text("old key")
    log = fallback_env(b, tmp_path)
    r = fallback(b, tmp_path, keyring=keyring)
    assert r.returncode == 0, r.stderr
    calls = log.read_text()
    assert calls.count("influxdata-archive.key") == 1
    assert "checking influxdb2_2.10.1-1_amd64.deb again with InfluxData's current signing key" in r.stdout


def test_fallback_stops_when_the_key_cannot_be_read(tmp_path):
    b = tmp_path / "bin"
    fallback_env(b, tmp_path, fail_dearmor="1")
    r = fallback(b, tmp_path)
    assert r.returncode != 0
    assert "couldn't read InfluxData's signing key (gpg --dearmor failed)" in r.stderr


def test_fallback_stops_when_a_download_fails(tmp_path):
    b = tmp_path / "bin"
    log = fallback_env(b, tmp_path, fail_url="influxdb2-client-2.9.1-amd64.deb.asc")
    r = fallback(b, tmp_path)
    assert r.returncode != 0
    assert f"couldn't download {BASE}/influxdb2-client-2.9.1-amd64.deb" in r.stderr
    assert " install " not in log.read_text()


def test_fallback_stops_when_the_key_download_fails(tmp_path):
    b = tmp_path / "bin"
    fallback_env(b, tmp_path, fail_url="influxdata-archive.key")
    r = fallback(b, tmp_path)
    assert r.returncode != 0
    assert "couldn't download InfluxData's signing key" in r.stderr


def test_fallback_stops_on_an_unsupported_machine(tmp_path):
    b = tmp_path / "bin"
    log = fallback_env(b, tmp_path, arch="armv7l")
    r = fallback(b, tmp_path)
    assert r.returncode != 0
    assert "no InfluxDB download for this machine (armv7l)" in r.stderr
    assert not log.exists() or "curl" not in log.read_text()


def _branch(start, mgr):
    """The install branch of install-influxdb.sh that starts at `start`, run with stubbed steps."""
    blk = INFLUX[INFLUX.index(start):]
    blk = blk[:blk.index("\n  fi\n") + 5]
    def go(tmp_path, forced="0", update_rc=0, mismatch=0, install_rc=0):
        stubs = (f'apt_update_with_clock_recovery(){{ echo UPDATE; _APT_LAST_MISMATCH={mismatch}; return {update_rc}; }}\n'
                 f'apt_get(){{ echo "APT $*"; return {install_rc}; }}\n'
                 'install_influxdb_from_downloads(){ echo "FALLBACK $1 $2"; }\napt_mark_updated(){ echo MARKED; }\n')
        b = tmp_path / "bin"
        fake(b, "dnf", f'echo "DNF $*"; exit {install_rc}')
        env = dict(os.environ, PATH=f"{b}:{os.environ['PATH']}", LLMSYS_INFLUXDB_FROM_DOWNLOADS=forced)
        r = subprocess.run(["/bin/bash", "-c", "set -euo pipefail\nSUDO=''\n" + stubs + blk], env=env,
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        return r.stdout
    return go


APT_BRANCH = _branch('  if [[ "${LLMSYS_INFLUXDB_FROM_DOWNLOADS:-0}" == "1" ]]; then\n    install_influxdb_from_downloads log'
                     ' "LLMSYS_INFLUXDB_FROM_DOWNLOADS=1"\n  # apt-get', "apt")
DNF_BRANCH = _branch('  if [[ "${LLMSYS_INFLUXDB_FROM_DOWNLOADS:-0}" == "1" ]]; then\n    install_influxdb_from_downloads log'
                     ' "LLMSYS_INFLUXDB_FROM_DOWNLOADS=1"\n  elif ! $SUDO dnf', "dnf")


def test_apt_branch_installs_from_the_repository_when_it_works(tmp_path):
    out = APT_BRANCH(tmp_path)
    assert "UPDATE" in out and "APT install -y --no-install-recommends influxdb2 influxdb2-cli" in out
    assert "FALLBACK" not in out


def test_apt_branch_falls_back_and_marks_the_update_after_a_mismatch(tmp_path):
    out = APT_BRANCH(tmp_path, update_rc=100, mismatch=1)
    assert "FALLBACK warn apt-get update failed" in out and "MARKED" in out and "APT" not in out


def test_apt_branch_falls_back_without_marking_after_another_update_failure(tmp_path):
    out = APT_BRANCH(tmp_path, update_rc=100, mismatch=0)
    assert "FALLBACK warn apt-get update failed" in out and "MARKED" not in out


def test_apt_branch_falls_back_when_the_install_fails(tmp_path):
    out = APT_BRANCH(tmp_path, install_rc=100)
    assert "FALLBACK warn couldn't install InfluxDB from InfluxData's package repository" in out


def test_forced_download_skips_the_repository(tmp_path):
    for branch in (APT_BRANCH, DNF_BRANCH):
        out = branch(tmp_path, forced="1")
        assert "FALLBACK log LLMSYS_INFLUXDB_FROM_DOWNLOADS=1" in out
        assert "UPDATE" not in out and "APT" not in out and "DNF" not in out


def test_dnf_branch_falls_back_only_when_dnf_fails(tmp_path):
    assert "FALLBACK" not in DNF_BRANCH(tmp_path)
    assert "FALLBACK warn couldn't install InfluxDB" in DNF_BRANCH(tmp_path, install_rc=1)


def test_exit_trap_removes_an_unfinished_download(tmp_path):
    trap = next(ln for ln in INFLUX.splitlines() if ln.startswith("trap ") and ln.endswith("EXIT"))
    left = tmp_path / "dl"
    (left / "gnupg").mkdir(parents=True)
    log = tmp_path / "influx.log"
    log.write_text("x")
    script = f'INFLUX_LOG="{log}"; LLMSYS_INFLUX_DL_DIR="{left}"\n{trap}\nexit 3\n'
    subprocess.run(["/bin/bash", "-c", script])
    assert not left.exists()
    assert log.exists()


# ── uninstall ────────────────────────────────────────────────────────────────

def test_uninstall_second_purge_names_only_packages_dpkg_still_has(tmp_path):
    blk = UNINSTALL[UNINSTALL.index("_left=()"):]
    blk = blk[:blk.index("\n        fi\n") + 12]
    b = tmp_path / "bin"
    log = tmp_path / "calls"
    fake(b, "dpkg-query", 'for a; do last="$a"; done; [[ "$last" == influxdb2-cli ]] && echo installed || echo not-installed')
    fake(b, "apt-get", f'echo "apt-get $*" >> "{log}"')
    script = 'set -euo pipefail\nSUDO=""; _APT_LOCK=(); warn(){ echo "$*" >&2; }\n' + blk
    r = subprocess.run(["/bin/bash", "-c", script], env=dict(os.environ, PATH=f"{b}:{os.environ['PATH']}"),
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert log.read_text().strip() == "apt-get purge -y influxdb2-cli"


def _user_env(b, tmp_path, userdel_fails, pkill_matches=True):
    state = tmp_path / "user"
    state.write_text("present")
    log = tmp_path / "ucalls"
    fake(b, "userdel", f'echo "userdel $*" >> "{log}"; n=$(grep -c userdel "{log}"); '
         f'if (( n <= {userdel_fails} )); then echo "userdel: user llmsys is currently used by process 42" >&2; exit 8; fi; '
         f'rm -f "{state}"')
    fake(b, "id", f'[[ -f "{state}" ]]')
    fake(b, "pkill", f'echo "pkill $*" >> "{log}"; exit {0 if pkill_matches else 1}')
    fake(b, "sleep", "exit 0")
    return log


def _run_uninstall_fn(b, call):
    fn = UNINSTALL[UNINSTALL.index("_offer_delete_run_user() {"):]
    fn = fn[:fn.index("\n}\n") + 3]
    pre = ('log(){ echo "[INFO] $*"; }; warn(){ echo "[WARN] $*" >&2; }; ok(){ echo "[ OK ] $*"; }; banner(){ :; }\n'
           'confirm(){ return 0; }; _service_account_uid_ok(){ return 0; }; SUDO=""; OS=linux\n')
    return subprocess.run(["/bin/bash", "-c", "set -euo pipefail\n" + pre + fn + call],
                          env=dict(os.environ, PATH=f"{b}:{os.environ['PATH']}"), capture_output=True, text=True)


def test_userdel_retries_after_stopping_leftover_programs(tmp_path):
    b = tmp_path / "bin"
    log = _user_env(b, tmp_path, userdel_fails=1)
    r = _run_uninstall_fn(b, '_offer_delete_run_user llmsys')
    assert "user 'llmsys' removed" in r.stdout, r.stderr
    assert "stopped the programs still running as 'llmsys'" in r.stdout
    calls = log.read_text()
    assert calls.count("userdel -r llmsys") == 2 and "pkill -u llmsys" in calls


def test_userdel_failure_is_shown_and_not_reported_as_removed(tmp_path):
    b = tmp_path / "bin"
    _user_env(b, tmp_path, userdel_fails=9)
    r = _run_uninstall_fn(b, '_offer_delete_run_user llmsys')
    assert r.returncode == 0, r.stderr
    assert "removed" not in r.stdout
    assert "currently used by process" in r.stderr
    assert "sudo userdel --remove llmsys" in r.stderr


def test_userdel_first_try_success_stops_nothing(tmp_path):
    b = tmp_path / "bin"
    log = _user_env(b, tmp_path, userdel_fails=0)
    r = _run_uninstall_fn(b, '_offer_delete_run_user llmsys')
    assert "user 'llmsys' removed" in r.stdout, r.stderr
    assert "pkill" not in log.read_text()


def test_offer_delete_only_says_removed_on_success():
    assert UNINSTALL.count("userdel -r") == 1
    assert 'userdel -r "$user" 2>/dev/null' not in UNINSTALL
    assert "Programs still running as '$user' are stopped first." in UNINSTALL
