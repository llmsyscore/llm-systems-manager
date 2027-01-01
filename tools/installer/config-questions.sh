#!/usr/bin/env bash
# shellcheck disable=SC2034
# Every question of a manager install; sourced after lib-common.sh.
# install.sh asks with cq_all and saves the answers; the sub-scripts load them.

# Names an answers file may hold.
CQ_KEYS="CQ_OVERWRITE_DIR CQ_KEEP_CONFIG CQ_START CQ_AGENT CQ_AGENT_MGR_URL
  CQ_INFLUX CQ_INFLUX_URL CQ_INFLUX_ORG CQ_INFLUX_OP CQ_INFLUX_METRICS CQ_INFLUX_ROLLUP
  MGR_IP MGR_HOST MGR_PORT ADMIN_CIDR ADMIN_USER ADMIN_PW AE_HOST AE_PORT ALARM_ENGINE_URL MANAGER_URL
  INFLUX_HOSTNAME INFLUX_PORT MGR_INGEST_TOKEN_PASTE MGR_MGMT_TOKEN_PASTE MGMT_GENERATED
  SMTP_SERVER SMTP_USER SMTP_PASS"

# cq_defaults — the value of every answer before anything is asked.
cq_defaults() {
  local k
  for k in $CQ_KEYS; do printf -v "$k" '%s' ""; done
  CQ_OVERWRITE_DIR=0; CQ_KEEP_CONFIG=0; CQ_START=1; CQ_AGENT=0
  MGR_HOST="0.0.0.0"; MGR_PORT="5000"; ADMIN_USER="llmadmin"
  AE_HOST="0.0.0.0"; AE_PORT="8081"; MGMT_GENERATED=0
}

# cq_save FILE — writes the answers as literal KEY=value lines, readable by this user only.
cq_save() {
  local k v
  (umask 077; : > "$1")
  for k in $CQ_KEYS; do
    v="${!k:-}"
    case "$v" in *$'\n'*) die "an answer contains a line break: $k" ;; esac
    printf '%s=%s\n' "$k" "$v" >> "$1"
  done
}

# cq_load FILE — reads the answers as text; names outside CQ_KEYS are ignored.
cq_load() {
  local line key
  while IFS= read -r line || [[ -n "$line" ]]; do
    key="${line%%=*}"
    case " ${CQ_KEYS//$'\n'/ } " in
      *" $key "*) printf -v "$key" '%s' "${line#*=}" ;;
      *) warn "ignoring an unexpected line in the saved answers" ;;
    esac
  done < "$1"
}

# ── Checks: each prints why a value is refused ──────────────────────────────
_cq_why() {
  local m
  m="$("$@" 2>&1)" && return 0
  printf '%s' "${m#ERROR }"
  return 1
}
_cq_v_password() {
  [[ -z "$1" ]] && return 0
  if (( ${#1} < 8 )); then echo "Use at least 8 characters."; return 1; fi
  if [[ "$1" == "llmadmin" ]]; then echo "That password is no longer accepted. Choose another one."; return 1; fi
  if [[ "$1" == *[[:cntrl:]]* ]]; then echo "Tabs and other control characters can't be used."; return 1; fi
}
_cq_v_port()   { _cq_why validate_influx_port "$1" >/dev/null || { echo "Enter a port from 1 to 65535."; return 1; }; }
_cq_v_choice() { case "$1" in 1|2|3) ;; *) echo "Enter 1, 2 or 3."; return 1 ;; esac; }
_cq_v_host()   { _cq_why validate_influx_host "$1"; }
_cq_v_org()    { _cq_why validate_influx_org "$1"; }
_cq_v_url() {
  local host
  host="$(url_host "$(sanitize_url "$1" 80)")"
  if [[ -z "$host" || "$host" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[xX]$ ]]; then
    echo "Enter an address such as http://192.0.2.10:5000."; return 1
  fi
}
_cq_v_token()         { [[ -z "$1" ]] || _cq_why validate_influx_token "The token" "$1" 0; }
_cq_v_influx_token()  { [[ -z "$1" ]] || _cq_why validate_influx_token "The token" "$1" 1; }
_cq_v_mgmt_token() {
  case "$1" in
    "") [[ -n "${PREV_MGMT_TOKEN:-}" ]] || { echo "This token is required on a split install. Paste one, or type new."; return 1; } ;;
    [Nn][Ee][Ww]) ;;
    *) _cq_v_token "$1" ;;
  esac
}

# mint_mgmt_token — makes a management_token for a manager-only install and flags it for the summary.
mint_mgmt_token() {
  MGR_MGMT_TOKEN_PASTE="$(openssl rand -hex 32)"
  MGMT_GENERATED=1
  log "generated a management_token; it is shown at the end with the alarm-engine-host steps"
}

