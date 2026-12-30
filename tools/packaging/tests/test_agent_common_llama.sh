#!/bin/bash
# Exercises the llama parts of agent/scripts/common.sh against a temp root.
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
cp "$REPO/agent/agent_config.yaml.example" "$S/"
for f in detect_llama.py llm-svcconfig-apply.sh.tmpl llm-systems-agent.sudoers.tmpl; do
  cp "$REPO/agent/install/$f" "$S/"
done
# shellcheck source=../agent/scripts/common.sh
. "$REPO/tools/packaging/agent/scripts/common.sh"
set +e
# Ownership changes need root; stub them for an unprivileged run.
chown() { :; }
id() { if [ "${1:-}" = -gn ]; then echo testgrp; else command id "$@"; fi; }
if ! command -v visudo >/dev/null 2>&1; then
  visudo() { return 0; }
  echo "note visudo absent: validation stubbed"
fi
# A detector that finds no vLLM and answers --runs-llama from $T/runs, "SERVICE ANSWER" per line; others are unknown.
cat > "$S/detect_vllm.py" <<PY
import sys
said = dict(ln.rsplit(" ", 1) for ln in open('$T/runs').read().splitlines())
if sys.argv[1] == "--runs-llama":
    print(sys.argv[2], file=open('$T/asked', "a"))
    print(said.get(sys.argv[2], "unknown"))
else:
    print("VLLM_DETECTED_FOUND=false")
PY
printf 'llama-server.service yes\nmine.service yes\n' > "$T/runs"

write_config_sets_llama_keys() {
  rm -f "$LLMSYS_AGENT_CFG"
  LLMSYS_CFG_LLAMA_ENABLED=true LLMSYS_CFG_LLAMA_API_URL=http://127.0.0.1:9931 \
    LLMSYS_CFG_LLAMA_CONFIG_INI="$T/presets.ini" LLMSYS_CFG_LLAMA_SYSTEMD_UNIT=llama-server.service \
    llmsys_agent_write_config
  grep -q '^LLAMA_ENABLED: true$' "$LLMSYS_AGENT_CFG" \
    && grep -q '^LLAMA_API_URL: "http://127.0.0.1:9931"$' "$LLMSYS_AGENT_CFG" \
    && grep -q "^LLAMA_CONFIG_INI: \"$T/presets.ini\"\$" "$LLMSYS_AGENT_CFG" \
    && grep -q '^LLAMA_SYSTEMD_UNIT: "llama-server.service"$' "$LLMSYS_AGENT_CFG" \
    && grep -q '^# LLAMA_BIN:' "$LLMSYS_AGENT_CFG" || return 1
  rm -f "$LLMSYS_AGENT_CFG"
  llmsys_agent_write_config
  grep -q '^LLAMA_ENABLED: false$' "$LLMSYS_AGENT_CFG" && grep -q '^# LLAMA_API_URL:' "$LLMSYS_AGENT_CFG"
}

install_privileges_renders_and_validates() {
  rm -f "$LLMSYS_SUDOERS_FILE" "$LLMSYS_WRAPPER_FILE"
  LLMSYS_RUN_USER=svcuser LLMSYS_CFG_LLAMA_SYSTEMD_UNIT=llama-server.service llmsys_agent_install_privileges 2>/dev/null
  ! grep -q 'LSA_VLLM' "$LLMSYS_SUDOERS_FILE" && ! grep -v '^#' "$LLMSYS_SUDOERS_FILE" | grep -qi vllm || return 1
  [ -f "$LLMSYS_SUDOERS_FILE" ] && [ -f "$LLMSYS_WRAPPER_FILE" ] || return 1
  grep -q '^svcuser ALL=(root) NOPASSWD' "$LLMSYS_SUDOERS_FILE" \
    && grep -q ' restart llama-server.service' "$LLMSYS_SUDOERS_FILE" \
    && ! grep -q "\${" "$LLMSYS_SUDOERS_FILE" \
    && grep -q "^UNIT_PATH='$LLMSYS_UNIT_ETC/llama-server.service'\$" "$LLMSYS_WRAPPER_FILE" \
    && ! grep -q '__[A-Z_]*__' "$LLMSYS_WRAPPER_FILE" || return 1
  [ "$(stat -c %a "$LLMSYS_SUDOERS_FILE")" = 440 ] && [ "$(stat -c %a "$LLMSYS_WRAPPER_FILE")" = 755 ] || return 1
  if [ "$(command id -u)" = 0 ]; then
    [ "$(stat -c %U "$LLMSYS_WRAPPER_FILE")" = root ] || return 1
  fi
  llmsys_agent_remove_privileges
  [ ! -e "$LLMSYS_SUDOERS_FILE" ] && [ ! -e "$LLMSYS_WRAPPER_FILE" ]
}

