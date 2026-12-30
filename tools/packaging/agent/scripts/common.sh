#!/bin/bash
# Shared functions for the llm-systems-agent .deb/.rpm maintainer scripts.
# build-agent-package.sh concatenates this ahead of scripts/deb|rpm/ bodies.
set -e

# All paths derive from LLMSYS_TEST_ROOT (empty in production; tests set it).
LLMSYS_TEST_ROOT="${LLMSYS_TEST_ROOT:-}"
LLMSYS_AGENT_DIR="$LLMSYS_TEST_ROOT/opt/llm-systems-agent"
# Root's own copies of the detectors, the templates and the example config, outside the agent's folder.
LLMSYS_AGENT_SHARE="$LLMSYS_TEST_ROOT/usr/share/llm-systems-agent"
LLMSYS_RUN_USER=llmsys
LLMSYS_AGENT_UNIT=llm-systems-agent.service
LLMSYS_AGENT_CFG="$LLMSYS_AGENT_DIR/agent_config.yaml"
LLMSYS_AGENT_MARKER="$LLMSYS_AGENT_DIR/.llmsys-package-state"
LLMSYS_AGENT_PREV_VER="$LLMSYS_TEST_ROOT/run/llm-systems-agent.prev-version"
LLMSYS_SUDOERS_FILE="$LLMSYS_TEST_ROOT/etc/sudoers.d/llm-systems-agent"
LLMSYS_WRAPPER_FILE="$LLMSYS_TEST_ROOT/usr/local/sbin/llm-svcconfig-apply"
LLMSYS_VLLM_WRAPPER_FILE="$LLMSYS_TEST_ROOT/usr/local/sbin/llm-vllm-svcconfig-apply"
LLMSYS_UNIT_ETC="$LLMSYS_TEST_ROOT/etc/systemd/system"
LLMSYS_DROPIN_FILE="$LLMSYS_UNIT_ETC/llm-systems-agent.service.d/user.conf"
LLMSYS_PRIV_MARKER="Managed by llm-systems-agent installer"
# The llama.cpp build script the sudo rules can allow.
LLMSYS_BUILD_SCRIPT=/usr/local/llama-server/build-llama-cpp.sh
# How this run's vLLM search ended: empty (not run yet), ok, none (no detector), failed or warned (failed and said so).
LLMSYS_VLLM_SEARCH=""
# The vLLM service in a config this run wrote itself, and the one the agent may start and stop.
LLMSYS_VLLM_NEW_UNIT=""
LLMSYS_VLLM_RIGHTS=""
# The llama service the agent may start and stop.
LLMSYS_LLAMA_RIGHTS=""

# Script-installer (venv) state this package must not silently shadow (#416).
# A bare tarball install (binary + config, no unit/venv) is adoptable instead.
llmsys_agent_foreign_state() {
  local hits=""
  [ -e "/etc/systemd/system/$LLMSYS_AGENT_UNIT" ] && hits="$hits /etc/systemd/system/$LLMSYS_AGENT_UNIT"
  [ -d "$LLMSYS_AGENT_DIR/venv" ] && hits="$hits $LLMSYS_AGENT_DIR/venv"
  [ -f "$LLMSYS_AGENT_DIR/llm-systems-agent.py" ] && hits="$hits $LLMSYS_AGENT_DIR/llm-systems-agent.py"
  [ -n "$hits" ] || return 1
  echo "$hits"
}

llmsys_agent_ports_free() {
  command -v ss >/dev/null 2>&1 || return 0
  if ss -ltnH 2>/dev/null | awk '{print $4}' | grep -qE '[:.]8082$'; then
    echo "llm-systems-agent: port 8082 already in use — another agent install is likely running; installing would crash-loop the service (#416)." >&2
    return 1
  fi
}

# Fresh-install gate (deb preinst "install" / rpm %pre $1==1).
llmsys_agent_guard_fresh_install() {
  [ "${LLMSYS_PACKAGE_FORCE:-0}" = "1" ] && return 0
  local hits
  if hits="$(llmsys_agent_foreign_state)"; then
    echo "llm-systems-agent: refusing to install over an existing non-package agent install (#416):" >&2
    echo "  found:$hits" >&2
    echo "  Remove it first (agent/install/install.sh --uninstall) or, to force over it," >&2
    echo "  re-run with LLMSYS_PACKAGE_FORCE=1 in the environment." >&2
    return 1
  fi
  llmsys_agent_ports_free || return 1
  if [ -x "$LLMSYS_AGENT_DIR/llm-systems-agent" ] && [ ! -f "$LLMSYS_AGENT_MARKER" ]; then
    echo "llm-systems-agent: adopting an existing binary-tarball install — config/token are preserved; the binary is replaced by the packaged one."
  fi
}

# Runs a command as user $1; returns 1 without running it when this computer has no tool for that.
llmsys_agent_run_as() {
  local u="$1"
  shift
  if [ "$(id -u)" != 0 ] || [ "$u" = root ]; then
    "$@"
  elif command -v runuser >/dev/null 2>&1; then
    runuser -u "$u" -- "$@"
  elif command -v setpriv >/dev/null 2>&1; then
    setpriv --reuid "$u" --regid "$(id -g "$u")" --init-groups -- "$@"
  else
    echo "llm-systems-agent: neither runuser nor setpriv was found." >&2
    return 1
  fi
}

# Runs a command as the owner of the agent's folder; every change inside that folder goes through here.
llmsys_agent_as_user() {
  llmsys_agent_run_as "$(stat -c %U "$LLMSYS_AGENT_DIR" 2>/dev/null || echo root)" "$@"
}

# Writes stdin to $1 with mode $2 as the agent's user: a private temp file beside it, then a
# rename, so a link at $1 is replaced, never followed.
llmsys_agent_put() {
  llmsys_agent_as_user sh -c 'umask 077
    tmp="$(mktemp "$1.XXXXXX")" || exit 1
    if cat > "$tmp" && chmod "$2" "$tmp" && mv -f "$tmp" "$1"; then exit 0; fi
    rm -f "$tmp"
    exit 1' sh "$1" "$2"
}

# Gives the agent's user what the package or an older version left to root in its folder; root keeps install/.
# Works folder by folder without following links; a file that has a second name elsewhere is left as it is.
llmsys_agent_hand_over() {
  local dir="$LLMSYS_AGENT_DIR" grp PATH=/usr/sbin:/usr/bin:/sbin:/bin
  grp="$(id -gn "$LLMSYS_RUN_USER")"
  find "$dir" -path "$dir/install" -prune -o ! -user "$LLMSYS_RUN_USER" \( -type d -o -links 1 \) \
    -execdir chown --no-dereference "$LLMSYS_RUN_USER:$grp" {} +
  [ -d "$dir/install" ] || return 0
  find "$dir/install" ! -user root \( -type d -o -links 1 \) -execdir chown --no-dereference root:root {} +
}

# Removes an install/ that is only a link (before unpacking), so the package's own folder takes its place.
llmsys_agent_drop_install_link() {
  [ ! -L "$LLMSYS_AGENT_DIR/install" ] || llmsys_agent_as_user rm -f "$LLMSYS_AGENT_DIR/install" || true
}

