#!/bin/bash
# Exercises the vLLM parts of agent/scripts/common.sh against a temp root.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../.." && pwd)"
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT
fails=0
ok() { echo "ok   $1"; }
bad() { echo "FAIL $1"; fails=$((fails + 1)); }

export LLMSYS_TEST_ROOT="$T/root"
mkdir -p "$T/root/opt/llm-systems-agent" "$T/root/usr/share/llm-systems-agent" "$T/root/run" "$T/root/etc/sudoers.d" "$T/root/usr/local/sbin"
A="$T/root/opt/llm-systems-agent"
S="$T/root/usr/share/llm-systems-agent"
cp "$REPO/agent/agent_config.yaml.example" "$A/"
cp "$REPO/agent/agent_config.yaml.example" "$S/"
cp "$REPO/agent/install/llm-svcconfig-apply.sh.tmpl" "$REPO/agent/install/llm-systems-agent.sudoers.tmpl" "$S/"
# shellcheck source=../agent/scripts/common.sh
. "$REPO/tools/packaging/agent/scripts/common.sh"
set +e
# Ownership and group changes need root; stub them for an unprivileged run.
chown() { :; }
id() { if [ "${1:-}" = -gn ]; then echo testgrp; else command id "$@"; fi; }
USERMOD_RC=0
usermod() { echo "usermod $*" >> "$T/calls"; return "$USERMOD_RC"; }
getent() { [ "$1 $2" = "group systemd-journal" ]; }
# Whether vllm.service exists on the fake host.
HAS_UNIT=1
systemctl() { [ "$1 $2" = "cat vllm.service" ] && [ "$HAS_UNIT" = 0 ]; }
# The detector's time limit, shortened to 5 s.
timeout() { shift 3; command timeout -k 1 5 "$@"; }
command -v visudo >/dev/null 2>&1 || visudo() { return 0; }

# Writes a fake detect_vllm.py that prints the real --sh lines for these Detection fields
# and logs its arguments; the next search counts as a new package run.
fake_detector() {
  LLMSYS_VLLM_SEARCH=""
  python3 -B - "$REPO/agent/install" "$1" > "$T/lines" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
import detect_vllm as dv
fields = eval(sys.argv[2])
said = fields.pop("identified", None)
print("\n".join(dv._sh_lines(dv.Detection(**fields))))
if said is not None:
    print("VLLM_DETECTED_IDENTIFIED=" + str(said).lower())
PY
  cat > "$S/detect_vllm.py" <<PY
import sys
print(*sys.argv[1:], file=open('$T/args', "a"))
said = dict(ln.rsplit(" ", 1) for ln in open('$T/runs').read().splitlines())
if sys.argv[1] == "--runs-vllm":
    print(said.get(sys.argv[2], "unknown"))
else:
    print(open('$T/lines').read())
PY
}

# Sets the detector's answers to --runs-vllm, one "SERVICE ANSWER" per argument; others are unknown.
runs() { if [ "$#" = 0 ]; then : > "$T/runs"; else printf '%s\n' "$@" > "$T/runs"; fi; }
runs

RUNNING="found=True, running=True, pid=42, process_user='vllm', unit='my-vllm.service', unit_user='vllm', port=8001, \
api_url='http://127.0.0.1:8001', stable_url=True, model='org/m', launch='direct'"

# Clears earlier results, then runs the detection; its messages go to $T/msg.
detect() {
  LLMSYS_CFG_VLLM_ENABLED="" LLMSYS_CFG_VLLM_API_URL="" LLMSYS_CFG_VLLM_SYSTEMD_UNIT=""
  rm -f "$LLMSYS_AGENT_CFG" "$T/calls"
  llmsys_agent_detect_vllm > "$T/msg" 2>&1
}

write_config_sets_vllm_keys() {
  rm -f "$LLMSYS_AGENT_CFG"
  LLMSYS_CFG_VLLM_ENABLED=true LLMSYS_CFG_VLLM_API_URL=http://127.0.0.1:8001 \
    LLMSYS_CFG_VLLM_SYSTEMD_UNIT=my-vllm.service llmsys_agent_write_config
  grep -q '^VLLM_ENABLED: true$' "$LLMSYS_AGENT_CFG" \
    && grep -q '^VLLM_API_URL: "http://127.0.0.1:8001"$' "$LLMSYS_AGENT_CFG" \
    && grep -q '^VLLM_SYSTEMD_UNIT: "my-vllm.service"$' "$LLMSYS_AGENT_CFG" || return 1
  rm -f "$LLMSYS_AGENT_CFG"
  LLMSYS_CFG_VLLM_ENABLED="" LLMSYS_CFG_VLLM_API_URL="" LLMSYS_CFG_VLLM_SYSTEMD_UNIT="" llmsys_agent_write_config
  grep -q '^VLLM_ENABLED: false$' "$LLMSYS_AGENT_CFG" && grep -q '^# VLLM_API_URL:' "$LLMSYS_AGENT_CFG" \
    && grep -q '^# VLLM_SYSTEMD_UNIT:' "$LLMSYS_AGENT_CFG"
}