install_privileges_defaults_unit_when_unconfigured() {
  rm -f "$LLMSYS_SUDOERS_FILE" "$LLMSYS_WRAPPER_FILE" "$LLMSYS_AGENT_CFG"
  LLMSYS_RUN_USER=svcuser LLMSYS_CFG_LLAMA_SYSTEMD_UNIT='' llmsys_agent_install_privileges 2>/dev/null
  [ -f "$LLMSYS_SUDOERS_FILE" ] && [ -f "$LLMSYS_WRAPPER_FILE" ] || return 1
  grep -q ' restart llama_server.service' "$LLMSYS_SUDOERS_FILE" \
    && grep -q "^UNIT_PATH='$LLMSYS_UNIT_ETC/llama_server.service'\$" "$LLMSYS_WRAPPER_FILE" || return 1
  llmsys_agent_remove_privileges
  [ ! -e "$LLMSYS_SUDOERS_FILE" ] && [ ! -e "$LLMSYS_WRAPPER_FILE" ]
}

stale_dropin_removed_for_missing_user() {
  mkdir -p "$(dirname "$LLMSYS_DROPIN_FILE")"
  printf '# %s.\n[Service]\nUser=nosuchuser-xyz\nGroup=x\n' "$LLMSYS_PRIV_MARKER" > "$LLMSYS_DROPIN_FILE"
  LLMSYS_RUN_USER=llmsys
  llmsys_agent_pick_user
  [ ! -e "$LLMSYS_DROPIN_FILE" ] && [ -z "$LLMSYS_USER_OVERRIDE" ] && [ "$LLMSYS_RUN_USER" = llmsys ]
}

config_unit_wins_over_detected() {
  rm -f "$LLMSYS_SUDOERS_FILE" "$LLMSYS_WRAPPER_FILE"
  printf 'LLAMA_SYSTEMD_UNIT: "mine.service"\n' > "$LLMSYS_AGENT_CFG"
  LLMSYS_RUN_USER=svcuser LLMSYS_CFG_LLAMA_SYSTEMD_UNIT=llama-server.service llmsys_agent_install_privileges 2>/dev/null
  grep -q ' restart mine.service' "$LLMSYS_SUDOERS_FILE" \
    && ! grep -q 'llama-server.service' "$LLMSYS_SUDOERS_FILE" \
    && grep -q "^UNIT_PATH='$LLMSYS_UNIT_ETC/mine.service'\$" "$LLMSYS_WRAPPER_FILE" || return 1
  llmsys_agent_remove_privileges
  rm -f "$LLMSYS_AGENT_CFG"
}