# Prints the agent binary's version, run as the agent's user (or nobody when there is none yet).
llmsys_agent_binary_version() {
  local bin="$LLMSYS_AGENT_DIR/llm-systems-agent" u="" name v
  [ -x "$bin" ] || return 1
  if [ "$(id -u)" = 0 ]; then
    for name in "$(sed -n 's/^User=//p' "$LLMSYS_DROPIN_FILE" 2>/dev/null | head -1)" "$LLMSYS_RUN_USER" nobody; do
      if [ -n "$name" ] && [ "$(id -u "$name" 2>/dev/null || echo 0)" != 0 ]; then u="$name"; break; fi
    done
    [ -n "$u" ] || return 1
  fi
  v="$(llmsys_agent_run_as "$u" timeout -k 5 30 "$bin" --version 2>/dev/null </dev/null | tail -1)"
  [ -n "$v" ] || return 1
  llmsys_agent_printable "$v"
}

# Stashes the current binary's version (preinst, before unpack) so
# postinst can flag a replace-with-older.
llmsys_agent_stash_prev_version() {
  rm -f "$LLMSYS_AGENT_PREV_VER"
  [ -x "$LLMSYS_AGENT_DIR/llm-systems-agent" ] || return 0
  llmsys_agent_binary_version \
    > "$LLMSYS_AGENT_PREV_VER" 2>/dev/null || rm -f "$LLMSYS_AGENT_PREV_VER"
}

# Records that this tree is package-created. adopted=1 = pre-existing
# state was present — purge then keeps config/data.
llmsys_agent_write_marker() {
  [ -f "$LLMSYS_AGENT_MARKER" ] && return 0
  local adopted=0
  [ "$1" = "adopted" ] && adopted=1
  printf 'format=1\nadopted=%s\n' "$adopted" | llmsys_agent_put "$LLMSYS_AGENT_MARKER" 0644
}

llmsys_systemd_ready() {
  command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]
}

# Chooses the run-as user: a drop-in from an earlier pass wins, else the
# detected server user when this is a fresh install and that user exists.
llmsys_agent_pick_user() {
  local u=""
  LLMSYS_USER_OVERRIDE=""
  if [ -f "$LLMSYS_DROPIN_FILE" ] && grep -q "$LLMSYS_PRIV_MARKER" "$LLMSYS_DROPIN_FILE"; then
    u="$(sed -n 's/^User=//p' "$LLMSYS_DROPIN_FILE" | head -1)"
    if [ -n "$u" ] && getent passwd "$u" >/dev/null 2>&1; then
      LLMSYS_RUN_USER="$u"; LLMSYS_USER_OVERRIDE=1
      return 0
    fi
    # The named user is gone: drop the stale drop-in and fall back to the default user.
    rm -f "$LLMSYS_DROPIN_FILE"
    rmdir "$(dirname "$LLMSYS_DROPIN_FILE")" 2>/dev/null || true
    if llmsys_systemd_ready && [ -z "$LLMSYS_TEST_ROOT" ]; then systemctl daemon-reload || true; fi
  fi
  u="${LLMSYS_RUN_USER_DEFAULT:-}"
  [ -n "$u" ] && [ "$u" != root ] || return 0
  case "$u" in *[!A-Za-z0-9_.@-]*|-*) return 0 ;; esac
  [ -f "$LLMSYS_AGENT_CFG" ] && return 0
  getent passwd "$LLMSYS_RUN_USER" >/dev/null 2>&1 && return 0
  getent passwd "$u" >/dev/null 2>&1 || return 0
  LLMSYS_RUN_USER="$u"; LLMSYS_USER_OVERRIDE=1
}

# Points the packaged unit at the chosen existing user through a drop-in.
llmsys_agent_write_user_dropin() {
  local g
  g="$(id -gn "$LLMSYS_RUN_USER")"
  mkdir -p "$(dirname "$LLMSYS_DROPIN_FILE")"
  printf '# %s. Do not edit by hand.\n[Service]\nUser=%s\nGroup=%s\n' \
    "$LLMSYS_PRIV_MARKER" "$LLMSYS_RUN_USER" "$g" > "$LLMSYS_DROPIN_FILE"
  chmod 0644 "$LLMSYS_DROPIN_FILE"
}

# Group is created explicitly so it always matches the Group= baked into
# the packaged unit regardless of the host's USERGROUPS_ENAB setting.
llmsys_create_user() {
  llmsys_agent_pick_user
  if [ -n "${LLMSYS_USER_OVERRIDE:-}" ]; then
    llmsys_agent_write_user_dropin
    return 0
  fi
  getent group "$LLMSYS_RUN_USER" >/dev/null 2>&1 \
    || groupadd --system "$LLMSYS_RUN_USER"
  getent passwd "$LLMSYS_RUN_USER" >/dev/null 2>&1 \
    || useradd --system --create-home --shell /bin/bash \
         -g "$LLMSYS_RUN_USER" "$LLMSYS_RUN_USER"
}

# Completes scheme/port on a bare host/IP or partial URL; prints nothing
# (rc 1) when the value is unusable. Args: URL DEFAULT_PORT.
llmsys_agent_normalize_url() {
  local u="$1" defport="$2" scheme rest hostport host port path=""
  case "$u" in http://*|https://*) ;; *) u="http://$u" ;; esac
  scheme="${u%%://*}"
  rest="${u#*://}"
  hostport="${rest%%/*}"
  case "$rest" in */*) path="/${rest#*/}" ;; esac
  case "$hostport" in
    \[*\]:*) host="${hostport%:*}";   port="${hostport##*:}" ;;
    \[*\])   host="$hostport";        port="$defport" ;;
    *:*)     host="${hostport%%:*}";  port="${hostport##*:}" ;;
    *)       host="$hostport";        port="$defport" ;;
  esac
  case "$host" in ''|*[!]A-Za-z0-9._[:-]*) return 1 ;; esac
  case "$port" in ''|*[!0-9]*) return 1 ;; esac
  printf '%s://%s:%s%s' "$scheme" "$host" "$port" "$path"
}

# Prints a value for a double-quoted YAML scalar; a value holding a quote,
# backslash or newline is dropped with a warning. Args: KEY VALUE.
llmsys_agent_yaml_safe() {
  case "$2" in
    *\"*|*\\*|*"
"*) echo "llm-systems-agent: WARNING — unusable $1 value ignored; set it in $LLMSYS_AGENT_CFG." >&2; return 0 ;;
  esac
  printf '%s' "$2"
}

