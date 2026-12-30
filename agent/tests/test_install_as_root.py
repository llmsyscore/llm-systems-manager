# agent/tests/test_install_as_root.py
"""The installer and the package scripts, run as root of a throwaway system: who owns and writes what in the agent's folder."""
from __future__ import annotations

import os
import re

import pytest
from _root_box import REPO, available, box


@pytest.fixture(autouse=True)
def _needs_the_box():
    if not available():
        (pytest.fail if os.environ.get("CI") else pytest.skip)("user namespaces are not available")


ROOT_UPDATE = "bash <(curl -fsSL https://get.llmsysmanager.com/install.sh) --mode 5 -- --update"
# A python3 whose venvs hold a pip that does nothing, so no test needs the network. It loads the venv module first.
PYTHON = r"""
cat > /usr/local/bin/python3 <<'EOF'
#!/bin/bash
opt=(); if [ "$1" = -I ] && [ "$2" = -m ]; then opt=(-I); shift; fi
if [ "$1 $2" = "-m venv" ] && [ "$3" != --help ]; then
  /usr/bin/python3 "${opt[@]}" -m venv --help >/dev/null || exit 1
  mkdir -p "$3/bin" && printf '#!/bin/sh\necho "$*" >> /tmp/pip\n' > "$3/bin/pip" && chmod 755 "$3/bin/pip"
  exit
fi
exec /usr/bin/python3 "${opt[@]}" "$@"
EOF
chmod 755 /usr/local/bin/python3
"""
# An installed agent that belongs to svc, with the unit and the sudo rules of an earlier install.
HOST = PYTHON + r"""
D=/opt/llm-systems-agent
as_svc() { runuser -u svc -- "$@"; }
mkdir $D
chown svc:svc $D
as_svc mkdir -p $D/data $D/venv/bin $D/state
printf '#!/bin/sh\nexit 0\n' | as_svc tee $D/venv/bin/pip >/dev/null
as_svc chmod 755 $D/venv/bin/pip
printf 'AGENT_ROLE: auto\nLLAMA_ENABLED: false\nVLLM_AUTODETECT: false\n' | as_svc tee $D/agent_config.yaml >/dev/null
printf '[Service]\nUser=svc\n' > /etc/systemd/system/llm-systems-agent.service
cp /repo/agent/install/llm-systems-agent.sudoers.tmpl /etc/sudoers.d/llm-systems-agent
update() { bash /repo/agent/install/install.sh --update --own-source "$@"; }
"""
# What must not change outside the agent's folder: every file's owner, mode and content under /srv and /etc/keep.
WATCH = r"""
mkdir -p /srv/other /etc/keep
echo text > /srv/other/file; echo keep > /etc/keep/file
chmod 640 /srv/other/file
seen() { find /srv /etc/keep /etc/passwd /etc/pam.d -printf '%p %u %m %n\n' | sort; find /srv /etc/keep /etc/passwd -type f -exec md5sum {} + | sort; }
seen > /tmp/before
"""
# Goes to the agent's folder, which has modules with the names of python's own; they write down when they are loaded.
MODULES = r"""
: > /tmp/loaded; chmod 666 /tmp/loaded
for m in venv json re logging argparse tempfile shutil subprocess socket ssl hashlib http urllib tomllib yaml; do
  echo "open('/tmp/loaded', 'a').write('$m ')" | runuser -u svc -- tee $D/$m.py >/dev/null
done
cd $D
"""
UNCHANGED = "seen > /tmp/after; diff /tmp/before /tmp/after\n"


def _ok(script: str) -> str:
    r = box('bad() { echo "check failed in line ${BASH_LINENO[0]}: $(sed -n "${BASH_LINENO[0]}p" /run/script)" >&2; exit 1; }\n' + script)
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-4000:]
    return r.stdout


# ---- the install script ----