existing_vllm_grant_kept() {
  rm -f "$LLMSYS_SUDOERS_FILE" "$LLMSYS_WRAPPER_FILE" "$LLMSYS_AGENT_CFG"
  # shellcheck disable=SC2016  # literal template placeholders
  llmsys_subst_tokens "$S/llm-systems-agent.sudoers.tmpl" \
    '${AGENT_USER}' svcuser '${LLAMA_UNIT}' llama-server.service '${VLLM_UNIT}' vllm.service > "$LLMSYS_SUDOERS_FILE"
  grep -q 'LSA_VLLM' "$LLMSYS_SUDOERS_FILE" || return 1
  LLMSYS_RUN_USER=svcuser LLMSYS_CFG_LLAMA_SYSTEMD_UNIT=llama-server.service llmsys_agent_install_privileges 2>/dev/null
  grep -q '^Cmnd_Alias LSA_VLLM' "$LLMSYS_SUDOERS_FILE" \
    && grep -q 'NOPASSWD: LSA_LLAMA, LSA_PERF, LSA_VLLM$' "$LLMSYS_SUDOERS_FILE" \
    && grep -q ' restart vllm.service' "$LLMSYS_SUDOERS_FILE" || return 1
  llmsys_agent_remove_privileges
}

# Renders the config script as the build does and runs it with a logging
# confmodule shim and a fake python3 that must receive the embedded helper.
debconf_config_embeds_detector() {
  local d="$T/dc"
  mkdir -p "$d/bin"
  "$REPO/tools/packaging/render-debconf-config.sh" "$REPO/tools/packaging/agent/debconf/config" \
    "$REPO/agent/install/detect_llama.py" "$d/config" || return 1
  sh -n "$d/config" || return 1
  grep -q 'LLMSYS_DETECT_EOF' "$d/config" && grep -q 'def ' "$d/config" || return 1
  python3 -I - --sh < "$REPO/agent/install/detect_llama.py" >/dev/null 2>&1 || return 1
  cat > "$d/confmodule" <<'SHIM'
db_input() { echo "input $1 $2" >> "$LOG"; }
db_go() { :; }
db_get() { RET=""; }
db_fget() { RET=false; }
db_set() { echo "set $1 $2" >> "$LOG"; }
db_subst() { :; }
SHIM
  cat > "$d/bin/python3" <<'FAKE'
#!/bin/sh
[ "$2" = - ] && cat > "$LOG.stdin"
printf "LLAMA_DETECTED_FOUND=true\nLLAMA_DETECTED_HOST=0.0.0.0\nLLAMA_DETECTED_PORT=9931\nLLAMA_DETECTED_PRESETS_FILE=/p.ini\nLLAMA_DETECTED_UNIT=llama-server.service\n"
FAKE
  chmod +x "$d/bin/python3"
  python3 - "$d/config" "$d/confmodule" "$A" "$S" <<'PY'
import sys
c, m, a, s = sys.argv[1:5]
t = open(c).read()
t = t.replace("/usr/share/debconf/confmodule", m).replace("/opt/llm-systems-agent", a)
t = t.replace("/usr/share/llm-systems-agent", s)
open(c, "w").write(t)
PY
  rm -f "$S/detect_llama.py"
  LOG="$d/log" PATH="$d/bin:$PATH" sh "$d/config" || return 1
  grep -q '^set llm-systems-agent/llama-api-url http://127.0.0.1:9931$' "$d/log" \
    && grep -q '^set llm-systems-agent/llama-unit llama-server.service$' "$d/log" \
    && grep -q '^input medium llm-systems-agent/llama-presets-file$' "$d/log" \
    && grep -q 'def ' "$d/log.stdin"
  local rc=$?
  cp "$REPO/agent/install/detect_llama.py" "$S/"
  return $rc
}

# Writes the sudoers fragment of an earlier install that allows llama service $1.
installed_grant() {
  rm -f "$LLMSYS_SUDOERS_FILE"
  # shellcheck disable=SC2016  # literal template placeholders
  llmsys_subst_tokens "$S/llm-systems-agent.sudoers.tmpl" \
    '${AGENT_USER}' svcuser '${LLAMA_UNIT}' "$1" '${VLLM_UNIT}' vllm.service > "$LLMSYS_SUDOERS_FILE"
}