detect_vllm_keeps_llama_user() {
  fake_detector "dict($RUNNING)"
  LLMSYS_RUN_USER_DEFAULT=llama
  detect
  [ "$LLMSYS_RUN_USER_DEFAULT" = llama ] && [ "$LLMSYS_CFG_VLLM_ENABLED" = true ] \
    && [ "$LLMSYS_CFG_VLLM_API_URL" = http://127.0.0.1:8001 ] \
    && [ "$LLMSYS_CFG_VLLM_SYSTEMD_UNIT" = my-vllm.service ] \
    && [ "$(cat "$T/msg")" = "llm-systems-agent: Found vLLM: port 8001, model org/m, service my-vllm.service, running" ] \
    || return 1
  LLMSYS_RUN_USER_DEFAULT=root; detect; [ "$LLMSYS_RUN_USER_DEFAULT" = vllm ] || return 1
  LLMSYS_RUN_USER_DEFAULT=""; detect; [ "$LLMSYS_RUN_USER_DEFAULT" = vllm ]
}

detect_vllm_never_proposes_root() {
  local u
  for u in root 0 1000 ''; do
    fake_detector "dict(dict($RUNNING), unit_user='$u', process_user='ana')"
    LLMSYS_RUN_USER_DEFAULT=""
    detect
    [ -z "$LLMSYS_RUN_USER_DEFAULT" ] && [ "$LLMSYS_CFG_VLLM_ENABLED" = true ] || return 1
  done
}

container_sets_url_no_unit() {
  fake_detector "dict(dict($RUNNING), container=True, unit='vllm-docker.service', unit_user='ana', port=8005, api_url='http://127.0.0.1:8005')"
  LLMSYS_RUN_USER_DEFAULT=""
  detect
  [ "$LLMSYS_CFG_VLLM_API_URL" = http://127.0.0.1:8005 ] && [ -z "$LLMSYS_CFG_VLLM_SYSTEMD_UNIT" ] \
    && [ -z "$LLMSYS_RUN_USER_DEFAULT" ] && grep -q ', in a container$' "$T/msg" || return 1
  # An address that can change is named in the summary and not saved.
  fake_detector "dict(found=True, running=True, container=True, port=8000, api_url='http://172.17.0.2:8000')"
  detect
  [ "$LLMSYS_CFG_VLLM_ENABLED" = true ] && [ -z "$LLMSYS_CFG_VLLM_API_URL" ] \
    && grep -q 'in a container (address not saved' "$T/msg" || return 1
  fake_detector "dict(found=True, running=True, container=True)"
  detect
  [ "$LLMSYS_CFG_VLLM_ENABLED" = true ] && [ -z "$LLMSYS_CFG_VLLM_API_URL" ] \
    && grep -q 'port unknown, model unknown, service none, in a container$' "$T/msg"
}

stopped_service_without_port() {
  fake_detector "dict(found=True, unit='my-vllm.service')"
  detect
  [ "$LLMSYS_CFG_VLLM_ENABLED" = true ] && [ -z "$LLMSYS_CFG_VLLM_API_URL" ] \
    && [ "$LLMSYS_CFG_VLLM_SYSTEMD_UNIT" = my-vllm.service ] \
    && grep -q 'port unknown, model unknown, service my-vllm.service, stopped$' "$T/msg"
}

needs_key_prints_one_line() {
  fake_detector "dict(dict($RUNNING), needs_key=True)"
  detect
  [ "$(grep -c 'VLLM_API_KEY' "$T/msg")" = 1 ] && [ "$(wc -l < "$T/msg")" = 2 ]
}

nothing_found_is_silent() {
  fake_detector "dict()"
  LLMSYS_RUN_USER_DEFAULT=""
  detect
  [ -z "$LLMSYS_CFG_VLLM_ENABLED" ] && [ -z "$LLMSYS_RUN_USER_DEFAULT" ] && [ ! -s "$T/msg" ]
}

hostile_values_run_nothing() {
  local u v="a'+chr(39)+'\"b\$(touch $T/pwned)\`touch $T/pwned\`\\n-x\\x1b]0;t\\x07"
  for u in "$v" -rf.service 'a b.service' 'x\n.service'; do
    fake_detector "dict(dict($RUNNING), model='$v', unit='$u')"
    detect
    [ "$LLMSYS_CFG_VLLM_ENABLED" = true ] || return 1
    [ ! -e "$T/pwned" ] && [ -z "$LLMSYS_CFG_VLLM_SYSTEMD_UNIT" ] && [ "$(wc -l < "$T/msg")" = 1 ] \
      && ! LC_ALL=C grep -q '[^[:print:]]' "$T/msg" || return 1
    llmsys_agent_write_config
    grep -q '^VLLM_ENABLED: true$' "$LLMSYS_AGENT_CFG" && grep -q '^# VLLM_SYSTEMD_UNIT:' "$LLMSYS_AGENT_CFG" || return 1
  done
}

# A broken, silent or slow detector, run under set -e, prints one line and changes nothing.
failed_detection_never_fails() {
  local body
  for body in 'import nope' 'def f(:' '' 'import time; time.sleep(60)' 'print("VLLM_DETECTED_FOUND=true"); raise SystemExit(3)'; do
    printf '%s\n' "$body" > "$S/detect_vllm.py"
    rm -f "$LLMSYS_AGENT_CFG"
    ( set -e; LLMSYS_CFG_VLLM_ENABLED=""; llmsys_agent_detect_vllm; echo "enabled=$LLMSYS_CFG_VLLM_ENABLED" ) > "$T/msg" 2>&1 || return 1
    [ "$(wc -l < "$T/msg")" = 2 ] && grep -q 'vLLM could not be checked' "$T/msg" && grep -q '^enabled=$' "$T/msg" || return 1
  done
  rm -f "$S/detect_vllm.py"
  ( set -e; LLMSYS_CFG_VLLM_ENABLED=""; llmsys_agent_detect_vllm ) > "$T/msg" 2>&1 && [ ! -s "$T/msg" ]
}

# With a config in place (upgrade, adopted install) nothing is detected or changed.
upgrade_leaves_settings_alone() {
  fake_detector "dict($RUNNING)"
  detect
  printf 'VLLM_ENABLED: false\n' > "$LLMSYS_AGENT_CFG"
  LLMSYS_CFG_VLLM_ENABLED="" LLMSYS_RUN_USER_DEFAULT=""
  llmsys_agent_detect_vllm > "$T/msg" 2>&1
  llmsys_agent_write_config
  [ -z "$LLMSYS_CFG_VLLM_ENABLED" ] && [ -z "$LLMSYS_RUN_USER_DEFAULT" ] && [ ! -s "$T/msg" ] \
    && [ "$(cat "$LLMSYS_AGENT_CFG")" = 'VLLM_ENABLED: false' ]
}

vllm_adds_journal_group() {
  rm -f "$T/calls"
  printf 'VLLM_ENABLED: true   # on\nVLLM_SYSTEMD_UNIT: "my-vllm.service"\n' > "$LLMSYS_AGENT_CFG"
  LLMSYS_RUN_USER=svcuser llmsys_agent_journal_access
  [ "$(cat "$T/calls")" = "usermod -aG systemd-journal svcuser" ] || return 1
  ( set -e; USERMOD_RC=1; llmsys_agent_journal_access ) > "$T/msg" 2>&1 && [ "$(wc -l < "$T/msg")" = 1 ]
}

no_vllm_no_journal_group() {
  rm -f "$T/calls" "$LLMSYS_AGENT_CFG"
  fake_detector "dict()"
  LLMSYS_CFG_VLLM_ENABLED="" llmsys_agent_write_config
  ( set -e; llmsys_agent_journal_access ) || return 1
  rm -f "$LLMSYS_AGENT_CFG"
  ( set -e; llmsys_agent_journal_access ) || return 1
  [ ! -e "$T/calls" ]
}

# An install over a config and an upgrade look for vLLM, but only when the config has not turned it off.
log_access_when_found() {
  local cfg want
  fake_detector "dict($RUNNING)"
  while IFS='|' read -r cfg want; do
    rm -f "$T/calls"
    printf '%s\n' "$cfg" > "$LLMSYS_AGENT_CFG"
    LLMSYS_CFG_VLLM_ENABLED=""
    ( set -e; llmsys_agent_journal_access ) > "$T/msg" 2>&1 || return 1
    [ "$( [ -e "$T/calls" ] && echo yes )" = "$want" ] && [ ! -s "$T/msg" ] \
      && [ "$(cat "$LLMSYS_AGENT_CFG")" = "$cfg" ] || return 1
  done <<'CASES'
AGENT_ROLE: auto|yes
VLLM_ENABLED: false|yes
VLLM_AUTODETECT: false|
VLLM_AUTODETECT: "False"|
VLLM_AUTODETECT: 'no'  # x|
VLLM_AUTODETECT: off|
VLLM_ENABLED: true|yes
CASES
  # On with detection off: vllm.service is there.
  HAS_UNIT=0
  # The shipped example, then both keys false, then on with detection off.
  for want in '' 'VLLM_AUTODETECT: false' "$(printf 'VLLM_AUTODETECT: false\nVLLM_ENABLED: true')"; do
    rm -f "$T/calls"
    case "$want" in
      *true) printf '%s\n' "$want" > "$LLMSYS_AGENT_CFG" ;;
      *) { cat "$A/agent_config.yaml.example"; printf '%s\n' "$want"; } > "$LLMSYS_AGENT_CFG" ;;
    esac
    grep -q '^VLLM_ENABLED: ' "$LLMSYS_AGENT_CFG" || return 1
    ( set -e; llmsys_agent_journal_access ) > "$T/msg" 2>&1 || return 1
    if [ "$want" = 'VLLM_AUTODETECT: false' ]; then [ ! -e "$T/calls" ] || return 1; else [ -e "$T/calls" ] || return 1; fi
  done
  HAS_UNIT=1
  rm -f "$T/calls"
  printf 'AGENT_ROLE: auto\n' > "$LLMSYS_AGENT_CFG"
  llmsys_agent_journal_access
  [ -e "$T/calls" ] || return 1
  rm -f "$T/calls"
  fake_detector "dict()"
  llmsys_agent_journal_access
  printf 'import time; time.sleep(60)\n' > "$S/detect_vllm.py"
  LLMSYS_VLLM_SEARCH=""
  ( set -e; llmsys_agent_journal_access ) > "$T/msg" 2>&1 || return 1
  [ ! -e "$T/calls" ] && [ ! -s "$T/msg" ]
}

