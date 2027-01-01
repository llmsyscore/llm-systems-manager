#!/usr/bin/env bash
# =============================================================================
# tools/installer/resolve-influxdb.sh
#
# Decides where the alarm engine's InfluxDB lives, prompting the operator
# when a choice is needed:
#
#   - Local InfluxDB already responding on :8086  → offer to use it
#   - No local InfluxDB                            → ask: provide remote /
#                                                          install locally /
#                                                          skip
#
# Writes/refreshes $LLMSYS_INFLUXDB_TOKEN_FILE so the downstream
# install-config-bootstrap.sh can read INFLUX_HOST + tokens and substitute
# them into [influxdb] + [influxdb.tokens] in llm-systems.toml.
#
# Only invoked for Modes 2 (Mgr+AE on this box) and 4 (AE only). Modes 1
# and 6 always install locally; Mode 3 has no AE and skips InfluxDB
# entirely.
#
# Env file format (compatible with what install-influxdb.sh writes):
#   INFLUX_HOST=http://<host>:<port>
#   INFLUX_ORG=<org>
#   INFLUX_OPERATOR_TOKEN=<admin token>
#   INFLUX_METRICS_TOKEN=<scoped token for alarm_engine_metrics>
#   INFLUX_METRICS_ROLLUP_TOKEN=<scoped token for alarm_engine_metrics_rollup>
# =============================================================================
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib-common.sh
. "$HERE/lib-common.sh"
# shellcheck source=config-questions.sh
. "$HERE/config-questions.sh"

detect_os
require_linux
detect_sudo

ENV_FILE="$LLMSYS_INFLUXDB_TOKEN_FILE"
LOCAL_URL="http://localhost:8086"

banner "InfluxDB — resolve target"

# ── Decide what to do ─────────────────────────────────────────────────────
cq_defaults
if [[ -n "$LLMSYS_UI_DIR" && -f "$LLMSYS_UI_DIR/answers" ]]; then
  cq_load "$LLMSYS_UI_DIR/answers"
elif [[ -t 0 ]]; then
  cq_influx
elif [[ "$(probe_url "$LOCAL_URL/health" 2>/dev/null)" == "200" ]]; then
  log "non-interactive — defaulting to local InfluxDB"
  CQ_INFLUX="local-existing"
else
  log "non-interactive and no local InfluxDB — skipping (leaving tokens unset)"
  CQ_INFLUX="skip"
fi

# ── Helpers ───────────────────────────────────────────────────────────────
_write_env() {
  write_influx_token_file "$ENV_FILE" "$@"
}

# ── Apply the chosen path ────────────────────────────────────────────────
case "$CQ_INFLUX" in
  install-local)
    # install-influxdb.sh writes data/influxdb.env itself. Just delegate.
    log "installing InfluxDB on this host…"
    bash "$HERE/install-influxdb.sh"
    [[ -f "$ENV_FILE" ]] || die "install-influxdb.sh finished but $ENV_FILE is missing"
    ;;

  local-existing)
    # Local InfluxDB was already running. If the env file is already on disk
    # (e.g. mode 6 ran here previously, or a prior install populated it),
    # reuse it untouched. Otherwise use the tokens the operator gave.
    if $SUDO test -s "$ENV_FILE"; then
      ok "reusing existing tokens in $ENV_FILE"
    else
      [[ -n "$CQ_INFLUX_METRICS" ]] || die "no tokens were given for the local InfluxDB — cannot continue"
      _write_env "$CQ_INFLUX_URL" "$CQ_INFLUX_ORG" "$CQ_INFLUX_OP" "$CQ_INFLUX_METRICS" "$CQ_INFLUX_ROLLUP"
    fi
    ;;

  remote)
    _write_env "$CQ_INFLUX_URL" "$CQ_INFLUX_ORG" "$CQ_INFLUX_OP" "$CQ_INFLUX_METRICS" "$CQ_INFLUX_ROLLUP"
    ;;

  skip)
    warn "skipping InfluxDB resolution — [influxdb.tokens] in llm-systems.toml will keep REPLACE_ME entries"
    warn "  the alarm engine will fail every read/write until you populate $ENV_FILE or edit the toml by hand"
    ;;
esac