# True when the rules allow the three actions for llama service $1 only, and the helper is made for it.
llama_rights_are() {
  [ "$(sed -n '/^Cmnd_Alias LSA_LLAMA/,/daemon-reload/p' "$LLMSYS_SUDOERS_FILE" | sed -n 's/.*systemctl [a-z]* \([^,]*\),.*/\1/p')" \
    = "$(printf '%s\n%s\n%s' "$1" "$1" "$1")" ] \
    && grep -q "^UNIT_PATH='$LLMSYS_UNIT_ETC/$1'\$" "$LLMSYS_WRAPPER_FILE"
}

# Runs the privileges step under set -e, as a package does; messages go to $T/msg, asked services to $T/asked.
privileges() {
  rm -f "$LLMSYS_WRAPPER_FILE" "$T/asked"
  LLMSYS_RUN_USER=svcuser
  export LLMSYS_VLLM_SEARCH=""
  ( set -e; llmsys_agent_install_privileges ) > "$T/msg" 2>&1
}

# Answer for the named service | service allowed before | after | words in the warning.
named_service_must_run_llama_server() {
  local said before after words name=named.service
  cp "$T/runs" "$T/runs.old"
  while IFS='|' read -r said before after words; do
    printf '%s %s\n' "$name" "$said" > "$T/runs"
    for way in config answer; do
      rm -f "$LLMSYS_SUDOERS_FILE" "$LLMSYS_AGENT_CFG"
      LLMSYS_CFG_LLAMA_SYSTEMD_UNIT=""
      if [ "$way" = config ]; then printf 'LLAMA_SYSTEMD_UNIT: %s  # mine\n' "$name" > "$LLMSYS_AGENT_CFG"
      else LLMSYS_CFG_LLAMA_SYSTEMD_UNIT="$name"; fi
      if [ -n "$before" ]; then installed_grant "$before"; fi
      privileges && llama_rights_are "$after" && [ "$(cat "$T/asked")" = "$name" ] || return 1
      if [ -z "$words" ]; then [ ! -s "$T/msg" ]; else
        [ "$(grep -c WARNING "$T/msg")" = 1 ] && grep -q "service $name" "$T/msg" && grep -q "$words" "$T/msg"
      fi || return 1
    done
  done <<'CASES'
yes||named.service|
yes|old.service|named.service|
no||llama_server.service|start command, then run: sudo
no|named.service|llama_server.service|not recognized as running llama-server
missing|named.service|llama_server.service|After you add it, run: sudo
unknown||llama_server.service|could not be checked
unknown|named.service|named.service|stays as it was
unknown|old.service|old.service|stays as it was
unknown|llm-systems-agent.service|llama_server.service|stays as it was
CASES
  # The project's own service is not asked about.
  rm -f "$LLMSYS_SUDOERS_FILE" "$LLMSYS_AGENT_CFG"
  LLMSYS_CFG_LLAMA_SYSTEMD_UNIT=llama_server.service
  privileges && llama_rights_are llama_server.service && [ ! -e "$T/asked" ] && [ ! -s "$T/msg" ] || return 1
  # Without python3 nothing new is allowed.
  LLMSYS_CFG_LLAMA_SYSTEMD_UNIT="$name"
  # shellcheck disable=SC2317  # called by the package functions
  ( timeout() { return 127; }; privileges ) && llama_rights_are llama_server.service \
    && grep -q 'could not be checked' "$T/msg" || return 1
  LLMSYS_CFG_LLAMA_SYSTEMD_UNIT=""
  llmsys_agent_remove_privileges
  mv "$T/runs.old" "$T/runs"
}