def test_update_over_files_an_older_version_left_to_root():
    out = _ok(HOST + MODULES + r"""
mkdir -p $D/collectors/__pycache__ $D/providers $D/install/__pycache__ $D/src/agent/old $D/logs $D/state $D/venv/lib
echo x | tee $D/collectors/__pycache__/a.pyc $D/providers/gone.py $D/install/__pycache__/a.pyc $D/src/agent/old/a \
  $D/llm-systems-agent.py $D/_utils.py.new $D/logs/a.log $D/state/s.json $D/venv/lib/x.py $D/data/token >/dev/null
mkdir $D/bench.new; echo x > $D/bench.new/a
chown -R root:root $D
chmod 600 $D/agent_config.yaml $D/data/token
chmod 700 $D/collectors $D/data
update
[ ! -s /tmp/loaded ] || bad
echo "NOT_SVC=$(find $D ! -user svc | tr '\n' ' ')"
[ -z "$(find $D ! -user svc)" ] || bad
[ ! -e $D/providers/gone.py ] && [ ! -e $D/bench.new ] && [ ! -e $D/_utils.py.new ] && [ -z "$(ls -A $D/src)" ] || bad
cmp $D/llm-systems-agent.py /repo/agent/llm-systems-agent.py || bad
cmp $D/providers/vllm.py /repo/agent/providers/vllm.py || bad
cmp $D/install/detect_vllm.py /repo/agent/install/detect_vllm.py || bad
grep -q '^AGENT_ROLE:.*auto' $D/agent_config.yaml && grep -q '^LLM_SYSTEMS\|^MANAGER_URL' $D/agent_config.yaml || bad
[ "$(ls $D/agent_config.yaml.*.bak | wc -l)" = 1 ] || bad
as_svc test -r $D/data/token && as_svc test -w $D/agent_config.yaml || bad
[ "$(stat -c '%U %a' $D/state)" = 'svc 750' ] || bad
[ "$(stat -c %U /usr/local/sbin/llm-svcconfig-apply /etc/sudoers.d/llm-systems-agent /etc/systemd/system/llm-systems-agent.service | sort -u)" = root ] || bad
""")
    assert "NOT_SVC=\n" in out and "agent code refreshed" in out


@pytest.mark.parametrize("layout", [
    "ln -sfn /srv/other $D/state.l && rm -rf $D/state && mv -T $D/state.l $D/state",
    "rm -rf $D/data && ln -s /srv/other $D/data",
    "ln -s /srv/other $D/src",
    "mkdir -p $D/src && ln -s /srv/other $D/src/agent",
    "ln -s /srv/other $D/install",
    "ln -s /srv/other $D/collectors",
    "ln -s /srv/other $D/providers.new",
    "ln -s /etc/keep/file $D/_utils.py.new && ln -s /etc/keep/file $D/llm-systems-agent.py",
    "mkdir $D/data/enrollment-secret.d && ln -s /etc/keep/file $D/data/enrollment-secret",
    "mv $D/agent_config.yaml $D/c && cat $D/c > /tmp/svc.yaml && ln -s /tmp/svc.yaml $D/agent_config.yaml",
    "rm -rf $D/venv && ln -s /srv/other $D/venv",
    "mkdir -p $D/logs && ln -s /srv/other/file $D/logs/file"])
def test_update_changes_the_agents_folder_only(layout):
    _ok(HOST + WATCH + f"as_svc env D=$D bash -c '{layout}'\n"
        + "update --enrollment-secret s3cret >/tmp/log 2>&1 || echo stopped\n" + UNCHANGED)


def test_update_leaves_a_file_with_a_second_name_elsewhere_to_its_owner():
    _ok(HOST + WATCH + "mkdir /opt/other; echo mine > /opt/other/file; ln /opt/other/file $D/linked\n"
        "update >/tmp/log\n[ \"$(stat -c %U /opt/other/file)\" = root ] || bad\n" + UNCHANGED)