# llama.cpp and LM Studio detection: a hang ends as nothing found, a numeric service user is not used.
other_detectors_are_limited() {
  printf 'import time; print("LLAMA_DETECTED_FOUND=true", flush=True); time.sleep(60)\n' > "$S/detect_llama.py"
  printf 'import time; print("LMS_DETECTED_FOUND=true", flush=True); time.sleep(60)\n' > "$S/detect_lms.py"
  LLMSYS_CFG_LLAMA_ENABLED="" LLMSYS_CFG_LMS_ENABLED=""
  llmsys_agent_detect_llama; llmsys_agent_detect_lms
  [ -z "$LLMSYS_CFG_LLAMA_ENABLED$LLMSYS_CFG_LMS_ENABLED" ] || return 1
  printf 'print("LLAMA_DETECTED_FOUND=true\\nLLAMA_DETECTED_UNIT_USER=1000")\n' > "$S/detect_llama.py"
  llmsys_agent_detect_llama
  [ "$LLMSYS_CFG_LLAMA_ENABLED" = true ] && [ -z "$LLMSYS_RUN_USER_DEFAULT" ] \
    && [ "$(grep -c 'timeout -k 5 30 python3 -I' "$REPO/tools/packaging/agent/scripts/common.sh")" = 5 ]
}