update_command_fits_the_package() {
  mkdir -p "$T/root/var/lib/dpkg/info"
  : > "$T/root/var/lib/dpkg/info/llm-systems-agent.list"
  [ "$(llmsys_agent_root_update_cmd)" = 'sudo dpkg-reconfigure llm-systems-agent' ] || return 1
  rm -f "$T/root/var/lib/dpkg/info/llm-systems-agent.list"
  # The .rpm command runs the installed package's own script again, as an upgrade; no .rpm file or repository is needed.
  [ "$(llmsys_agent_root_update_cmd)" = "sudo bash -c \"\$(rpm -q --qf '%{POSTIN}' llm-systems-agent)\" update 2" ] || return 1
  mkdir -p "$T/cmd"
  printf '#!/bin/sh\nexec "$@"\n' > "$T/cmd/sudo"
  # shellcheck disable=SC2016  # written into the stub
  printf '#!/bin/sh\n[ "$*" = "-q --qf %%{POSTIN} llm-systems-agent" ] && cat "%s"\n' "$T/cmd/post" > "$T/cmd/rpm"
  chmod 0755 "$T/cmd/sudo" "$T/cmd/rpm"
  cat "$REPO/tools/packaging/agent/scripts/common.sh" - > "$T/cmd/post" <<'POST'
llmsys_agent_configure() { cat; echo "configure $1"; }
llmsys_agent_detect_llama() { :; }; llmsys_agent_detect_lms() { :; }; llmsys_agent_detect_vllm() { :; }
POST
  cat "$REPO/tools/packaging/agent/scripts/rpm/post" >> "$T/cmd/post"
  [ "$(PATH="$T/cmd:$PATH" bash -c "$(llmsys_agent_root_update_cmd)" </dev/null)" = 'configure upgrade' ]
}

# Without the example no config is written, and an empty one left by an earlier run is filled in.
config_is_written_whole_or_not_at_all() {
  local ex="$S/agent_config.yaml.example"
  rm -f "$LLMSYS_AGENT_CFG"
  mv "$ex" "$ex.away"
  ! ( set -e; llmsys_agent_write_config ) 2> "$T/msg" && [ ! -e "$LLMSYS_AGENT_CFG" ] && grep -q 'agent_config.yaml.example' "$T/msg" || return 1
  : > "$ex"
  ! ( set -e; llmsys_agent_write_config ) 2>/dev/null && [ ! -e "$LLMSYS_AGENT_CFG" ] || return 1
  mv "$ex.away" "$ex"
  : > "$LLMSYS_AGENT_CFG"
  ( set -e; llmsys_agent_write_config ) && grep -q '^LLAMA_ENABLED:' "$LLMSYS_AGENT_CFG" || return 1
  printf 'MINE: 1\n' > "$LLMSYS_AGENT_CFG"
  ( set -e; llmsys_agent_write_config ) && [ "$(cat "$LLMSYS_AGENT_CFG")" = 'MINE: 1' ] || return 1
  rm -f "$LLMSYS_AGENT_CFG"
}

# The scripts read their own copies, not the files of the same name in the agent's folder.
package_steps_use_their_own_copies() {
  local f
  mkdir -p "$A/install"
  for f in detect_llama.py detect_lms.py detect_vllm.py; do
    printf 'open("%s", "a").write("%s ")\n' "$T/ran" "$f" > "$A/install/$f"
  done
  for f in install/llm-svcconfig-apply.sh.tmpl install/llm-systems-agent.sudoers.tmpl agent_config.yaml.example; do
    printf '# CHANGED\n' > "$A/$f"
  done
  rm -f "$LLMSYS_SUDOERS_FILE" "$LLMSYS_AGENT_CFG"
  LLMSYS_RUN_USER=svcuser
  export LLMSYS_CFG_LLAMA_SYSTEMD_UNIT=llama-server.service
  ( set -e
    llmsys_agent_detect_llama; llmsys_agent_detect_lms; llmsys_agent_detect_vllm
    llmsys_agent_write_config; llmsys_agent_install_privileges ) > "$T/msg" 2>&1 || return 1
  [ ! -e "$T/ran" ] && [ -s "$LLMSYS_SUDOERS_FILE" ] && [ -s "$LLMSYS_WRAPPER_FILE" ] \
    && grep -q '^LLAMA_ENABLED:' "$LLMSYS_AGENT_CFG" \
    && ! grep -q CHANGED "$LLMSYS_SUDOERS_FILE" "$LLMSYS_WRAPPER_FILE" "$LLMSYS_AGENT_CFG" \
    && ! grep -n 'LLMSYS_AGENT_DIR/install/' "$REPO/tools/packaging/agent/scripts/common.sh" || return 1
  llmsys_agent_remove_privileges
  rm -f "$LLMSYS_AGENT_CFG" "$A/agent_config.yaml.example"
  rm -r "$A/install"
}