SERVE = r"""
python3 - <<'EOF' &
import http.server
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        body = b'{"agents": []}'
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
http.server.HTTPServer(("127.0.0.1", 59137), H).serve_forever()
EOF
for _ in $(seq 50); do curl -s -o /dev/null http://127.0.0.1:59137/ && break; sleep 0.1; done
fresh() { bash /repo/agent/install/install.sh --user svc --manager-url http://127.0.0.1:59137 --description box \
            --role system_only --no-start --enrollment-secret s3cret "$@"; }
D=/opt/llm-systems-agent
"""


def test_update_that_fetches_the_code_from_the_manager():
    _ok(HOST + r"""
mkdir -p /tmp/t; cp -r /repo/agent/. /tmp/t/agent; echo '# fetched' >> /tmp/t/agent/providers/vllm.py
echo '# CHANGED' >> /tmp/t/agent/install/llm-svcconfig-apply.sh.tmpl
tar -C /tmp/t --exclude=agent/venv -czf /tmp/agent.tgz agent
python3 - <<'EOF' &
import http.server
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        body = open("/tmp/agent.tgz", "rb").read() if self.headers.get("Authorization") == "Bearer tok" else b""
        self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
http.server.HTTPServer(("127.0.0.1", 59138), H).serve_forever()
EOF
for _ in $(seq 50); do curl -s -o /dev/null http://127.0.0.1:59138/ && break; sleep 0.1; done
echo 'MANAGER_URL: "http://127.0.0.1:59138"' | as_svc tee -a $D/agent_config.yaml >/dev/null
echo tok | as_svc tee $D/data/token >/dev/null
mkdir -p $D/src/agent/old $D/src/.git; echo x > $D/src/.git/x   # left by an older version, owned by root
chmod 700 $D/src
export LLMSYS_ALLOW_INSECURE_UPDATE=1
bash /repo/agent/install/install.sh --update
tail -1 $D/providers/vllm.py | grep -q '^# fetched' || bad
! grep -q CHANGED /usr/local/sbin/llm-svcconfig-apply || bad
[ -z "$(find $D ! -user svc)" ] && [ -z "$(ls -A $D/src)" ] || bad
# The token file is read as the agent's user.
echo tok > /srv/other-token; chmod 600 /srv/other-token
sed -i 's|^# TOKEN_FILE:.*|TOKEN_FILE: /srv/other-token|' $D/agent_config.yaml
if bash /repo/agent/install/install.sh --update 2>/tmp/err; then bad; fi
grep -q 'token file not readable: /srv/other-token' /tmp/err || bad
sed -i '/^TOKEN_FILE:/d' $D/agent_config.yaml
# Code that needs a newer installer is not installed.
sed -i 's/WRAPPER_MIN_VERSION=.*/WRAPPER_MIN_VERSION=99/' /tmp/t/agent/install/llm-svcconfig-apply.sh.tmpl
echo '# newer' >> /tmp/t/agent/providers/vllm.py
tar -C /tmp/t -czf /tmp/agent.tgz agent
cp /etc/sudoers.d/llm-systems-agent /tmp/rules
if bash /repo/agent/install/install.sh --update 2>/tmp/err; then bad; fi
grep -q 'this installer is older' /tmp/err && grep -q 'new code is in /opt/llm-systems-agent/src' /tmp/err || bad
! grep -q newer $D/providers/vllm.py && cmp /tmp/rules /etc/sudoers.d/llm-systems-agent || bad
""")