# Both ways the debconf script runs the llama.cpp detector have the limit.
debconf_detector_is_limited() {
  "$REPO/tools/packaging/render-debconf-config.sh" "$REPO/tools/packaging/agent/debconf/config" \
    "$REPO/agent/install/detect_llama.py" "$T/config" && sh -n "$T/config" \
    && [ "$(grep -c '^ *timeout -k 5 30 python3 -I ' "$T/config")" = 2 ]
}

FAKE="found=True, running=True, pid=42, process_user='ana', port=8000, api_url='http://127.0.0.1:8000', stable_url=True"

# A process that never answers is not saved and gives no log access; one that answers is saved only.
unanswered_process_does_not_count() {
  local more cfg
  for more in '' ', identified=False'; do
    fake_detector "dict($FAKE$more)"
    detect
    [ -z "$LLMSYS_CFG_VLLM_ENABLED$LLMSYS_CFG_VLLM_API_URL" ] && [ ! -s "$T/msg" ] || return 1
  done
  fake_detector "dict($FAKE, identified=True)"
  detect
  [ "$LLMSYS_CFG_VLLM_ENABLED" = true ] && [ "$LLMSYS_CFG_VLLM_API_URL" = http://127.0.0.1:8000 ] || return 1
  llmsys_agent_write_config
  llmsys_agent_journal_access
  for cfg in 'VLLM_ENABLED: false' 'VLLM_ENABLED: true'; do
    for more in "$FAKE" "$FAKE, identified=True" "$FAKE, container=True" "$FAKE, container=True, unit='d.service'"; do
      fake_detector "dict($more)"
      printf '%s\n' "$cfg" > "$LLMSYS_AGENT_CFG"
      ( set -e; llmsys_agent_journal_access ) || return 1
    done
  done
  [ ! -e "$T/calls" ]
}

# A service that is stopped or still loading counts.
quiet_service_counts() {
  local more
  for more in 'running=False' 'identified=False'; do
    fake_detector "dict(dict($RUNNING), $more)"
    detect
    [ "$LLMSYS_CFG_VLLM_SYSTEMD_UNIT" = my-vllm.service ] || return 1
    llmsys_agent_write_config
    llmsys_agent_journal_access
    [ -e "$T/calls" ] || return 1
  done
}

# Removes what an earlier package run left behind.
clean_host() {
  rm -rf "$LLMSYS_SUDOERS_FILE" "$LLMSYS_WRAPPER_FILE" "$LLMSYS_VLLM_WRAPPER_FILE" "$LLMSYS_AGENT_CFG" "$T/args" "$T/calls"
  LLMSYS_CFG_VLLM_ENABLED="" LLMSYS_CFG_VLLM_API_URL="" LLMSYS_CFG_VLLM_SYSTEMD_UNIT="" LLMSYS_VLLM_SEARCH=""
  export LLMSYS_VLLM_NEW_UNIT=""
  runs
  export VLLM_DETECTED_FOUND="" VLLM_DETECTED_UNIT="" VLLM_DETECTED_CONTAINER="" VLLM_DETECTED_IDENTIFIED=""
}

# The vLLM steps of a package run, in the order of the maintainer scripts, under set -e,
# over whatever config is there. Messages go to $T/msg.
package_run() {
  ( set -e
    export LLMSYS_RUN_USER=svcuser LLMSYS_VLLM_SEARCH=""
    llmsys_agent_detect_vllm
    llmsys_agent_write_config
    llmsys_agent_journal_access
    llmsys_agent_install_privileges ) > "$T/msg" 2>&1
}

# True when the sudoers fragment allows service $1, and only that one, for vLLM; it must be valid.
granted() {
  local v
  v="$(PATH="$PATH:/usr/sbin:/sbin"; type -P visudo)"
  [ -z "$v" ] || "$v" -cf "$LLMSYS_SUDOERS_FILE" >/dev/null 2>&1 || return 1
  grep -q 'NOPASSWD: LSA_LLAMA, LSA_PERF, LSA_VLLM$' "$LLMSYS_SUDOERS_FILE" || return 1
  [ "$(sed -n '/^Cmnd_Alias LSA_VLLM/,/""$/p' "$LLMSYS_SUDOERS_FILE" | sed -n 's/.*systemctl \([a-z]* [^,]*\),.*/\1/p')" \
    = "$(printf 'start %s\nstop %s\nrestart %s' "$1" "$1" "$1")" ]
}

# True when the vLLM helper is ours, complete and made for service $1.
helper_for() {
  grep -q "^UNIT_PATH='$LLMSYS_UNIT_ETC/$1'\$" "$LLMSYS_VLLM_WRAPPER_FILE" \
    && ! grep -q '__[A-Z_]*__' "$LLMSYS_VLLM_WRAPPER_FILE" && bash -n "$LLMSYS_VLLM_WRAPPER_FILE" \
    && [ "$(stat -c %a "$LLMSYS_VLLM_WRAPPER_FILE")" = 755 ]
}

# True when the llama rules are there and nothing at all for vLLM.
no_vllm_grant() {
  [ -f "$LLMSYS_SUDOERS_FILE" ] && [ -f "$LLMSYS_WRAPPER_FILE" ] && [ ! -e "$LLMSYS_VLLM_WRAPPER_FILE" ] \
    && ! grep -v '^#' "$LLMSYS_SUDOERS_FILE" | grep -qi vllm
}

SCRIPT_UNIT="dict(found=True, running=True, unit='run-model.service', unit_user='vllm', port=8001, launch='script')"

fresh_install_grants_found_service() {
  clean_host
  fake_detector "$SCRIPT_UNIT"
  package_run && granted run-model.service && helper_for run-model.service \
    && grep -q '^VLLM_SYSTEMD_UNIT: "run-model.service"$' "$LLMSYS_AGENT_CFG" \
    && [ "$(cat "$T/args")" = "--port 8000 --unit vllm.service --sh" ] || return 1
  # Stopped, and an install over a config that is already there.
  clean_host
  fake_detector "dict(found=True, unit='run-model.service')"
  package_run && granted run-model.service && helper_for run-model.service || return 1
  clean_host
  printf 'VLLM_ENABLED: false\n' > "$LLMSYS_AGENT_CFG"
  package_run && granted run-model.service && [ -e "$T/calls" ] && [ "$(cat "$T/args")" = "--port 8000 --unit vllm.service --sh" ]
}

upgrade_grants_service_from_config() {
  local name
  for name in '"my-vllm.service"' my-vllm "'my-vllm.service'  # mine"; do
    clean_host
    fake_detector "$SCRIPT_UNIT"
    runs "my-vllm.service yes"
    printf 'VLLM_ENABLED: true\nVLLM_SYSTEMD_UNIT: %s\n' "$name" > "$LLMSYS_AGENT_CFG"
    package_run && granted my-vllm.service && helper_for my-vllm.service \
      && [ "$(cat "$T/args")" = "--runs-vllm my-vllm.service" ] && [ ! -s "$T/msg" ] || return 1
  done
  # The named service also wins when vLLM is off and one is found, and with the search off.
  printf 'VLLM_ENABLED: false\nVLLM_SYSTEMD_UNIT: "my-vllm.service"\n' > "$T/off"
  printf 'VLLM_ENABLED: true\nVLLM_AUTODETECT: false\nVLLM_SYSTEMD_UNIT: "my-vllm.service"\n' > "$T/nosearch"
  for name in off nosearch; do
    clean_host
    runs "my-vllm.service yes"
    cp "$T/$name" "$LLMSYS_AGENT_CFG"
    package_run && granted my-vllm.service && helper_for my-vllm.service || return 1
  done
}

upgrade_grants_service_only_detector_finds() {
  local cfg
  fake_detector "$SCRIPT_UNIT"
  for cfg in 'VLLM_ENABLED: false' 'VLLM_ENABLED: true' 'AGENT_ROLE: auto'; do
    clean_host
    printf '%s\n' "$cfg" > "$LLMSYS_AGENT_CFG"
    package_run && granted run-model.service && helper_for run-model.service \
      && [ "$(cat "$T/args")" = "--port 8000 --unit vllm.service --sh" ] && [ "$(cat "$LLMSYS_AGENT_CFG")" = "$cfg" ] || return 1
  done
  # vLLM is on, the search finds nothing and vllm.service is installed.
  HAS_UNIT=0
  clean_host
  fake_detector "dict()"
  printf 'VLLM_ENABLED: true\n' > "$LLMSYS_AGENT_CFG"
  package_run && granted vllm.service && helper_for vllm.service
  cfg=$?
  HAS_UNIT=1
  return "$cfg"
}

nothing_granted_without_a_service() {
  local cfg more
  clean_host
  fake_detector "$SCRIPT_UNIT"
  HAS_UNIT=0
  printf 'VLLM_ENABLED: false\nVLLM_AUTODETECT: false\nVLLM_SYSTEMD_UNIT: "my-vllm.service"\n' > "$LLMSYS_AGENT_CFG"
  package_run && no_vllm_grant && [ ! -e "$T/args" ]
  cfg=$?
  HAS_UNIT=1
  [ "$cfg" = 0 ] || return 1
  for more in "container=True, unit='vllm-docker.service', api_url='http://127.0.0.1:8000', stable_url=True" \
              "identified=True" "identified=False"; do
    fake_detector "dict(found=True, running=True, port=8000, $more)"
    clean_host
    package_run && no_vllm_grant || return 1
    for cfg in 'VLLM_ENABLED: false' 'VLLM_ENABLED: true'; do
      clean_host
      printf '%s\n' "$cfg" > "$LLMSYS_AGENT_CFG"
      package_run && no_vllm_grant || return 1
    done
  done
}

bad_service_names_give_nothing() {
  local name
  fake_detector "dict()"
  for name in -rf.service 'a b.service' 'x, /bin/sh' '../x.service' '*.service' 'a.service, ALL' '%u.service' "\$(touch $T/pwned)"; do
    clean_host
    printf 'VLLM_ENABLED: true\nVLLM_SYSTEMD_UNIT: "%s"\n' "$name" > "$LLMSYS_AGENT_CFG"
    package_run && no_vllm_grant && [ "$(grep -c 'is not a plain service name' "$T/msg")" = 1 ] || return 1
    # A rule that is already there stays as it was.
    installed_grant my-vllm.service
    runs "my-vllm.service yes"
    package_run && granted my-vllm.service || return 1
  done
  for name in 'a b.service' '-x.service' 'x\\n.service' 'x,ALL.service'; do
    clean_host
    fake_detector "dict(found=True, unit='$name')"
    package_run && no_vllm_grant && grep -q 'is not a plain service name' "$T/msg" || return 1
  done
  [ ! -e "$T/pwned" ]
}

# Writes the sudoers fragment of an earlier install that allows vLLM service $1.
installed_grant() {
  rm -f "$LLMSYS_SUDOERS_FILE"
  llmsys_subst_tokens "$S/llm-systems-agent.sudoers.tmpl" \
    '${AGENT_USER}' svcuser '${LLAMA_UNIT}' llama_server.service '${VLLM_UNIT}' "$1" > "$LLMSYS_SUDOERS_FILE"
}

# True when the vLLM rule and helper are there for service $1, or both are gone when $1 is empty.
rights_are() {
  if [ -n "$1" ]; then granted "$1" && helper_for "$1"; else no_vllm_grant; fi
}

existing_grant_keeps_its_service() {
  local cfg said want
  for cfg in 'VLLM_ENABLED: false' 'VLLM_AUTODETECT: false'; do
    while IFS='|' read -r said want; do
      clean_host
      fake_detector "dict()"
      runs "my-vllm.service $said"
      printf '%s\n' "$cfg" > "$LLMSYS_AGENT_CFG"
      installed_grant my-vllm.service
      printf '# %s.\n' "$LLMSYS_PRIV_MARKER" > "$LLMSYS_VLLM_WRAPPER_FILE"
      package_run && rights_are "$want" || return 1
      if [ "$said" = yes ]; then [ ! -s "$T/msg" ]; else [ "$(grep -c WARNING "$T/msg")" = 1 ]; fi || return 1
    done <<'CASES'
yes|my-vllm.service
unknown|my-vllm.service
no|
CASES
  done
  # vllm.service is not asked about, and a service that is found takes over.
  clean_host
  fake_detector "dict()"
  printf 'VLLM_AUTODETECT: false\n' > "$LLMSYS_AGENT_CFG"
  installed_grant vllm.service
  package_run && rights_are vllm.service && [ ! -e "$T/args" ] || return 1
  fake_detector "$SCRIPT_UNIT"
  printf 'VLLM_ENABLED: false\n' > "$LLMSYS_AGENT_CFG"
  package_run && rights_are run-model.service
}

# A service only the config names is allowed when it runs vLLM. Answer for it | service allowed before | after.
config_service_must_run_vllm() {
  local said before after
  while IFS='|' read -r said before after; do
    clean_host
    fake_detector "dict()"
    runs "ssh.service $said" "my-vllm.service yes"
    printf 'VLLM_ENABLED: true\nVLLM_SYSTEMD_UNIT: "ssh.service"\n' > "$LLMSYS_AGENT_CFG"
    if [ -n "$before" ]; then
      installed_grant "$before"
      printf '# %s.\n' "$LLMSYS_PRIV_MARKER" > "$LLMSYS_VLLM_WRAPPER_FILE"
    fi
    package_run && rights_are "$after" && [ -e "$T/calls" ] || return 1
    case "$said" in
      yes) [ ! -s "$T/msg" ] ;;
      no) [ "$(grep -c WARNING "$T/msg")" = 1 ] && grep -q 'service ssh.service does not run vLLM' "$T/msg" ;;
      *) [ "$(grep -c WARNING "$T/msg")" = 1 ] && grep -q 'could not be checked' "$T/msg" ;;
    esac || return 1
  done <<'CASES'