# Generates agent_config.yaml from the packaged example, setting the
# identity keys + manager/AE URLs (LLMSYS_CFG_* carry debconf answers).
llmsys_agent_write_config() {
  [ -s "$LLMSYS_AGENT_CFG" ] && return 0
  local example="$LLMSYS_AGENT_SHARE/agent_config.yaml.example" text
  local mgr="${LLMSYS_CFG_MANAGER_URL:-}" ae="${LLMSYS_CFG_ALARM_ENGINE_URL:-}" host line
  if [ -n "$mgr" ]; then
    if mgr="$(llmsys_agent_normalize_url "$mgr" 5000)"; then
      :
    else
      echo "llm-systems-agent: WARNING — unusable manager URL '$LLMSYS_CFG_MANAGER_URL' ignored; set MANAGER_URL in $LLMSYS_AGENT_CFG (#432)." >&2
      mgr=""
    fi
  fi
  if [ -n "$ae" ]; then
    if ae="$(llmsys_agent_normalize_url "$ae" 8081)"; then
      :
    else
      echo "llm-systems-agent: WARNING — unusable alarm-engine URL '$LLMSYS_CFG_ALARM_ENGINE_URL' ignored; set ALARM_ENGINE_URL in $LLMSYS_AGENT_CFG (#432)." >&2
      ae=""
    fi
  fi
  if [ -n "$mgr" ] && [ -z "$ae" ]; then
    host="${mgr#*://}"; host="${host%%/*}"; host="${host%%:*}"
    ae="http://${host}:8081"
  fi
  local l_url l_ini l_unit
  l_url="$(llmsys_agent_yaml_safe LLAMA_API_URL "${LLMSYS_CFG_LLAMA_API_URL:-}")"
  l_ini="$(llmsys_agent_yaml_safe LLAMA_CONFIG_INI "${LLMSYS_CFG_LLAMA_CONFIG_INI:-}")"
  l_unit="$(llmsys_agent_yaml_safe LLAMA_SYSTEMD_UNIT "${LLMSYS_CFG_LLAMA_SYSTEMD_UNIT:-}")"
  local m_url m_cmd
  m_url="$(llmsys_agent_yaml_safe LMS_API_URL "${LLMSYS_CFG_LMS_API_URL:-}")"
  m_cmd="$(llmsys_agent_yaml_safe LMS_CMD "${LLMSYS_CFG_LMS_CMD:-}")"
  local v_url v_unit
  v_url="$(llmsys_agent_yaml_safe VLLM_API_URL "${LLMSYS_CFG_VLLM_API_URL:-}")"
  v_unit="$(llmsys_agent_yaml_safe VLLM_SYSTEMD_UNIT "${LLMSYS_CFG_VLLM_SYSTEMD_UNIT:-}")"
  text="$(while IFS= read -r line; do
    case "$line" in
      "LLAMA_ENABLED:"*)
        if [ "${LLMSYS_CFG_LLAMA_ENABLED:-}" = true ]; then printf 'LLAMA_ENABLED: true\n'; else printf '%s\n' "$line"; fi ;;
      "# LLAMA_API_URL:"*)
        if [ -n "$l_url" ]; then printf 'LLAMA_API_URL: "%s"\n' "$l_url"; else printf '%s\n' "$line"; fi ;;
      "# LLAMA_CONFIG_INI:"*)
        if [ -n "$l_ini" ]; then printf 'LLAMA_CONFIG_INI: "%s"\n' "$l_ini"; else printf '%s\n' "$line"; fi ;;
      "# LLAMA_SYSTEMD_UNIT:"*)
        if [ -n "$l_unit" ]; then printf 'LLAMA_SYSTEMD_UNIT: "%s"\n' "$l_unit"; else printf '%s\n' "$line"; fi ;;
      "LMS_ENABLED:"*)
        if [ "${LLMSYS_CFG_LMS_ENABLED:-}" = true ]; then printf 'LMS_ENABLED: true\n'; else printf '%s\n' "$line"; fi ;;
      "# LMS_API_URL:"*)
        if [ -n "$m_url" ]; then printf 'LMS_API_URL: "%s"\n' "$m_url"; else printf '%s\n' "$line"; fi ;;
      "# LMS_CMD:"*)
        if [ -n "$m_cmd" ]; then printf 'LMS_CMD: "%s"\n' "$m_cmd"; else printf '%s\n' "$line"; fi ;;
      "VLLM_ENABLED:"*)
        if [ "${LLMSYS_CFG_VLLM_ENABLED:-}" = true ]; then printf 'VLLM_ENABLED: true\n'; else printf '%s\n' "$line"; fi ;;
      "# VLLM_API_URL:"*)
        if [ -n "$v_url" ]; then printf 'VLLM_API_URL: "%s"\n' "$v_url"; else printf '%s\n' "$line"; fi ;;
      "# VLLM_SYSTEMD_UNIT:"*)
        if [ -n "$v_unit" ]; then printf 'VLLM_SYSTEMD_UNIT: "%s"\n' "$v_unit"; else printf '%s\n' "$line"; fi ;;
      "AGENT_USER:"*)        printf 'AGENT_USER:        "%s"\n' "$LLMSYS_RUN_USER" ;;
      "AGENT_INSTALL_DIR:"*) printf 'AGENT_INSTALL_DIR: "%s"\n' "$LLMSYS_AGENT_DIR" ;;
      "MANAGER_URL:"*)       printf 'MANAGER_URL:      "%s"\n' "$mgr" ;;
      "ALARM_ENGINE_URL:"*)  printf 'ALARM_ENGINE_URL: "%s"\n' "$ae" ;;
      *)                     printf '%s\n' "$line" ;;
    esac
  done < "$example")" || text=""
  if [ -z "$text" ]; then
    echo "llm-systems-agent: ERROR — $example could not be read, so no agent_config.yaml was written. Install the package again." >&2
    return 1
  fi
  printf '%s\n' "$text" | llmsys_agent_put "$LLMSYS_AGENT_CFG" 0640
  LLMSYS_VLLM_NEW_UNIT="$(llmsys_agent_cfg_value VLLM_SYSTEMD_UNIT)"
}

# Runs the packaged llama-server detector and fills any LLMSYS_CFG_LLAMA_*
# value that is still empty; sets LLAMA_ENABLED and the server's user.
llmsys_agent_detect_llama() {
  local py="$LLMSYS_AGENT_SHARE/detect_llama.py" out host
  LLMSYS_RUN_USER_DEFAULT=""
  if [ -f "$py" ] && command -v python3 >/dev/null 2>&1 \
     && out="$(timeout -k 5 30 python3 -I -B "$py" --sh 2>/dev/null)"; then
    eval "$out"
    if [ "${LLAMA_DETECTED_FOUND:-}" = true ]; then
      host="${LLAMA_DETECTED_HOST:-127.0.0.1}"
      case "$host" in 0.0.0.0|::) host=127.0.0.1 ;; esac
      if [ -z "${LLMSYS_CFG_LLAMA_API_URL:-}" ] && [ -n "${LLAMA_DETECTED_PORT:-}" ]; then
        LLMSYS_CFG_LLAMA_API_URL="http://$host:$LLAMA_DETECTED_PORT"
      fi
      [ -n "${LLMSYS_CFG_LLAMA_CONFIG_INI:-}" ] || LLMSYS_CFG_LLAMA_CONFIG_INI="${LLAMA_DETECTED_PRESETS_FILE:-}"
      [ -n "${LLMSYS_CFG_LLAMA_SYSTEMD_UNIT:-}" ] || LLMSYS_CFG_LLAMA_SYSTEMD_UNIT="${LLAMA_DETECTED_UNIT:-}"
      LLMSYS_CFG_LLAMA_ENABLED=true
      LLMSYS_RUN_USER_DEFAULT="${LLAMA_DETECTED_UNIT_USER:-${LLAMA_DETECTED_PROCESS_USER:-}}"
      case "$LLMSYS_RUN_USER_DEFAULT" in *[!0-9]*) ;; *) LLMSYS_RUN_USER_DEFAULT="" ;; esac
    fi
  fi
  if [ -n "${LLMSYS_CFG_LLAMA_API_URL:-}${LLMSYS_CFG_LLAMA_CONFIG_INI:-}${LLMSYS_CFG_LLAMA_SYSTEMD_UNIT:-}" ]; then
    LLMSYS_CFG_LLAMA_ENABLED=true
  fi
  export LLMSYS_CFG_LLAMA_API_URL LLMSYS_CFG_LLAMA_CONFIG_INI LLMSYS_CFG_LLAMA_SYSTEMD_UNIT \
         LLMSYS_CFG_LLAMA_ENABLED LLMSYS_RUN_USER_DEFAULT
}