# cq_previous FILE — the management_token of an existing settings file, or nothing.
cq_previous() {
  local v
  v="$($SUDO sed -nE 's/^[[:space:]]*management_token[[:space:]]*=[[:space:]]*"([^"]*)".*/\1/p' "$1" 2>/dev/null | head -n1)"
  [[ "$v" == "REPLACE_ME" ]] || printf '%s' "$v"
}

# cq_settings MODE — asks for the settings a mode needs.
cq_settings() {
  local mode="$1" mgr=0 ae=0 hint subnet
  case "$mode" in 1|2) mgr=1; ae=1 ;; 3) mgr=1 ;; 4) ae=1 ;; esac
  : "${DETECTED_IP:=$(detect_primary_ip)}"
  subnet="${DETECTED_IP%.*}.0/24"

  if (( mgr )); then
    ui_ask MGR_IP "Address people will open in a browser" "$DETECTED_IP"
    ui_ask ADMIN_CIDR "Network allowed to use admin pages" "$subnet"
    ui_ask ADMIN_USER "Admin username" "llmadmin"
    ui_secret ADMIN_PW "Admin password" "Enter for a temporary one" _cq_v_password
  fi

  if (( mgr && ! ae )); then
    printf '\n  The alarm engine runs on another machine. Enter its address and the two\n'
    printf '  tokens its installer showed.\n\n'
    ui_ask ALARM_ENGINE_URL "Alarm engine URL" "http://${DETECTED_IP}:8081" _cq_v_url
    ALARM_ENGINE_URL="$(sanitize_url "$ALARM_ENGINE_URL" 8081)"
    hint="$(url_host "$ALARM_ENGINE_URL")"
    if [[ ! "$hint" =~ ^[0-9.]+$ && "$hint" != *:* ]]; then
      warn "'$hint' is a name, so every agent must be able to look it up. An IP address avoids that."
    fi
    check_resolves "$hint" "alarm engine host" || warn "  Continuing anyway; you can fix /etc/hosts and re-run install."
    ui_ask MGR_INGEST_TOKEN_PASTE "AE ingest_token (Enter to add it later)" "" _cq_v_token
    printf '\n  The management_token is REQUIRED. It protects the alarm rules and lets\n'
    printf '  Admin › Settings change alarm engine settings. It must be the same on both hosts.\n\n'
    hint="paste, or 'new' to generate"
    [[ -n "${PREV_MGMT_TOKEN:-}" ]] && hint="Enter keeps the current value, or paste, or 'new'"
    ui_ask MGR_MGMT_TOKEN_PASTE "AE management_token ($hint)" "" _cq_v_mgmt_token
    case "$MGR_MGMT_TOKEN_PASTE" in
      "") MGR_MGMT_TOKEN_PASTE="$PREV_MGMT_TOKEN" ;;
      [Nn][Ee][Ww]) mint_mgmt_token ;;
    esac
    ui_ask hint "InfluxDB host" "$(url_host "$ALARM_ENGINE_URL")" _cq_v_url
    hint="$(sanitize_url "$hint" 8086)"
    INFLUX_HOSTNAME="$(url_host "$hint")"
    INFLUX_PORT="$(url_port "$hint")"
    [[ -n "$INFLUX_PORT" ]] || INFLUX_PORT="8086"
    check_resolves "$INFLUX_HOSTNAME" "InfluxDB host" || warn "  Continuing anyway; you can fix /etc/hosts and re-run install."
  elif (( ae && ! mgr )); then
    ui_ask MANAGER_URL "Manager URL" "http://${DETECTED_IP}:5000" _cq_v_url
    MANAGER_URL="$(sanitize_url "$MANAGER_URL" 5000)"
    MGR_IP="$(url_host "$MANAGER_URL")"
    check_resolves "$MGR_IP" "manager host" || warn "  Continuing anyway; you can fix /etc/hosts and re-run install."
  fi

  if (( ae )) && ui_confirm "Set up email alerts now?" n; then
    ui_ask SMTP_SERVER "Mail server, such as smtp.example.com" ""
    ui_ask SMTP_USER "Mail username, such as you@example.com" ""
    ui_secret SMTP_PASS "Mail app password"
    SMTP_PASS="${SMTP_PASS#"${SMTP_PASS%%[![:space:]]*}"}"
    SMTP_PASS="${SMTP_PASS%"${SMTP_PASS##*[![:space:]]}"}"
  fi

  if ui_confirm "Change ports or listen addresses?" n; then
    if (( mgr )); then
      ui_ask MGR_HOST "Manager listen address" "0.0.0.0"
      ui_ask MGR_PORT "Manager port" "5000" _cq_v_port
    fi
    if (( ae )); then
      ui_ask AE_HOST "Alarm engine listen address" "0.0.0.0"
      ui_ask AE_PORT "Alarm engine port" "8081" _cq_v_port
    fi
  fi
}