yes||ssh.service
no||
unknown||
no|ssh.service|
unknown|ssh.service|ssh.service
yes|my-vllm.service|ssh.service
no|my-vllm.service|my-vllm.service
unknown|my-vllm.service|my-vllm.service
no|vllm.service|vllm.service
CASES
  # Found by the detector as well, over a config the agent can edit: still asked about.
  clean_host
  fake_detector "dict(found=True, unit='ssh.service')"
  runs "ssh.service no"
  printf 'VLLM_SYSTEMD_UNIT: "ssh.service"\n' > "$LLMSYS_AGENT_CFG"
  package_run && rights_are "" || return 1
  # No detector: nothing new, one warning.
  clean_host
  rm -f "$S/detect_vllm.py"
  printf 'VLLM_ENABLED: true\nVLLM_SYSTEMD_UNIT: "ssh.service"\n' > "$LLMSYS_AGENT_CFG"
  package_run && rights_are "" && [ "$(grep -c WARNING "$T/msg")" = 1 ]
}

# A search that hangs or breaks says so once, on an upgrade and on a fresh install, and drops nothing.
failed_search_warns_once() {
  local body fresh
  for body in 'import time; time.sleep(60)' 'import nope'; do
    for fresh in '' 1; do
      clean_host
      printf '%s\n' "$body" > "$S/detect_vllm.py"
      [ -n "$fresh" ] || { printf 'VLLM_ENABLED: false\n' > "$LLMSYS_AGENT_CFG"; installed_grant my-vllm.service; }
      # shellcheck disable=SC2317  # called by the package functions
      ( timeout() { shift 3; command timeout -k 1 1 "$@"; }; package_run ) \
        && [ "$(grep -c 'could not be checked' "$T/msg")" = 1 ] && [ "$(wc -l < "$T/msg")" = 1 ] || return 1
      if [ -n "$fresh" ]; then rights_are ""; else rights_are my-vllm.service; fi || return 1
    done
  done
}