# Runs the packaged LM Studio detector and fills any empty LLMSYS_CFG_LMS_*
# value; sets LMS_ENABLED, and the server's user when llama set none or root.
llmsys_agent_detect_lms() {
  local py="$LLMSYS_AGENT_SHARE/detect_lms.py" out u h
  if [ -f "$py" ] && command -v python3 >/dev/null 2>&1 \
     && out="$(timeout -k 5 30 python3 -I -B "$py" --sh 2>/dev/null)"; then
    eval "$out"
    if [ "${LMS_DETECTED_FOUND:-}" = true ]; then
      [ -n "${LLMSYS_CFG_LMS_API_URL:-}" ] || LLMSYS_CFG_LMS_API_URL="${LMS_DETECTED_API_URL:-}"
      [ -n "${LLMSYS_CFG_LMS_CMD:-}" ] || LLMSYS_CFG_LMS_CMD="${LMS_DETECTED_LMS_CMD:-}"
      LLMSYS_CFG_LMS_ENABLED=true
      u="${LMS_DETECTED_PROCESS_USER:-}"
      # No running server: the lms file's owner, only when lms sits inside that user's own home.
      if [ -z "$u" ] && [ -n "${LMS_DETECTED_LMS_USER:-}" ]; then
        h="$(getent passwd "$LMS_DETECTED_LMS_USER" 2>/dev/null | cut -d: -f6 || true)"
        h="${h%/}"
        case "${LMS_DETECTED_LMS_CMD:-}" in "$h"/*) [ -z "$h" ] || u="$LMS_DETECTED_LMS_USER" ;; esac
      fi
      # A llama user of root counts as none, so LM Studio's user can be used.
      if { [ -z "${LLMSYS_RUN_USER_DEFAULT:-}" ] || [ "$LLMSYS_RUN_USER_DEFAULT" = root ]; } \
         && [ -n "$u" ] && [ "$u" != root ]; then
        LLMSYS_RUN_USER_DEFAULT="$u"
      fi
    fi
  fi
  export LLMSYS_CFG_LMS_API_URL LLMSYS_CFG_LMS_CMD LLMSYS_CFG_LMS_ENABLED LLMSYS_RUN_USER_DEFAULT
}

# Prints a value's printable ASCII characters, at most 120.
llmsys_agent_printable() {
  printf '%s' "$1" | LC_ALL=C tr -cd '[:print:]' | cut -c1-120
}

# Prints what the vLLM detector found, and a line when the server wants an API key.
llmsys_agent_vllm_summary() {
  local model unit state=stopped note=""
  model="$(llmsys_agent_printable "${VLLM_DETECTED_MODEL:-}")"
  unit="$(llmsys_agent_printable "${VLLM_DETECTED_UNIT:-}")"
  if [ "${VLLM_DETECTED_RUNNING:-}" = true ]; then
    state=running
    if [ "${VLLM_DETECTED_CONTAINER:-}" = true ]; then state="in a container"; fi
  fi
  if [ -n "${VLLM_DETECTED_API_URL:-}" ] && [ "${VLLM_DETECTED_STABLE_URL:-}" != true ]; then
    note=" (address not saved, it can change when the container restarts)"
  fi
  echo "llm-systems-agent: Found vLLM: port ${VLLM_DETECTED_PORT:-unknown}, model ${model:-unknown}, service ${unit:-none}, $state$note" >&2
  if [ "${VLLM_DETECTED_NEEDS_KEY:-}" = true ]; then
    echo "llm-systems-agent: This vLLM server needs an API key. The agent uses the key it finds when it can read it; otherwise set VLLM_API_KEY in $LLMSYS_AGENT_CFG." >&2
  fi
}

# Prints a top-level value of the agent config, without quotes or a trailing comment. Args: KEY.
llmsys_agent_cfg_value() {
  grep -E "^$1:" "$LLMSYS_AGENT_CFG" 2>/dev/null | head -1 \
    | sed -E "s/^$1:[[:space:]]*//; /^[\"']/!s/(^|[[:space:]]+)#.*\$//; s/^\"([^\"]*)\".*\$/\\1/; s/^'([^']*)'.*\$/\\1/; s/[[:space:]]*\$//"
}

# True when the config has vLLM turned on.
llmsys_agent_vllm_on() {
  grep -qiE "^VLLM_ENABLED:[[:space:]]*[\"']?true[\"']?([[:space:]]|\$)" "$LLMSYS_AGENT_CFG" 2>/dev/null
}

# True when the config has VLLM_AUTODETECT turned off.
llmsys_agent_vllm_search_off() {
  grep -qiE "^VLLM_AUTODETECT:[[:space:]]*[\"']?(false|no|off)[\"']?([[:space:]]|\$)" "$LLMSYS_AGENT_CFG" 2>/dev/null
}

# Prints the vLLM service: the one in the config, else the one found outside a container,
# else $1, else vllm.service. The name is not checked here.
llmsys_agent_vllm_unit() {
  local u
  u="$(llmsys_agent_cfg_value VLLM_SYSTEMD_UNIT)"
  if [ -z "$u" ] && [ "${VLLM_DETECTED_CONTAINER:-}" != true ]; then u="${VLLM_DETECTED_UNIT:-}"; fi
  [ -n "$u" ] || u="${1:-vllm.service}"
  case "$u" in *.service) ;; *) u="$u.service" ;; esac
  printf '%s' "$u"
}

# True when $1 is a plain service name, safe to put in sudoers.
llmsys_agent_service_name_ok() {
  local LC_ALL=C
  [[ "$1" =~ ^[A-Za-z0-9_][A-Za-z0-9_.@-]*\.service$ ]]
}

# Runs the packaged vLLM detector for at most 30 s, with the saved service and port as hints,
# and evals its lines; 1 when it gave no result.
llmsys_agent_run_detect_vllm() {
  local out unit port=8000 url
  LLMSYS_VLLM_SEARCH=none
  [ -f "$LLMSYS_AGENT_SHARE/detect_vllm.py" ] && command -v python3 >/dev/null 2>&1 || return 1
  LLMSYS_VLLM_SEARCH=failed
  VLLM_DETECTED_FOUND="" VLLM_DETECTED_UNIT="" VLLM_DETECTED_CONTAINER=""
  unit="$(llmsys_agent_vllm_unit)"
  llmsys_agent_service_name_ok "$unit" || unit=vllm.service
  url="$(llmsys_agent_cfg_value VLLM_API_URL)"
  if [[ "$url" =~ ^([A-Za-z]+://)?[^/]*:([0-9]+)(/.*)?$ ]]; then port="${BASH_REMATCH[2]}"; fi
  out="$(timeout -k 5 30 python3 -I -B "$LLMSYS_AGENT_SHARE/detect_vllm.py" \
         --port "$port" --unit "$unit" --sh 2>/dev/null </dev/null)" || return 1
  case "$out" in *VLLM_DETECTED_FOUND=*) eval "$out" ;; *) return 1 ;; esac
  LLMSYS_VLLM_SEARCH=ok
}

# Searches for vLLM unless this run already did; true when there is a result.
llmsys_agent_find_vllm() {
  [ -n "$LLMSYS_VLLM_SEARCH" ] || llmsys_agent_run_detect_vllm || return 1
  [ "$LLMSYS_VLLM_SEARCH" = ok ]
}

# Prints yes, no or unknown: whether service $1 runs vLLM. Unknown without asking when the search failed.
llmsys_agent_runs_vllm() {
  local said=""
  case "$LLMSYS_VLLM_SEARCH" in
    failed|warned) ;;
    *) said="$(timeout -k 5 30 python3 -I -B "$LLMSYS_AGENT_SHARE/detect_vllm.py" \
               --runs-vllm "$1" 2>/dev/null </dev/null)" || said="" ;;
  esac
  case "$said" in yes|no) printf '%s' "$said" ;; *) printf unknown ;; esac
}