def test_an_installer_inside_the_agents_folder_names_the_command_to_run():
    out = _ok(HOST + r"""
as_svc mkdir -p $D/src/agent
tar -C /repo/agent --exclude=./venv --exclude=./tests -cf - . | as_svc tar -C $D/src/agent -xf -
ln -s $D/src/agent /srv/agent
state() { find $D /etc /usr/local -printf '%p %u %m %n %T@\n' | sort; }
state > /tmp/before
for i in "$D/src/agent --update --no-pull --skip-service-restart" "/srv/agent --update --no-pull" \
         "$D/src/agent --user svc --manager-url http://192.0.2.1:5000 --role system_only --no-start"; do
  if bash ${i%% *}/install/install.sh ${i#* } >/tmp/log 2>&1; then bad; fi
  cat /tmp/log; state > /tmp/after; diff /tmp/before /tmp/after || bad
done
bash $D/src/agent/install/install.sh --help >/dev/null
# The next run of the updater uses the installer of the source tree.
update --skip-service-restart
cmp $D/providers/vllm.py /repo/agent/providers/vllm.py || bad
as_svc mkdir -p $D/src/agent
tar -C /repo/agent --exclude=./venv --exclude=./tests -cf - . | as_svc tar -C $D/src/agent -xf -
as_svc bash $D/src/agent/install/install.sh --update --no-pull --from-self-update
""")
    assert out.count(ROOT_UPDATE) == 3


def test_a_folder_the_caller_cannot_enter_is_not_the_installers():
    src = (REPO / "agent/install/install.sh").read_text()
    m = re.search(r'^_agent_dir=.*?^fi\n', src, re.S | re.M)
    out = _ok(r"""
mkdir -p /srv/closed/src /srv/tree/install; chmod 700 /srv/closed
cat > /srv/check.sh <<'SH'
set -euo pipefail
DO_UNINSTALL=false FROM_SELF_UPDATE=false SUDO=sudo INSTALL_DIR=/srv/closed INSTALLER_DIR=$1
""" + m.group(0) + r"""
echo passed
SH
chmod 755 /srv /srv/tree /srv/tree/install; chmod 644 /srv/check.sh
runuser -u svc -- bash /srv/check.sh /srv/tree/install
if bash /srv/check.sh /srv/closed/src; then bad; fi
""")
    assert out.count("passed") == 1


def test_a_mac_gives_the_agents_user_its_folder():
    out = _ok(r"""
D=/opt/llm-systems-agent; mkdir -p $D/data/deep /srv/other; echo x > $D/data/deep/a; echo x > "$D/-n o"; ln -s /srv/other $D/l
echo x > /srv/file; ln /srv/file $D/data/two; echo x > $D/mine; chown svc:svc $D/mine
eval "$(sed -n '/^_prepare_install_dir() {/,/^}/p' /repo/agent/install/install.sh)"
AGENT_OS=macos SUDO='' INSTALL_DIR=$D USER_ARG=svc USER_GROUP=svc
_prepare_install_dir
echo "LEFT=$(find $D ! -user svc | tr '\n' ' ')"
[ "$(stat -c %U /srv/other /srv/file | sort -u)" = root ] || bad
""")
    assert "LEFT=/opt/llm-systems-agent/data/two \n" in out


def test_fresh_install_and_a_second_run_leave_everything_to_the_agents_user():
    _ok(PYTHON + SERVE + "mkdir $D; chown svc:svc $D\n" + MODULES + r"""
fresh
[ ! -s /tmp/loaded ] || bad
check() {
  find $D ! -user svc; [ -z "$(find $D ! -user svc)" ] || bad
  cmp $D/llm-systems-agent.py /repo/agent/llm-systems-agent.py; cmp $D/bench/speed_bench.py /repo/agent/bench/speed_bench.py || bad
  grep -q '^AGENT_USER: *"svc"' $D/agent_config.yaml && grep -q '^MANAGER_URL: *"http://127.0.0.1:59137"' $D/agent_config.yaml || bad
  [ "$(cat $D/data/enrollment-secret)" = s3cret ] && [ "$(stat -c '%U %a' $D/data/enrollment-secret)" = 'svc 600' ] || bad
  [ "$(stat -c %a $D/agent_config.yaml $D/install/detect_llama.py | sort -u)" = 644 ] || bad
  [ -d $D/src ] && [ -d $D/logs ] || bad
}
check
chown -R root:root $D; chmod -R go= $D; rm -rf $D/agent_config.yaml
fresh
check
""")