# Whatever step fails, the vLLM rule and helper on disk name the same service or are both gone.
# shellcheck disable=SC2317  # the stubs are called by the package functions
rule_and_helper_stay_together() {
  clean_host
  fake_detector "$SCRIPT_UNIT"
  # The vLLM helper can't be staged: no rule on a fresh install, none left of an earlier service.
  ( mktemp() { case "${1:-}" in *llm-vllm-*) return 1 ;; esac; command mktemp "$@"; }; package_run ) || return 1
  rights_are "" && [ "$(grep -c WARNING "$T/msg")" = 1 ] || return 1
  clean_host
  printf 'VLLM_ENABLED: false\n' > "$LLMSYS_AGENT_CFG"
  installed_grant vllm.service
  package_run && rights_are run-model.service || return 1
  fake_detector "dict(found=True, unit='second.service')"
  ( mv() { case "$*" in *llm-vllm-*) return 1 ;; esac; command mv "$@"; }; package_run ) && rights_are "" || return 1
  # The llama helper can't be written: everything stays as it was.
  package_run && rights_are second.service || return 1
  fake_detector "$SCRIPT_UNIT"
  ( mv() { case "$*" in */llm-svcconfig-apply) return 1 ;; esac; command mv "$@"; }; package_run ) \
    && rights_are second.service && [ -f "$LLMSYS_WRAPPER_FILE" ] || return 1
  # The rules can't go live: the old rule keeps the helper of its own service, and a first install leaves nothing.
  ( mv() { case "$*" in *sudoers.d/llm-systems-agent) return 1 ;; esac; command mv "$@"; }; package_run ) \
    && rights_are second.service || return 1
  rm -f "$LLMSYS_SUDOERS_FILE" "$LLMSYS_WRAPPER_FILE" "$LLMSYS_VLLM_WRAPPER_FILE"
  ( mv() { case "$*" in *sudoers.d/llm-systems-agent) return 1 ;; esac; command mv "$@"; }; package_run ) \
    && [ -z "$(find "$T/root/etc/sudoers.d" "$T/root/usr/local/sbin" -name '*llm*')" ] || return 1
  # The vLLM helper fails, then the rules too: the old rule keeps its old helper.
  fake_detector "dict(found=True, unit='second.service')"
  package_run && rights_are second.service || return 1
  fake_detector "$SCRIPT_UNIT"
  ( mv() { case "$*" in *llm-vllm-*|*sudoers.d/llm-systems-agent) return 1 ;; esac; command mv "$@"; }; package_run ) \
    && rights_are second.service || return 1
  # The same when the rule should have been dropped.
  fake_detector "dict()"
  runs "second.service no"
  ( mv() { case "$*" in *sudoers.d/llm-systems-agent) return 1 ;; esac; command mv "$@"; }; package_run ) \
    && rights_are second.service || return 1
  # Nothing is left behind, and no step makes a file sudo would read.
  [ "$(find "$T/root/etc/sudoers.d" "$T/root/usr/local/sbin" -type f | wc -l)" = 3 ] || return 1
  fake_detector "dict()"
  ( sed() { find "$T/root/etc/sudoers.d" -name 'llm-systems-agent.*' >> "$T/staged"; command sed "$@"; }
    rm -f "$T/staged"; package_run ) && [ -e "$T/staged" ] && [ ! -s "$T/staged" ]
}