# True when service $1 needs no check: vllm.service, one from a config this run wrote, or one
# the detector found while the config names none.
llmsys_agent_vllm_unit_trusted() {
  [ "$1" = vllm.service ] && return 0
  if [ -n "$LLMSYS_VLLM_NEW_UNIT" ] && [ "$1" = "${LLMSYS_VLLM_NEW_UNIT%.service}.service" ]; then return 0; fi
  [ -z "$(llmsys_agent_cfg_value VLLM_SYSTEMD_UNIT)" ] && [ "${VLLM_DETECTED_CONTAINER:-}" != true ] \
    && [ "$1" = "${VLLM_DETECTED_UNIT:-}" ]
}

# True when the detector found a vLLM service, a container, or a process that answered as vLLM.
llmsys_agent_vllm_detected() {
  [ "${VLLM_DETECTED_FOUND:-}" = true ] || return 1
  [ -n "${VLLM_DETECTED_UNIT:-}" ] || [ "${VLLM_DETECTED_CONTAINER:-}" = true ] \
    || [ "${VLLM_DETECTED_IDENTIFIED:-}" = true ]
}

# True when a vLLM service is named in the config, was detected outside a container, or is vllm.service.
llmsys_agent_vllm_has_service() {
  [ -n "$(llmsys_agent_cfg_value VLLM_SYSTEMD_UNIT)" ] && return 0
  [ -n "${VLLM_DETECTED_UNIT:-}" ] && [ "${VLLM_DETECTED_CONTAINER:-}" != true ] && return 0
  systemctl cat vllm.service >/dev/null 2>&1
}

# True when a vLLM service here gets Start, Stop and log access: vLLM is on in the config, or it is
# found and VLLM_AUTODETECT isn't off, and it has a service.
llmsys_agent_vllm_grant_wanted() {
  local found=""
  if ! llmsys_agent_vllm_search_off \
     && { ! llmsys_agent_vllm_on || [ -z "$(llmsys_agent_cfg_value VLLM_SYSTEMD_UNIT)" ]; } \
     && llmsys_agent_find_vllm && llmsys_agent_vllm_detected; then
    found=1
  fi
  if [ -z "$found" ] && ! llmsys_agent_vllm_on; then return 1; fi
  llmsys_agent_vllm_has_service
}

# Without a config yet: runs the packaged vLLM detector, fills any empty LLMSYS_CFG_VLLM_*
# value, and takes the service's user when llama and LM Studio set none or root.
llmsys_agent_detect_vllm() {
  local py="$LLMSYS_AGENT_SHARE/detect_vllm.py" u
  [ ! -f "$LLMSYS_AGENT_CFG" ] || return 0
  [ -f "$py" ] && command -v python3 >/dev/null 2>&1 || return 0
  if ! llmsys_agent_run_detect_vllm; then
    LLMSYS_VLLM_SEARCH=warned
    echo "llm-systems-agent: vLLM could not be checked; the agent looks for it again once it runs." >&2
    return 0
  fi
  llmsys_agent_vllm_detected || return 0
  LLMSYS_CFG_VLLM_ENABLED=true
  llmsys_agent_vllm_summary
  if [ "${VLLM_DETECTED_STABLE_URL:-}" = true ]; then
    [ -n "${LLMSYS_CFG_VLLM_API_URL:-}" ] || LLMSYS_CFG_VLLM_API_URL="${VLLM_DETECTED_API_URL:-}"
  fi
  # A container is not started or stopped through a service, so its service and user are left out.
  if [ "${VLLM_DETECTED_CONTAINER:-}" != true ]; then
    case "${VLLM_DETECTED_UNIT:-}" in
      ''|[!A-Za-z0-9_]*|*[!A-Za-z0-9_.@-]*) ;;
      *) [ -n "${LLMSYS_CFG_VLLM_SYSTEMD_UNIT:-}" ] || LLMSYS_CFG_VLLM_SYSTEMD_UNIT="$VLLM_DETECTED_UNIT" ;;
    esac
    u="${VLLM_DETECTED_UNIT_USER:-}"
    case "$u" in *[!0-9]*) ;; *) u="" ;; esac
    if { [ -z "${LLMSYS_RUN_USER_DEFAULT:-}" ] || [ "$LLMSYS_RUN_USER_DEFAULT" = root ]; } \
       && [ -n "$u" ] && [ "$u" != root ]; then
      LLMSYS_RUN_USER_DEFAULT="$u"
    fi
  fi
  export LLMSYS_CFG_VLLM_ENABLED LLMSYS_CFG_VLLM_API_URL LLMSYS_CFG_VLLM_SYSTEMD_UNIT LLMSYS_RUN_USER_DEFAULT
}

# Lets the agent read the log (journald) of a vLLM service, under the same condition as Start and Stop.
llmsys_agent_journal_access() {
  llmsys_agent_vllm_grant_wanted || return 0
  getent group systemd-journal >/dev/null 2>&1 || return 0
  usermod -aG systemd-journal "$LLMSYS_RUN_USER" 2>/dev/null \
    || echo "llm-systems-agent: WARNING — could not add $LLMSYS_RUN_USER to the systemd-journal group; the vLLM log will not show." >&2
}

# Renders TEMPLATE to stdout, replacing each TOKEN with VALUE by literal
# split-and-join (never sed). Args: TEMPLATE [TOKEN VALUE]...
llmsys_subst_tokens() {
  local text token val out
  text="$(<"$1")" || return 1
  shift
  while [ "$#" -ge 2 ]; do
    token="$1"; val="$2"; shift 2
    out=""
    while [[ "$text" == *"$token"* ]]; do
      out+="${text%%"$token"*}$val"
      text="${text#*"$token"}"
    done
    text="$out$text"
  done
  printf '%s\n' "$text"
}

# True when the file is absent or carries the installer marker comment.
llmsys_agent_file_ours() {
  [ ! -L "$1" ] || return 1
  [ ! -e "$1" ] || grep -q "^# $LLMSYS_PRIV_MARKER" "$1" 2>/dev/null
}