def test_fresh_install_changes_the_agents_folder_only():
    _ok(PYTHON + SERVE + WATCH + r"""
mkdir $D; chown svc:svc $D
runuser -u svc -- bash -c 'cd /opt/llm-systems-agent; ln -s /etc/keep/new agent_config.yaml; ln -s /srv/other data
  ln -s /srv/other providers; ln -s /srv/other/file _utils.py; ln -s /srv/other src'
fresh >/tmp/log 2>&1 || echo stopped
""" + UNCHANGED)


# ---- the .deb and .rpm scripts ----

PACKAGE = r"""
export LLMSYS_TEST_ROOT=/t
sed -i 's/^other:x:501:501/llmsys:x:501:501/' /etc/passwd; sed -i 's/^other:/llmsys:/' /etc/group
D=/t/opt/llm-systems-agent
unpack() {  # as dpkg and rpm do: every packaged file is new and belongs to root
  mkdir -p $D/install /t/usr/share/llm-systems-agent /t/run /t/etc/systemd/system
  for f in detect_llama.py detect_lms.py detect_vllm.py; do
    install -m 644 /repo/agent/install/$f $D/install/$f; install -m 644 /repo/agent/install/$f /t/usr/share/llm-systems-agent/$f
  done
  install -m 644 /repo/agent/install/llm-svcconfig-apply.sh.tmpl /repo/agent/install/llm-systems-agent.sudoers.tmpl \
    /repo/agent/agent_config.yaml.example /t/usr/share/llm-systems-agent/
  install -m 644 /repo/agent/agent_config.yaml.example $D/agent_config.yaml.example
  printf '#!/bin/sh\nid -un >> /tmp/version-as\necho v2026.01.01-1\n' > $D/.new; chmod 755 $D/.new; mv $D/.new $D/llm-systems-agent
}
chmod 1777 /tmp; : > /tmp/version-as; chmod 666 /tmp/version-as
set +u +o pipefail   # the maintainer scripts run under set -e only
. /repo/tools/packaging/agent/scripts/common.sh
owners() { [ -z "$(find $D -path $D/install -prune -o ! -user "$1" -print)" ] && [ -z "$(find $D/install ! -user root)" ]; }
"""


def test_package_install_upgrade_and_purge():
    _ok(PACKAGE + r"""
unpack
LLMSYS_CFG_MANAGER_URL=http://192.0.2.1:5000 LLMSYS_CFG_ENROLLMENT_SECRET=s3cret llmsys_agent_configure ""
owners llmsys || bad
[ "$(stat -c '%U %G %a' $D/agent_config.yaml)" = 'llmsys llmsys 640' ] && grep -q 'MANAGER_URL: *"http://192.0.2.1:5000"' $D/agent_config.yaml || bad
[ "$(stat -c '%U %a' $D/data)" = 'llmsys 750' ] && [ "$(stat -c '%U %a' $D/data/enrollment-secret)" = 'llmsys 600' ] || bad
grep -q '^adopted=0' $D/.llmsys-package-state && [ -s /t/etc/sudoers.d/llm-systems-agent ] || bad
# An upgrade with files an older package left to root.
echo old > $D/data/token; echo b > $D/.self-update.bak.1; mkdir $D/logs; echo l > $D/logs/a
chown -R root:root $D/data $D/logs $D/.self-update.bak.1 $D/.llmsys-package-state; chmod 600 $D/data/token
llmsys_agent_drop_install_link; llmsys_agent_stash_prev_version; unpack; llmsys_agent_configure 1
owners llmsys || bad
runuser -u llmsys -- cat $D/data/token
[ "$(sort -u /tmp/version-as)" = llmsys ] || bad
llmsys_agent_remove_generated
[ ! -e $D/.self-update.bak.1 ] || bad
llmsys_agent_scoped_purge
[ ! -e $D ] || bad
""")


