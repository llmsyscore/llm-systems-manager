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
mkdir -p "$T/root/opt/llm-systems-agent/install" "$T/root/etc/sudoers.d" "$T/root/usr/local/sbin"
A="$T/root/opt/llm-systems-agent"
cp "$REPO/agent/agent_config.yaml.example" "$A/"
cp "$REPO/agent/install/llm-svcconfig-apply.sh.tmpl" "$REPO/agent/install/llm-systems-agent.sudoers.tmpl" "$A/install/"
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

# Writes a fake detect_vllm.py that prints the real --sh lines for these Detection fields.
fake_detector() {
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
  printf 'print(open(%s).read())\n' "'$T/lines'" > "$A/install/detect_vllm.py"
}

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
    printf '%s\n' "$body" > "$A/install/detect_vllm.py"
    rm -f "$LLMSYS_AGENT_CFG"
    ( set -e; LLMSYS_CFG_VLLM_ENABLED=""; llmsys_agent_detect_vllm; echo "enabled=$LLMSYS_CFG_VLLM_ENABLED" ) > "$T/msg" 2>&1 || return 1
    [ "$(wc -l < "$T/msg")" = 2 ] && grep -q 'vLLM could not be checked' "$T/msg" && grep -q '^enabled=$' "$T/msg" || return 1
  done
  rm -f "$A/install/detect_vllm.py"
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
  LLMSYS_CFG_VLLM_ENABLED="" llmsys_agent_write_config
  ( set -e; llmsys_agent_journal_access ) || return 1
  rm -f "$LLMSYS_AGENT_CFG"
  ( set -e; llmsys_agent_journal_access ) || return 1
  [ ! -e "$T/calls" ]
}

# An upgrade looks for vLLM only for log access, and only when the config has not turned it off.
upgrade_gives_log_access_when_found() {
  local cfg want
  fake_detector "dict($RUNNING)"
  while IFS='|' read -r cfg want; do
    rm -f "$T/calls"
    printf '%s\n' "$cfg" > "$LLMSYS_AGENT_CFG"
    LLMSYS_CFG_VLLM_ENABLED=""
    ( set -e; llmsys_agent_journal_access upgrade ) > "$T/msg" 2>&1 || return 1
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
    ( set -e; llmsys_agent_journal_access upgrade ) > "$T/msg" 2>&1 || return 1
    if [ "$want" = 'VLLM_AUTODETECT: false' ]; then [ ! -e "$T/calls" ] || return 1; else [ -e "$T/calls" ] || return 1; fi
  done
  HAS_UNIT=1
  rm -f "$T/calls"
  printf 'AGENT_ROLE: auto\n' > "$LLMSYS_AGENT_CFG"
  llmsys_agent_journal_access ""
  fake_detector "dict()"
  llmsys_agent_journal_access upgrade
  printf 'import time; time.sleep(60)\n' > "$A/install/detect_vllm.py"
  ( set -e; llmsys_agent_journal_access upgrade ) > "$T/msg" 2>&1 || return 1
  [ ! -e "$T/calls" ] && [ ! -s "$T/msg" ]
}

# llama.cpp and LM Studio detection: a hang ends as nothing found, a numeric service user is not used.
other_detectors_are_limited() {
  printf 'import time; print("LLAMA_DETECTED_FOUND=true", flush=True); time.sleep(60)\n' > "$A/install/detect_llama.py"
  printf 'import time; print("LMS_DETECTED_FOUND=true", flush=True); time.sleep(60)\n' > "$A/install/detect_lms.py"
  LLMSYS_CFG_LLAMA_ENABLED="" LLMSYS_CFG_LMS_ENABLED=""
  llmsys_agent_detect_llama; llmsys_agent_detect_lms
  [ -z "$LLMSYS_CFG_LLAMA_ENABLED$LLMSYS_CFG_LMS_ENABLED" ] || return 1
  printf 'print("LLAMA_DETECTED_FOUND=true\\nLLAMA_DETECTED_UNIT_USER=1000")\n' > "$A/install/detect_llama.py"
  llmsys_agent_detect_llama
  [ "$LLMSYS_CFG_LLAMA_ENABLED" = true ] && [ -z "$LLMSYS_RUN_USER_DEFAULT" ] \
    && [ "$(grep -c 'timeout -k 5 30 python3 -I' "$REPO/tools/packaging/agent/scripts/common.sh")" = 3 ]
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
  llmsys_agent_journal_access ""
  for cfg in 'VLLM_ENABLED: false' 'VLLM_ENABLED: true'; do
    for more in "$FAKE" "$FAKE, identified=True" "$FAKE, container=True" "$FAKE, container=True, unit='d.service'"; do
      fake_detector "dict($more)"
      printf '%s\n' "$cfg" > "$LLMSYS_AGENT_CFG"
      ( set -e; llmsys_agent_journal_access upgrade ) || return 1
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
    llmsys_agent_journal_access ""
    [ -e "$T/calls" ] || return 1
  done
}

sudoers_do_not_depend_on_vllm() {
  local f
  for f in plain vllm; do
    rm -f "$LLMSYS_SUDOERS_FILE" "$LLMSYS_WRAPPER_FILE" "$LLMSYS_AGENT_CFG"
    [ "$f" = plain ] || printf 'VLLM_ENABLED: true\nVLLM_SYSTEMD_UNIT: "my-vllm.service"\n' > "$LLMSYS_AGENT_CFG"
    LLMSYS_RUN_USER=svcuser llmsys_agent_install_privileges 2>/dev/null
    cat "$LLMSYS_SUDOERS_FILE" "$LLMSYS_WRAPPER_FILE" > "$T/priv.$f" || return 1
  done
  cmp -s "$T/priv.plain" "$T/priv.vllm"
}

# The real detector, run the way the package runs it, leaves no files behind.
real_detector_leaves_no_bytecode() {
  cp "$REPO/agent/install"/detect_*.py "$A/install/"
  detect
  [ ! -e "$A/install/__pycache__" ] && ! grep -q 'could not be checked' "$T/msg"
}

for t in write_config_sets_vllm_keys detect_vllm_keeps_llama_user detect_vllm_never_proposes_root \
         container_sets_url_no_unit stopped_service_without_port needs_key_prints_one_line nothing_found_is_silent \
         hostile_values_run_nothing failed_detection_never_fails upgrade_leaves_settings_alone \
         vllm_adds_journal_group no_vllm_no_journal_group upgrade_gives_log_access_when_found \
         unanswered_process_does_not_count quiet_service_counts \
         other_detectors_are_limited debconf_detector_is_limited sudoers_do_not_depend_on_vllm \
         real_detector_leaves_no_bytecode; do
  if "$t"; then ok "$t"; else bad "$t"; fi
done
[ "$fails" -eq 0 ]