# cq_influx — asks where the alarm engine's InfluxDB is, and for its tokens when it needs them.
cq_influx() {
  local url choice host port ask_local=1
  while :; do
    CQ_INFLUX=""
    url="http://localhost:8086"
    if (( ask_local )) && [[ "$(probe_url "$url/health" 2>/dev/null || true)" == "200" ]]; then
      ok "InfluxDB is running on this machine"
      if ui_confirm "Use the local InfluxDB?" y; then CQ_INFLUX=local-existing; fi
    fi
    ask_local=0
    if [[ -z "$CQ_INFLUX" ]]; then
      printf '\n  Where is InfluxDB?\n\n'
      printf '    1  On another machine       paste its address and tokens\n'
      printf '    2  Install it here\n'
      printf '    3  Decide later             the alarm engine needs it before it can work\n\n'
      ui_ask choice "Choice [1-3]" "" _cq_v_choice
      case "$choice" in 1) CQ_INFLUX=remote ;; 2) CQ_INFLUX=install-local ;; 3) CQ_INFLUX=skip ;; esac
    fi
    case "$CQ_INFLUX" in
      remote)
        ui_ask host "Host or IP" "" _cq_v_host
        check_resolves "$host" "InfluxDB host" || warn "  Continuing anyway; the check below may fail."
        ui_ask port "InfluxDB port" "8086" _cq_v_port
        url="http://${host}:${port}"
        if [[ "$(probe_url "$url/health" || true)" == "200" ]]; then ok "InfluxDB answered at $url"
        else warn "InfluxDB did not answer at $url. You can correct the address in llm-systems.toml later."; fi
        ;;
      local-existing)
        if [[ -n "${LLMSYS_INFLUXDB_TOKEN_FILE:-}" ]] && $SUDO test -s "$LLMSYS_INFLUXDB_TOKEN_FILE"; then return 0; fi
        printf '\n  This InfluxDB was not set up by this installer, so its tokens are needed.\n'
        printf '  To make them:  influx auth create --org <org> --read-bucket <id> --write-bucket <id>\n\n'
        ;;
      *) return 0 ;;
    esac
    CQ_INFLUX_URL="$url"
    ui_ask CQ_INFLUX_METRICS "Metrics bucket scoped token (Enter to go back)" "" _cq_v_influx_token
    [[ -n "$CQ_INFLUX_METRICS" ]] || continue
    ui_ask CQ_INFLUX_ROLLUP "Metrics-rollup bucket token" "" _cq_v_influx_token
    ui_ask CQ_INFLUX_OP "Operator (admin) token" "" _cq_v_token
    ui_ask CQ_INFLUX_ORG "Organization" "llm-systems-manager" _cq_v_org
    return 0
  done
}

# cq_all MODE — every question of an install, in order; stops the run when the operator backs out.
cq_all() {
  local mode="$1" real="$LLMSYS_INSTALL_DIR/config/llm-systems.toml"
  cq_defaults
  : "${DETECTED_IP:=$(detect_primary_ip)}"
  ui_heading "A few questions"
  printf '  Press Enter to accept the value in brackets.\n\n'
  if [[ "$mode" != 6 && -d "$LLMSYS_INSTALL_DIR" ]]; then
    ui_confirm "$LLMSYS_INSTALL_DIR already exists. Overwrite its program files? Settings are backed up." n \
      || die "Aborted by user. Nothing was installed."
    CQ_OVERWRITE_DIR=1
  fi
  if [[ "$mode" != 6 ]]; then
    if $SUDO test -f "$real"; then
      PREV_MGMT_TOKEN="$(cq_previous "$real")"
      ui_confirm "Replace the existing settings? They are backed up first." y || CQ_KEEP_CONFIG=1
    fi
    (( CQ_KEEP_CONFIG )) || cq_settings "$mode"
  fi
  case "$mode" in 2|4) LLMSYS_INFLUXDB_TOKEN_FILE="" cq_influx ;; esac
  if [[ "$mode" != 6 ]]; then
    ui_confirm "Start everything when the install finishes?" y || CQ_START=0
  fi
  if [[ "$mode" != 1 && ! -f "${AGENT_UNIT:-/etc/systemd/system/llm-systems-agent.service}" && ! -d "${AGENT_DIR:-/opt/llm-systems-agent}" ]]; then
    printf '\n  An agent shows this machine on the dashboard.\n\n'
    if ui_confirm "Install agent now?" y; then
      CQ_AGENT=1
      case "$mode" in
        2|3) CQ_AGENT_MGR_URL="http://${DETECTED_IP}:5000" ;;
        4)   CQ_AGENT_MGR_URL="$MANAGER_URL"
             if (( CQ_KEEP_CONFIG )); then CQ_AGENT_MGR_URL="$(read_toml_key manager_url "$real")"; fi ;;
      esac
      ui_ask CQ_AGENT_MGR_URL "Manager URL for the agent" "$CQ_AGENT_MGR_URL" _cq_v_url
      CQ_AGENT_MGR_URL="$(sanitize_url "$CQ_AGENT_MGR_URL" 5000)"
    fi
  fi
  echo
  if ! ui_confirm "Ready to install. Continue?" y; then
    ok "Stopped. The install did not start."
    exit 0
  fi
}