def test_package_adopts_an_install_that_belongs_to_root():
    _ok(PACKAGE + r"""
mkdir -p $D
printf 'MANAGER_URL: "http://192.0.2.99:5000"\n' > $D/agent_config.yaml
unpack; llmsys_agent_configure ""
owners llmsys || bad
grep -q '192.0.2.99' $D/agent_config.yaml && grep -q '^adopted=1' $D/.llmsys-package-state || bad
llmsys_agent_remove_generated; llmsys_agent_scoped_purge
[ -f $D/agent_config.yaml ] && [ ! -e $D/.llmsys-package-state ] || bad
""")


def test_package_that_runs_as_the_servers_own_user():
    _ok(PACKAGE + r"""
sed -i '/^llmsys:/d' /etc/passwd /etc/group
unpack; LLMSYS_RUN_USER_DEFAULT=svc llmsys_agent_configure ""
owners svc || bad
grep -q '^User=svc' /t/etc/systemd/system/llm-systems-agent.service.d/user.conf || bad
( . /repo/tools/packaging/agent/scripts/common.sh
  llmsys_agent_stash_prev_version; unpack; echo b > $D/.self-update.bak.1; llmsys_agent_configure 1; owners svc || bad
  llmsys_agent_remove_generated; [ ! -e $D/.self-update.bak.1 ] || bad )
[ "$(sort -u /tmp/version-as)" = svc ] || bad
""")


@pytest.mark.parametrize("layout", [
    "rm -rf data; ln -s /srv/other data", "mv install i; ln -s /srv/other install", "mv install i; mkdir install; ln -s /srv/other/file install/x",
    "rm -f .llmsys-package-state; ln -s /srv/other/new .llmsys-package-state",
    "rm -f agent_config.yaml; ln -s /srv/other/new agent_config.yaml", "ln -s /srv/other logs; ln -s /srv/other/file x",
    "rm -f data/enrollment-secret; ln -s /etc/keep/file data/enrollment-secret"])
def test_package_upgrade_changes_the_agents_folder_only(layout):
    _ok(PACKAGE + WATCH + "unpack; llmsys_agent_configure ''\n"
        + f"runuser -u llmsys -- bash -c 'cd /t/opt/llm-systems-agent; {layout}'\n"
        + r"""
( set -e; llmsys_agent_drop_install_link; llmsys_agent_stash_prev_version; unpack
  LLMSYS_CFG_ENROLLMENT_SECRET=new llmsys_agent_configure 1 ) >/tmp/log 2>&1 || echo stopped
""" + UNCHANGED + "[ ! -L $D/install ] || bad\n")


# ---- the build script rule ----

CHECKS = {
    "root only": "", "file for a group": "chmod 775 $B/build.sh", "file for others": "chmod 757 $B/build.sh",
    "file of the agent": "chown svc $B/build.sh", "folder of the agent": "chown svc $B", "folder for a group": "chmod 775 $B",
    "folder above for others": "chmod 1777 /srv/a", "missing": "rm $B/build.sh", "a folder": "rm $B/build.sh; mkdir $B/build.sh",
    "link to a safe file": "mv $B/build.sh /srv/real.sh; ln -s /srv/real.sh $B/build.sh",
    "relative link to a safe file": "mv $B/build.sh /srv/real.sh; ln -s ../../real.sh $B/build.sh",
    "link to a file of svc": "mv $B/build.sh /home/svc/b.sh; ln -s /home/svc/b.sh $B/build.sh",
    "folder is a safe link": "mv $B /srv/b2; ln -s /srv/b2 $B",
    "folder by way of a link of svc": "mv $B /srv/b2; runuser -u svc -- ln -s /srv/b2 /home/svc/l; ln -s /home/svc/l $B",
    "link of the agent": "mv $B /srv/b2; ln -s /srv/b2 $B; chown -h svc $B", "link loop": "rm $B/build.sh; ln -s build.sh $B/build.sh"}