# Prints the vLLM service the installed sudoers fragment allows; nothing when it has no vLLM rule.
llmsys_agent_granted_vllm_unit() {
  local u
  grep -q 'LSA_VLLM' "$LLMSYS_SUDOERS_FILE" 2>/dev/null || return 0
  u="$(sed -n 's|^Cmnd_Alias LSA_VLLM .*/systemctl start \([^, ]*\),.*|\1|p' "$LLMSYS_SUDOERS_FILE" | head -1)"
  llmsys_agent_service_name_ok "$u" || u=vllm.service
  printf '%s' "$u"
}

# Sets LLMSYS_VLLM_RIGHTS to the vLLM service the agent may start and stop, empty for none.
# A service named by the config or by an earlier rule counts only when it runs vLLM.
llmsys_agent_choose_vllm_rights() {
  local name="" kept u last="" unknown=""
  LLMSYS_VLLM_RIGHTS=""
  kept="$(llmsys_agent_granted_vllm_unit)"
  if llmsys_agent_vllm_grant_wanted; then
    name="$(llmsys_agent_vllm_unit "$kept")"
    if ! llmsys_agent_service_name_ok "$name"; then
      echo "llm-systems-agent: WARNING — vLLM service '$(llmsys_agent_printable "$name")' is not a plain service name; the agent can't start or stop it." >&2
      name=""
    fi
  fi
  for u in "$name" "$kept"; do
    if [ -z "$u" ] || [ "$u" = "$last" ]; then continue; fi
    last="$u"
    if llmsys_agent_vllm_unit_trusted "$u"; then LLMSYS_VLLM_RIGHTS="$u"; break; fi
    case "$(llmsys_agent_runs_vllm "$u")" in
      yes) LLMSYS_VLLM_RIGHTS="$u"; break ;;
      no) echo "llm-systems-agent: WARNING — service $u does not run vLLM; the agent can't start or stop it." >&2 ;;
      *) unknown=1
         if [ "$u" = "$kept" ]; then LLMSYS_VLLM_RIGHTS="$u"; break; fi ;;
    esac
  done
  if [ "$LLMSYS_VLLM_SEARCH" = failed ] || { [ -n "$unknown" ] && [ "$LLMSYS_VLLM_SEARCH" != warned ]; }; then
    LLMSYS_VLLM_SEARCH=warned
    echo "llm-systems-agent: WARNING — vLLM could not be checked; what the agent may start and stop stays as it was." >&2
  fi
}

# Prints yes, no, missing or unknown: whether service $1 runs llama-server.
llmsys_agent_runs_llama() {
  local said=""
  said="$(timeout -k 5 30 python3 -I -B "$LLMSYS_AGENT_SHARE/detect_vllm.py" \
          --runs-llama "$1" 2>/dev/null </dev/null)" || said=""
  case "$said" in yes|no|missing) printf '%s' "$said" ;; *) printf unknown ;; esac
}

# Prints the llama service the installed sudoers fragment allows, never the agent's own.
llmsys_agent_granted_llama_unit() {
  local u LC_ALL=C
  u="$(sed -n 's|^Cmnd_Alias LSA_LLAMA .*/systemctl start \([^, ]*\),.*|\1|p' "$LLMSYS_SUDOERS_FILE" 2>/dev/null | head -1)"
  if [[ "$u" =~ ^[A-Za-z0-9_][A-Za-z0-9_.@-]*$ ]] && [ "${u%.service}" != llm-systems-agent ]; then printf '%s' "$u"; fi
}

# Prints the command that runs this package's root steps again. On an .rpm install it is the
# installed package's own script, started as for an upgrade.
llmsys_agent_root_update_cmd() {
  if [ -e "$LLMSYS_TEST_ROOT/var/lib/dpkg/info/llm-systems-agent.list" ]; then
    printf 'sudo dpkg-reconfigure llm-systems-agent'
  else
    printf '%s' "sudo bash -c \"\$(rpm -q --qf '%{POSTIN}' llm-systems-agent)\" update 2"
  fi
}

# Sets LLMSYS_LLAMA_RIGHTS to the llama service the agent may start and stop: service $1 when it is
# confirmed to run llama-server, else llama_server.service.
llmsys_agent_choose_llama_rights() {
  local kept
  LLMSYS_LLAMA_RIGHTS=llama_server.service
  if [ "${1%.service}" = llama_server ]; then LLMSYS_LLAMA_RIGHTS="$1"; return 0; fi
  case "$(llmsys_agent_runs_llama "$1")" in
    yes) LLMSYS_LLAMA_RIGHTS="$1" ;;
    missing)
      echo "llm-systems-agent: WARNING — service $1 is not installed on this computer; the agent can't start or stop it. After you add it, run: $(llmsys_agent_root_update_cmd)" >&2 ;;
    no)
      echo "llm-systems-agent: WARNING — service $1 was not recognized as running llama-server; the agent can't start or stop it. Use the llama-server program itself in the service's start command, then run: $(llmsys_agent_root_update_cmd)" >&2 ;;
    *)
      kept="$(llmsys_agent_granted_llama_unit)"
      LLMSYS_LLAMA_RIGHTS="${kept:-llama_server.service}"
      echo "llm-systems-agent: WARNING — service $1 could not be checked for llama-server; what the agent may start and stop stays as it was." >&2 ;;
  esac
}

# Gives the staged file $1 mode $2 and root ownership and moves it over $3.
llmsys_agent_place_file() {
  chmod "$2" "$1" && { [ "$(id -u)" != 0 ] || chown root:root "$1"; } && mv -f "$1" "$3"
}

# Installs the root helper for service $1 as $2; on a failure warns, leaves $2 as it was and returns 1.
llmsys_agent_install_helper() {
  local new=""
  if new="$(mktemp "$2.XXXXXX")" \
     && llmsys_subst_tokens "$LLMSYS_AGENT_SHARE/llm-svcconfig-apply.sh.tmpl" \
          '__UNIT_PATH__' "$LLMSYS_UNIT_ETC/$1" '__SYSTEMCTL__' /usr/bin/systemctl \
          '__ETC__' "$LLMSYS_UNIT_ETC" > "$new" \
     && llmsys_agent_place_file "$new" 0755 "$2"; then
    return 0
  fi
  [ -z "$new" ] || rm -f "$new"
  echo "llm-systems-agent: WARNING — could not install $2." >&2
  return 1
}

# True when $1 is a regular file and it, every folder above it and every link on the way belong
# to root, with no write access for a group or others.
llmsys_agent_only_root_can_change() {
  local rest="/$1" cur="" part st owner mode links=0
  while :; do
    st="$(stat -c '%u %f' "${cur:-/}" 2>/dev/null)" || return 1
    owner="${st% *}" mode="$((16#${st#* }))"
    [[ "$owner" == 0 ]] || return 1
    if (( (mode & 0170000) == 0120000 )); then
      (( ++links <= 20 )) || return 1
      part="$(readlink "$cur")" || return 1
      rest="/$part$rest"
      if [[ "$part" == /* ]]; then cur=""; else cur="${cur%/*}"; fi
      continue
    fi
    (( (mode & 022) == 0 )) || return 1
    while [[ "$rest" == /* ]]; do rest="${rest#/}"; done
    [[ -n "$rest" ]] || break
    part="${rest%%/*}"
    if [[ "$rest" == */* ]]; then rest="/${rest#*/}"; else rest=""; fi
    case "$part" in .) ;; ..) cur="${cur%/*}" ;; *) cur="$cur/$part" ;; esac
  done
  (( (mode & 0170000) == 0100000 ))
}