vllm_helper_only_ours() {
  clean_host
  fake_detector "$SCRIPT_UNIT"
  printf '#!/bin/sh\n' > "$LLMSYS_VLLM_WRAPPER_FILE"
  package_run && [ "$(cat "$LLMSYS_VLLM_WRAPPER_FILE")" = '#!/bin/sh' ] \
    && ! grep -q LSA_VLLM "$LLMSYS_SUDOERS_FILE" && [ -f "$LLMSYS_WRAPPER_FILE" ] \
    && grep -q 'not managed by this package' "$T/msg" || return 1
  llmsys_agent_remove_privileges
  [ -f "$LLMSYS_VLLM_WRAPPER_FILE" ] || return 1
  # A link is not followed.
  clean_host
  : > "$T/target"
  ln -s "$T/target" "$LLMSYS_VLLM_WRAPPER_FILE"
  package_run && [ -L "$LLMSYS_VLLM_WRAPPER_FILE" ] && [ ! -s "$T/target" ] || return 1
  clean_host
  package_run && helper_for run-model.service || return 1
  cp "$LLMSYS_VLLM_WRAPPER_FILE" "$LLMSYS_VLLM_WRAPPER_FILE.llmsys-old"
  llmsys_agent_remove_privileges
  [ ! -e "$LLMSYS_VLLM_WRAPPER_FILE" ] && [ ! -e "$LLMSYS_VLLM_WRAPPER_FILE.llmsys-old" ] && [ ! -e "$LLMSYS_SUDOERS_FILE" ]
}