SAFE = ("root only", "link to a safe file", "relative link to a safe file", "folder is a safe link")


def test_the_build_script_must_be_changeable_by_root_only():
    steps = "".join(
        f"( rm -rf /srv/a /srv/b2 /srv/real.sh /home/svc/*; mkdir -p $B; echo x > $B/build.sh; chmod 755 $B/build.sh; {how}\n"
        f"  if $CHECK $B/build.sh; then echo '{name}=yes'; else echo '{name}=no'; fi )\n" for name, how in CHECKS.items())
    out = _ok("B=/srv/a/b\nchmod 755 /home/svc /srv\nSUDO=''\n"
              "eval \"$(sed -n '/^_only_root_can_change() {/,/^}/p' /repo/agent/install/install.sh)\"\n"
              ". /repo/tools/packaging/agent/scripts/common.sh\nset -e\n"
              + "".join(f"CHECK={c}\n{steps}" for c in ("_only_root_can_change", "llmsys_agent_only_root_can_change")))
    want = [f"{name}={'yes' if name in SAFE else 'no'}" for name in CHECKS]
    assert out.splitlines() == want * 2


@pytest.mark.parametrize("script,owner,rule,says", [
    ("present", "root", True, False), ("present", "svc", False, True), ("missing", "root", False, False)])
def test_the_rule_for_the_build_script(script, owner, rule, says):
    # The box's /usr belongs to nobody, so the script is looked for under /srv and the rules keep their own path.
    out = _ok(HOST + r"""
cp -r /repo/agent /srv/agent
sed -i 's|^BUILD_SCRIPT=.* #|BUILD_SCRIPT=/srv/llama/build-llama-cpp.sh #|' /srv/agent/install/install.sh
sed -i 's|/usr/local/llama-server/build|/srv/llama/build|' /srv/agent/install/llm-systems-agent.sudoers.tmpl /etc/sudoers.d/llm-systems-agent
mkdir /srv/llama
""" + (f"echo x > /srv/llama/build-llama-cpp.sh; chown -R {owner} /srv/llama\n" if script == "present" else "")
        + "bash /srv/agent/install/install.sh --update --own-source\necho RULES; cat /etc/sudoers.d/llm-systems-agent\n")
    log, rules = out.split("RULES\n", 1)
    assert ('/srv/llama/build-llama-cpp.sh "", \\\n' in rules) is rule
    assert "/usr/local/sbin/llm-svcconfig-apply \"\"\n" in rules and "daemon-reload, \\\n" in rules
    assert log.count("build script must belong to root") == says and ("chown root:root /srv/llama " in log) is says


def test_the_package_keeps_the_rule_only_for_a_script_of_root():
    _ok(PACKAGE + r"""
unpack; llmsys_agent_configure "" 2>/dev/null
S=/usr/local/llama-server/build-llama-cpp.sh
rules=/t/etc/sudoers.d/llm-systems-agent
! grep -q "$S" $rules || bad
mkdir -p /t/usr/local/llama-server; echo x > /t$S
llmsys_agent_install_privileges 2>/tmp/msg
grep -q "^ *$S \"\", " $rules && [ ! -s /tmp/msg ] || bad
chown llmsys /t/usr/local/llama-server
llmsys_agent_install_privileges 2>/tmp/msg
! grep -q "$S" $rules && grep -q 'LSA_LLAMA, LSA_PERF' $rules || bad
[ "$(grep -c 'build script must belong to root' /tmp/msg)" = 1 ] || bad
llmsys_agent_install_privileges 2>/tmp/msg
[ ! -s /tmp/msg ] || bad
""")