# Says once that the build script lost its rule, when the installed rules still have it.
llmsys_agent_build_script_notice() {
  local s="$LLMSYS_BUILD_SCRIPT" d="${LLMSYS_BUILD_SCRIPT%/*}"
  [ -e "$LLMSYS_TEST_ROOT$s" ] && grep -qF "$s" "$LLMSYS_SUDOERS_FILE" 2>/dev/null || return 0
  echo "llm-systems-agent: WARNING — the llama.cpp build script must belong to root, in a folder only root can change, to be run from the dashboard; to fix it run: sudo chown root:root $d $s && sudo chmod go-w $d $s, then $(llmsys_agent_root_update_cmd)" >&2
}

# Writes the sudo rules for llama service $1 and vLLM service $2 (empty = no vLLM rule) to $3
# and validates them; on a failure warns and returns 1. The build script is allowed only while just root can change it.
llmsys_agent_render_sudoers() {
  local _vout=""
  # shellcheck disable=SC2016  # the ${...} tokens are literal template placeholders
  if ! llmsys_subst_tokens "$LLMSYS_AGENT_SHARE/llm-systems-agent.sudoers.tmpl" \
         '${AGENT_USER}' "$LLMSYS_RUN_USER" '${LLAMA_UNIT}' "$1" \
         '${VLLM_UNIT}' "${2:-vllm.service}" > "$3" \
     || { [ -z "$2" ] \
          && ! sed -i -e '/^Cmnd_Alias LSA_VLLM/,/llm-vllm-svcconfig-apply ""$/d' \
                      -e 's/, LSA_VLLM$//' "$3"; } \
     || { ! llmsys_agent_only_root_can_change "$LLMSYS_TEST_ROOT$LLMSYS_BUILD_SCRIPT" \
          && ! sed -i -e "\\|^ *$LLMSYS_BUILD_SCRIPT \"\", |d" "$3"; }; then
    echo "llm-systems-agent: WARNING — could not write the sudo rules; not installed." >&2
    return 1
  fi
  if ! _vout="$(visudo -cf "$3" 2>&1)"; then
    echo "llm-systems-agent: WARNING — rendered sudoers failed validation; sudo rules not installed." >&2
    printf '%s\n' "$_vout" | sed 's/^/    visudo: /' >&2
    return 1
  fi
}

# Copies both root helpers aside ($1 = save), puts them back as they were (restore; a helper
# that wasn't there is removed), or deletes the copies (drop).
llmsys_agent_helpers_copy() {
  local f old
  for f in "$LLMSYS_WRAPPER_FILE" "$LLMSYS_VLLM_WRAPPER_FILE"; do
    old="$f.llmsys-old"
    if [ "$1" = restore ] && ! cmp -s "$old" "$f"; then
      if [ -e "$old" ]; then mv -f "$old" "$f" || true; else rm -f "$f" || true; fi
    fi
    rm -f "$old" || true
    if [ "$1" = save ] && [ -e "$f" ]; then cp -a "$f" "$old" || return 1; fi
  done
}

# Puts the finished sudo rules $1 in place, staged under a name with a dot; on a failure the old ones stay.
llmsys_agent_place_sudoers() {
  local new=""
  if new="$(mktemp "$LLMSYS_SUDOERS_FILE.XXXXXX")" && cat "$1" > "$new" \
     && llmsys_agent_place_file "$new" 0440 "$LLMSYS_SUDOERS_FILE"; then
    return 0
  fi
  [ -z "$new" ] || rm -f "$new"
  echo "llm-systems-agent: WARNING — could not install the sudo rules." >&2
  return 1
}