detector_gets_saved_service_and_port() {
  local cfg want
  while IFS='|' read -r cfg want; do
    clean_host
    fake_detector "dict()"
    printf '%b\n' "$cfg" > "$LLMSYS_AGENT_CFG"
    package_run && [ "$(grep -v runs-vllm "$T/args")" = "$want --sh" ] || return 1
  done <<'CASES'
VLLM_ENABLED: false|--port 8000 --unit vllm.service
VLLM_API_URL: "http://127.0.0.1:8123/"\nVLLM_SYSTEMD_UNIT: mine|--port 8123 --unit mine.service
VLLM_API_URL: "http://host:8123/v1"  # x|--port 8123 --unit vllm.service
VLLM_API_URL: host:8123/v1/\nVLLM_SYSTEMD_UNIT:   # none|--port 8123 --unit vllm.service
VLLM_API_URL: "http://[::1]:8123/v1"|--port 8123 --unit vllm.service
VLLM_API_URL: "http://host/v1:99"|--port 8000 --unit vllm.service
VLLM_API_URL: http://host/v1  # x\nVLLM_SYSTEMD_UNIT: "-x y"|--port 8000 --unit vllm.service
CASES
}

# No detector, no systemctl, no temp file, a step that fails: a warning at most, never an error.
# shellcheck disable=SC2317  # the stubs are called by the package functions
privileges_never_fail_the_package() {
  clean_host
  rm -f "$S/detect_vllm.py"
  package_run && no_vllm_grant && [ ! -s "$T/msg" ] || return 1
  printf 'VLLM_ENABLED: true\n' > "$LLMSYS_AGENT_CFG"
  ( systemctl() { return 127; }; package_run ) && no_vllm_grant || return 1
  clean_host
  fake_detector "$SCRIPT_UNIT"
  ( mktemp() { return 1; }; package_run ) && [ ! -e "$LLMSYS_SUDOERS_FILE" ] && grep -q WARNING "$T/msg" || return 1
  ( sed() { [ "$1" != -i ] && command sed "$@"; }; LLMSYS_CFG_VLLM_ENABLED=""
    printf 'VLLM_AUTODETECT: false\n' > "$LLMSYS_AGENT_CFG"; package_run ) \
    && [ ! -e "$LLMSYS_SUDOERS_FILE" ] && grep -q WARNING "$T/msg" || return 1
  clean_host
  ( mv() { return 1; }; package_run ) && grep -q WARNING "$T/msg" && [ ! -e "$LLMSYS_SUDOERS_FILE" ]
}

# The real detector, run the way the package runs it, leaves no files behind.
real_detector_leaves_no_bytecode() {
  cp "$REPO/agent/install"/detect_*.py "$S/"
  detect
  [ ! -e "$S/__pycache__" ] && ! grep -q 'could not be checked' "$T/msg"
}

for t in write_config_sets_vllm_keys detect_vllm_keeps_llama_user detect_vllm_never_proposes_root \
         container_sets_url_no_unit stopped_service_without_port needs_key_prints_one_line nothing_found_is_silent \
         hostile_values_run_nothing failed_detection_never_fails upgrade_leaves_settings_alone \
         vllm_adds_journal_group no_vllm_no_journal_group log_access_when_found \
         unanswered_process_does_not_count quiet_service_counts \
         other_detectors_are_limited debconf_detector_is_limited \
         fresh_install_grants_found_service upgrade_grants_service_from_config \
         upgrade_grants_service_only_detector_finds nothing_granted_without_a_service bad_service_names_give_nothing \
         existing_grant_keeps_its_service config_service_must_run_vllm failed_search_warns_once \
         rule_and_helper_stay_together vllm_helper_only_ours detector_gets_saved_service_and_port \
         privileges_never_fail_the_package \
         real_detector_leaves_no_bytecode; do
  if "$t"; then ok "$t"; else bad "$t"; fi
done
[ "$fails" -eq 0 ]