# Root asks for the binary's version as the agent's user; the answer is kept outside the agent's folder.
# shellcheck disable=SC2317  # the stubs are called by the package functions
binary_version_is_asked_as_the_agents_user() {
  local bin="$A/llm-systems-agent"
  printf '#!/bin/sh\necho "as=${AS:-root} $*" >> "%s"\necho v2026.01.02-3\n' "$T/binary" > "$bin"
  chmod 0755 "$bin"
  ( id() { case "$*" in -u) echo 0 ;; '-u llmsys') return 1 ;; '-u nobody') echo 65534 ;; '-u ana') echo 1001 ;; '-u root') echo 0 ;; '-g ana') echo 1002 ;; esac; }
    runuser() { [ "$1 $3" = '-u --' ] && AS="$2" "${@:4}"; }
    setpriv() { echo "$*" >> "$T/setpriv"; AS=setpriv "${@:7}"; }
    timeout() { shift 3; "$@"; }
    LLMSYS_RUN_USER=llmsys
    llmsys_agent_stash_prev_version
    [ "$(cat "$T/root/run/llm-systems-agent.prev-version")" = v2026.01.02-3 ] || exit 1
    LLMSYS_RUN_USER=ana; llmsys_agent_binary_version >/dev/null || exit 1
    mkdir -p "$(dirname "$LLMSYS_DROPIN_FILE")"
    printf 'User=root\n' > "$LLMSYS_DROPIN_FILE"; llmsys_agent_binary_version >/dev/null || exit 1
    rm -f "$LLMSYS_DROPIN_FILE"
    command() { [ "$2" != runuser ] || return 1; builtin command "$@"; }
    llmsys_agent_binary_version >/dev/null || exit 1
    command() { case "$2" in runuser|setpriv) return 1 ;; esac; builtin command "$@"; }
    ! llmsys_agent_binary_version ) || return 1
  [ "$(cat "$T/binary")" = "$(printf 'as=nobody --version\nas=ana --version\nas=ana --version\nas=setpriv --version')" ] \
    && [ "$(cat "$T/setpriv")" = "--reuid ana --regid 1002 --init-groups -- timeout -k 5 30 $bin --version" ] \
    && [ ! -e "$A/.llmsys-prev-version" ] || return 1
  # An older binary in the new package is still pointed out.
  printf 'v2026.02.01-1\n' > "$LLMSYS_AGENT_PREV_VER"
  llmsys_agent_downgrade_check 2>&1 | grep -q 'self-updated binary v2026.02.01-1 with older v2026.01.02-3' || return 1
  rm -f "$bin"
  [ ! -e "$LLMSYS_AGENT_PREV_VER" ]
}

removing_the_package_leaves_no_share_folder() {
  ( LLMSYS_AGENT_SHARE="$T/empty-share"; mkdir "$LLMSYS_AGENT_SHARE"; llmsys_agent_remove_generated; [ ! -e "$LLMSYS_AGENT_SHARE" ] ) \
    && llmsys_agent_remove_generated && [ -d "$S" ]
}

for t in write_config_sets_llama_keys install_privileges_renders_and_validates \
         install_privileges_defaults_unit_when_unconfigured config_unit_wins_over_detected existing_vllm_grant_kept \
         stale_dropin_removed_for_missing_user \
         named_service_must_run_llama_server update_command_fits_the_package config_is_written_whole_or_not_at_all package_steps_use_their_own_copies \
         binary_version_is_asked_as_the_agents_user removing_the_package_leaves_no_share_folder \
         debconf_config_embeds_detector; do
  if "$t"; then ok "$t"; else bad "$t"; fi
done
[ "$fails" -eq 0 ]