# Installs the sudoers fragment and the root helper for the configured llama unit when it runs
# llama-server (else llama_server.service), and the same for the vLLM service on computers that have one.
llmsys_agent_install_privileges() {
  local unit="" tdir="$LLMSYS_AGENT_SHARE" tmp="" vunit=""
  if [ -f "$LLMSYS_AGENT_CFG" ]; then
    unit="$(llmsys_agent_cfg_value LLAMA_SYSTEMD_UNIT)"
  fi
  [ -n "$unit" ] || unit="${LLMSYS_CFG_LLAMA_SYSTEMD_UNIT:-}"
  [ -n "$unit" ] || unit=llama_server.service
  case "$unit" in
    ''|*[!A-Za-z0-9_.@-]*|-*|*/*) echo "llm-systems-agent: WARNING — llama unit '$(llmsys_agent_printable "$unit")' is not a plain service name; sudo rules not installed." >&2; return 0 ;;
  esac
  if [ ! -f "$tdir/llm-systems-agent.sudoers.tmpl" ] || [ ! -f "$tdir/llm-svcconfig-apply.sh.tmpl" ]; then
    echo "llm-systems-agent: WARNING — privilege templates missing under $tdir; sudo rules not installed." >&2
    return 0
  fi
  if ! llmsys_agent_file_ours "$LLMSYS_SUDOERS_FILE" || ! llmsys_agent_file_ours "$LLMSYS_WRAPPER_FILE"; then
    echo "llm-systems-agent: WARNING — an existing sudoers/helper file is not managed by this package; left untouched." >&2
    return 0
  fi
  if ! command -v visudo >/dev/null 2>&1; then
    echo "llm-systems-agent: WARNING — visudo not found; sudo rules not installed." >&2
    return 0
  fi
  llmsys_agent_only_root_can_change "$LLMSYS_TEST_ROOT$LLMSYS_BUILD_SCRIPT" || llmsys_agent_build_script_notice
  llmsys_agent_choose_llama_rights "$unit"
  unit="$LLMSYS_LLAMA_RIGHTS"
  llmsys_agent_choose_vllm_rights
  vunit="$LLMSYS_VLLM_RIGHTS"
  if [ -n "$vunit" ] && ! llmsys_agent_file_ours "$LLMSYS_VLLM_WRAPPER_FILE"; then
    echo "llm-systems-agent: WARNING — $LLMSYS_VLLM_WRAPPER_FILE is not managed by this package; left untouched, the agent can't start or stop vLLM." >&2
    vunit=""
  fi
  if ! mkdir -p "$(dirname "$LLMSYS_SUDOERS_FILE")" "$(dirname "$LLMSYS_WRAPPER_FILE")" || ! tmp="$(mktemp)"; then
    echo "llm-systems-agent: WARNING — could not write the sudo rules; not installed." >&2
    return 0
  fi
  if ! llmsys_agent_render_sudoers "$unit" "$vunit" "$tmp"; then rm -f "$tmp"; return 0; fi
  if ! llmsys_agent_helpers_copy save; then
    echo "llm-systems-agent: WARNING — could not copy the root helpers; sudo rules not installed." >&2
    llmsys_agent_helpers_copy drop
    rm -f "$tmp"; return 0
  fi
  if [ -n "$vunit" ] && ! llmsys_agent_install_helper "$vunit" "$LLMSYS_VLLM_WRAPPER_FILE"; then
    vunit=""
    if ! llmsys_agent_render_sudoers "$unit" "" "$tmp"; then
      llmsys_agent_helpers_copy restore
      rm -f "$tmp"; return 0
    fi
  fi
  if ! llmsys_agent_install_helper "$unit" "$LLMSYS_WRAPPER_FILE" || ! llmsys_agent_place_sudoers "$tmp"; then
    llmsys_agent_helpers_copy restore
    rm -f "$tmp"; return 0
  fi
  llmsys_agent_helpers_copy drop
  rm -f "$tmp"
  # Without a vLLM rule, a vLLM helper of ours is removed.
  if [ -z "$vunit" ] && [ -f "$LLMSYS_VLLM_WRAPPER_FILE" ] && llmsys_agent_file_ours "$LLMSYS_VLLM_WRAPPER_FILE"; then
    rm -f "$LLMSYS_VLLM_WRAPPER_FILE" || true
  fi
}

# Removes the sudoers fragment, both helpers and the user drop-in, each only when it
# carries the installer marker comment.
llmsys_agent_remove_privileges() {
  local f
  for f in "$LLMSYS_SUDOERS_FILE" "$LLMSYS_WRAPPER_FILE" "$LLMSYS_VLLM_WRAPPER_FILE" "$LLMSYS_DROPIN_FILE" \
           "$LLMSYS_WRAPPER_FILE.llmsys-old" "$LLMSYS_VLLM_WRAPPER_FILE.llmsys-old"; do
    if [ -f "$f" ] && grep -q "$LLMSYS_PRIV_MARKER" "$f" 2>/dev/null; then
      rm -f "$f"
    fi
  done
  rmdir "$(dirname "$LLMSYS_DROPIN_FILE")" 2>/dev/null || true
}

# Stores the enrollment secret beside the token (0600) when the package was given one.
llmsys_agent_write_enrollment_secret() {
  [ -n "${LLMSYS_CFG_ENROLLMENT_SECRET:-}" ] || return 0
  llmsys_agent_as_user mkdir -p "$LLMSYS_AGENT_DIR/data"
  printf '%s' "$LLMSYS_CFG_ENROLLMENT_SECRET" | llmsys_agent_put "$LLMSYS_AGENT_DIR/data/enrollment-secret" 0600
}

# Warns when a package upgrade replaced a self-updated binary with an
# older one (versions are vYYYY.MM.DD-N — sort -V comparable). #416.
llmsys_agent_downgrade_check() {
  local old new
  [ -f "$LLMSYS_AGENT_PREV_VER" ] || return 0
  old="$(cat "$LLMSYS_AGENT_PREV_VER" 2>/dev/null)"
  rm -f "$LLMSYS_AGENT_PREV_VER"
  new="$(llmsys_agent_binary_version)" || return 0
  [ -n "$old" ] && [ -n "$new" ] && [ "$old" != "$new" ] || return 0
  if [ "$(printf '%s\n%s\n' "$old" "$new" | sort -V | tail -1)" = "$old" ]; then
    echo "llm-systems-agent: WARNING — this package replaced a self-updated binary $old with older $new. Re-update from Admin -> Agents -> Update, or install a newer package (#416)." >&2
  fi
}

# Full configure pass. $1 empty = fresh install, non-empty = upgrade.
# The whole tree (binary included) is owned by the agent user so
# manager-driven frozen self-update keeps working.
llmsys_agent_configure() {
  local upgrade="${1:-}" adopt=clean
  # Marker backfill: on fresh, a pre-existing config means adoption; on
  # upgrade (pre-#416 packages have no marker) only script-install state does.
  if [ ! -f "$LLMSYS_AGENT_MARKER" ]; then
    if [ -z "$upgrade" ]; then
      [ -f "$LLMSYS_AGENT_CFG" ] && adopt=adopted
    elif llmsys_agent_foreign_state >/dev/null; then
      adopt=adopted
    fi
  fi
  llmsys_create_user
  llmsys_agent_hand_over
  llmsys_agent_as_user mkdir -p "$LLMSYS_AGENT_DIR/data"
  llmsys_agent_as_user chmod 0750 "$LLMSYS_AGENT_DIR/data"
  llmsys_agent_write_config
  llmsys_agent_journal_access
  llmsys_agent_install_privileges
  llmsys_agent_write_enrollment_secret
  llmsys_agent_write_marker "$adopt"
  llmsys_agent_downgrade_check
  if [ -e "/etc/systemd/system/$LLMSYS_AGENT_UNIT" ]; then
    echo "llm-systems-agent: WARNING — /etc/systemd/system/$LLMSYS_AGENT_UNIT exists and shadows the packaged unit; package upgrades will not affect the running service until it is removed (#416)." >&2
  fi
  llmsys_systemd_ready || return 0
  systemctl daemon-reload
  if [ -z "$upgrade" ]; then
    systemctl enable "$LLMSYS_AGENT_UNIT" >/dev/null 2>&1 || true
    systemctl start "$LLMSYS_AGENT_UNIT" \
      || echo "llm-systems-agent: failed to start — check 'journalctl -u llm-systems-agent'" >&2
    if grep -q '^MANAGER_URL: *""' "$LLMSYS_AGENT_CFG" 2>/dev/null; then
      echo "llm-systems-agent: NOTICE — MANAGER_URL is not set. Edit $LLMSYS_AGENT_CFG, and put the enrollment secret in $LLMSYS_AGENT_DIR/data/enrollment-secret if the manager requires one, then 'systemctl restart llm-systems-agent'." >&2
    fi
  else
    systemctl try-restart "$LLMSYS_AGENT_UNIT" || true
  fi
}

llmsys_agent_stop_disable() {
  llmsys_systemd_ready || return 0
  systemctl disable --now "$LLMSYS_AGENT_UNIT" >/dev/null 2>&1 || true
}

# Drops self-update leftovers (regenerable backups of replaced binaries).
llmsys_agent_remove_generated() {
  # shellcheck disable=SC2016  # expanded by the inner shell, as the agent's user
  llmsys_agent_as_user sh -c 'rm -f "$1"/.self-update.bak.*' sh "$LLMSYS_AGENT_DIR" 2>/dev/null || true
  rmdir "$LLMSYS_AGENT_SHARE" 2>/dev/null || true
}

# Removes config, token/data, and (unless the manager package's tree is
# still present — shared user) the runtime user. deb purge only, as root: the folder itself is in /opt.
llmsys_agent_purge_all() {
  rm -rf "$LLMSYS_AGENT_DIR"
  [ -d /opt/llm-systems-manager ] && return 0
  if getent passwd "$LLMSYS_RUN_USER" >/dev/null 2>&1; then
    userdel -r "$LLMSYS_RUN_USER" 2>/dev/null || userdel "$LLMSYS_RUN_USER" 2>/dev/null || true
  fi
}

# Purge only when this package created the tree and no script-installer
# state appeared since; otherwise keep config/data (#416).
llmsys_agent_scoped_purge() {
  if [ -f "$LLMSYS_AGENT_MARKER" ] \
     && ! grep -q '^adopted=1' "$LLMSYS_AGENT_MARKER" 2>/dev/null \
     && ! llmsys_agent_foreign_state >/dev/null; then
    llmsys_agent_purge_all
    return 0
  fi
  llmsys_agent_as_user rm -f "$LLMSYS_AGENT_MARKER" || true
  rm -f "$LLMSYS_AGENT_PREV_VER"
  echo "llm-systems-agent: purge kept $LLMSYS_AGENT_CFG and $LLMSYS_AGENT_DIR/data — the tree contains state this package did not create (#416). Remove manually if intended."
}
