#!/usr/bin/env bash
# =============================================================================
# Universal LLM Systems Agent Installer
# install.sh — LLM Systems Agent installer / uninstaller (Linux + macOS)
#
# Install:
#   ./install.sh [--user USER] [--install-dir DIR] [--manager-url URL]
#                [--role auto|llama_host|lms_host|vllm_host|mixed]
#                [--enable-perf | --no-perf]
#                [--enable-llama | --no-llama]
#                [--enable-lms   | --no-lms]
#                [--enable-monitor-manager | --no-monitor-manager]
#                [--enable-monitor-alarm   | --no-monitor-alarm]
#                [--no-sudoers]   (skip dropping /etc/sudoers.d snippet — Linux only)
#                [--no-service]   (skip enabling systemd unit / launchd plist)
#                [-y|--yes]       (auto-confirm uninstall destruction;
#                                  does NOT skip the prereq-install prompt —
#                                  system-package installs always require
#                                  interactive consent)
#                [--no-prereq-install]  (refuse missing-prereq install path,
#                                  exit 1 with the manual command instead)
#                [--install-perf-units]  (install example performance/powersave
#                                  systemd units to /etc/systemd/system/ —
#                                  Linux only; existing units are merged with
#                                  the shipped example, operator edits kept)
#                [--force-overwrite-perf-units]  (replace tuned units with the
#                                  examples outright; backs up first)
#                [--verbose]      (print the perf-unit merge diff)
#
# Uninstall:
#   ./install.sh --uninstall [--install-dir DIR] [-y|--yes]
#       Stops + disables the service, removes systemd unit / launchd plist,
#       removes the sudoers file, and deletes the install directory.
#       Does NOT touch the agent's registry entry on the manager — delete
#       that from the Admin tab if you want a clean slate there too.
#
# Defaults:
#   --user        $(id -un)
#   --install-dir /opt/llm-systems-agent
#   --manager-url REQUIRED — installer prompts for it (or refuses to run
#                 non-interactively without --manager-url) and confirms
#                 reachability before touching anything
#   --role        auto
#   --enable-perf is OFF unless flag passed; same for --enable-llama / --enable-lms
# =============================================================================
set -euo pipefail

USER_ARG="llmsys"
USER_ARG_EXPLICIT=false
INSTALL_DIR="/opt/llm-systems-agent"
INSTALL_DIR_EXPLICIT=false   # set true if --install-dir was given on CLI
HOSTNAME_OVERRIDE=""          # --hostname: agent display name in logs / admin tab
DESCRIPTION_OVERRIDE=""       # --description: free-text label shown in admin tab
MANAGER_URL="http://127.0.0.1:5000"   # placeholder default shown in the prompt;
                                       # the installer always prompts (or requires
                                       # --manager-url) and confirms reachability
                                       # before doing anything destructive.
MANAGER_URL_EXPLICIT=false             # set true if --manager-url given on CLI
ENROLLMENT_SECRET="${LLMSYS_ENROLLMENT_SECRET:-}"   # sent on registration; blank = none
CA_FINGERPRINT="${LLMSYS_CA_FINGERPRINT:-}"         # sha256 of the manager CA; blank = no pin
CA_PINNED_FILE=""                                   # set by _pin_manager_ca
MANAGER_URL_PRE_PIN=""                              # MANAGER_URL before the pin moved it to https
ALARM_ENGINE_URL=""                    # optional CLI override; empty → derived
ALARM_ENGINE_URL_EXPLICIT=false        # set true if --alarm-engine-url given
ROLE="auto"
ROLE_WRITTEN=""          # value written to AGENT_ROLE; "auto" when the installer resolved it
ENABLE_PERF=false
PERF_FLAG_EXPLICIT=false   # set true if --enable-perf/--no-perf given on CLI
ENABLE_LLAMA=false
ENABLE_LMS=false
ENABLE_VLLM=false
INSTALL_VLLM=false
VLLM_VENV_DIR="/opt/vllm"
ENABLE_OPENCLAW=false
ENABLE_IMGGEN=false
# Self-monitor probes — additive to whatever provider role is chosen.
# Default false; auto-detect flips them on when systemd reports the
# matching unit is active on this host.
ENABLE_MONITOR_MANAGER=false
ENABLE_MONITOR_ALARM=false
ENABLE_MONITOR_INFLUXDB_DISK=false

# Per-provider 'was the enable flag set explicitly on CLI?' trackers.
# When true, auto-detect skips that provider's probe so an explicit
# --no-llama / --no-lms / --no-openclaw isn't overridden by what
# happens to be running on the host.
LLAMA_FLAG_EXPLICIT=false
LMS_FLAG_EXPLICIT=false
VLLM_FLAG_EXPLICIT=false
OPENCLAW_FLAG_EXPLICIT=false
MONITOR_MANAGER_FLAG_EXPLICIT=false
MONITOR_ALARM_FLAG_EXPLICIT=false
MONITOR_INFLUXDB_DISK_FLAG_EXPLICIT=false

# Path/URL overrides — set when the user customizes a value during the
# auto-detect prompts. Empty means "use the YAML default."
LLAMA_API_URL_OVERRIDE=""
LLAMA_LOG_FILE_OVERRIDE=""
LLAMA_SYSTEMD_UNIT_OVERRIDE=""
VLLM_SYSTEMD_UNIT_OVERRIDE=""
VLLM_API_URL_OVERRIDE=""
LLAMA_BIN_OVERRIDE=""
LLAMA_CONFIG_INI_OVERRIDE=""
LLAMA_BUILD_METHOD_OVERRIDE=""
LLAMA_BUILD_DIR_OVERRIDE=""
LLAMA_BUILD_BACKEND_OVERRIDE=""
LLAMA_BUILD_SCRIPT_OVERRIDE=""
# Setup-time llama.cpp install via install/install_llama.py (run as the agent
# user); wires LLAMA_BIN and the build method to the result.
INSTALL_LLAMA=false
LLAMA_INSTALLED_THIS_RUN=false   # set when this run installed llama.cpp
LLAMA_INSTALLED_METHOD="" LLAMA_INSTALLED_BACKEND=""   # method and backend of that install
INSTALL_LLAMA_METHOD="release_binary"
INSTALL_LLAMA_BACKEND="cpu"
LMS_API_URL_OVERRIDE=""
LMS_CMD_OVERRIDE=""
OPENCLAW_AGENTS_DIR_OVERRIDE=""
SKIP_SUDOERS=false
SKIP_SERVICE=false
SKIP_START=false        # --no-start: enable unit but don't `--now` it
ASSUME_YES=false           # auto-confirm uninstall destruction prompt
                           # (does NOT skip the prereq-install consent prompt —
                           # touching system packages always requires the user
                           # to type the confirmation themselves)
SKIP_PREREQ_INSTALL=false  # never offer to install prereqs; exit with the
                           # suggested command instead
DO_UNINSTALL=false          # --uninstall mode
INSTALL_PERF_UNITS=false    # drop example performance/powersave systemd units
FORCE_OVERWRITE_PERF=false  # replace existing perf units outright (backs up first)
VERBOSE=false               # print the perf-unit merge diff
BUILD_SCRIPT=/usr/local/llama-server/build-llama-cpp.sh   # the build script the sudo rules can allow

# Banner version — read from the agent source so it tracks
# llm-systems-agent.py's VERSION instead of drifting out of date.
VERSION="$(sed -n 's/^VERSION[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' \
  "$(dirname "$0")/../llm-systems-agent.py" 2>/dev/null | head -n1 || true)"
[[ -n "$VERSION" ]] || VERSION="unknown"

usage() {
  cat <<'EOF'
LLM Systems Agent — installer / uninstaller (Linux + macOS)

USAGE
  install.sh [FLAGS]              # default mode: install
  install.sh --update             # fetch latest agent/ + redeploy + restart
  install.sh --uninstall [FLAGS]  # remove the agent from this host

  See `--help` ADVANCED section for self-update / no-pull / debug flags.

INSTALL — agent identity
  --user USER
      Run-as user for the systemd unit / launchd plist (and sudoers entry
      on Linux). Default: llmsys. On Linux, if the default doesn't exist
      yet the installer offers to create it as a system user with
      home /home/llmsys and shell /bin/bash; on macOS it re-prompts for an
      existing username (auto-create isn't supported there).

  --install-dir DIR
      Where the agent files + venv + token cache live. Default: /opt/llm-systems-agent.
      A custom DIR has /llm-systems-agent appended automatically (unless it
      already ends in that name) so the agent never dumps files into a
      generic top-level directory.

  --hostname NAME
      Display name used everywhere this agent is identified: registry
      (admin tab → Agents), heartbeat logs on the manager, metric samples
      forwarded to the alarm engine, and the agent's own log heartbeat.
      Default: socket.gethostname() resolved at runtime. Use this when the
      OS hostname is generic (vagrant, ubuntu-22.04) or when you want to
      label one of several agents on the same host.

  --description TEXT
      Free-text label shown in the admin tab next to the agent (e.g.
      "Mac Mini M2 Pro — LMS host"). Quote the value if it contains
      spaces. The installer also prompts for this interactively when the
      flag isn't supplied.

  --manager-url URL
      Base URL of the LLM Systems Manager (e.g. http://192.0.2.10:5000).
      The agent registers here on startup and forwards metrics.
      REQUIRED — if not passed on the CLI, the installer prompts and tests
      reachability before doing anything destructive. Non-interactive
      runs (no TTY) without --manager-url are refused.

  --enrollment-secret V   Secret new machines must send to register (Admin › Agents →
                          Manage ▾ → Enrollment). Also LLMSYS_ENROLLMENT_SECRET.
  --ca-fingerprint FP     SHA-256 fingerprint of the manager's CA (same place). The
                          installer fetches the CA, checks it, and the agent talks
                          TLS from its first request. Also LLMSYS_CA_FINGERPRINT.
                          With --update it replaces the stored CA.

  --alarm-engine-url URL
      Base URL of the alarm engine the agent should push samples to
      (e.g. http://10.0.0.5:8081). Optional. When omitted, the installer
      reads [manager].alarm_engine_url from the local manager TOML if the
      manager is installed on this host, otherwise falls back to deriving
      <manager-host>:8081. Pass this when the AE lives on a different
      host than the manager AND the manager is not on this host.

  --role auto|llama_host|lms_host|vllm_host|mixed
      Role label sent in the registration. Default: auto.
      With 'auto', the installer probes the host:
        - llama.cpp:  pgrep llama-server, then HTTP probe at 127.0.0.1:8080/:9931,
                      then prompt for paths. Verifies --metrics flag is set
                      on the systemd unit.
        - LM Studio:  pgrep lmstudio/lm-studio, then HTTP at 127.0.0.1:1234,
                      then 'lms status' if the binary is on PATH, then prompt.
        - vLLM:       a running server or its service, on any port and under
                      any service name, also in Docker; else offer to install.
        - OpenClaw:   ~/.openclaw, then gateway process on :18789, then
                      'which openclaw', then prompt. Optionally writes the
                      8 'openclaw config set' commands to enable OTEL push
                      to the alarm engine.
      Any explicit role disables the probe — use it when you want to
      override what would be auto-detected.

INSTALL — provider toggles (default OFF for all)
  --enable-perf  /  --no-perf
      Set PERF_CONTROLLER_ENABLED in agent_config.yaml. When true, the
      agent's power arbiter switches the 'performance' / 'powersave' systemd
      units from the reconciled model residency (any model loading/loaded ->
      performance). Linux only.
      Implies --install-perf-units (drops the example units so the controller
      has targets; existing tuned units are never overwritten).
      When this is set (or --install-perf-units is set), the installer
      will additionally check for liquidctl (cooler control via USB HID)
      and offer to install it from upstream PyPI if it's missing —
      requires interactive consent; never auto-installs.

  --enable-llama /  --no-llama
      Set LLAMA_ENABLED. The agent proxies llama.cpp lifecycle endpoints and
      reconciles model state from the server API.

  --install-llama[=METHOD]   (--llama-backend BACKEND)
      With --role auto (the default), install llama.cpp during setup when none
      is detected, reusing the agent's install machinery (install_llama.py).
      METHOD is source|release_binary|conda|homebrew (default release_binary);
      --llama-backend selects cpu|cuda|vulkan|rocm|metal (default cpu). The
      install runs as the agent user; LLAMA_BIN and the build method are wired
      to the result. With a TTY and no flag, the installer prompts to install
      when no running llama-server is found.

  --enable-vllm  /  --no-vllm    (--vllm-unit UNIT)
      Set VLLM_ENABLED. The agent probes the vLLM OpenAI server and proxies
      its lifecycle via the systemd unit (default vllm.service).
      --no-vllm also stops the agent from turning vLLM on by itself later;
      on a host that already has a config, it turns vLLM off there.

  --install-vllm[=VENV_DIR]
      pip-install vLLM into a dedicated venv (default /opt/vllm) as the agent
      user and offer a starter systemd unit. Linux + NVIDIA only (pre-built
      wheels need driver CUDA >= 12.8). With --role auto, a TTY, and no vllm
      flag, the installer prompts to install when no vLLM is found.

  --enable-lms   /  --no-lms
      Set (LM Studio) LMS_ENABLED. The agent collects 'lms ps' / 'lms server status'
      and posts the LM Studio dashboard payload to the manager.

  --enable-openclaw / --no-openclaw
      Set OPENCLAW_ENABLED. The agent reads ~/.openclaw/agents to surface
      OpenClaw analytics. With --role auto, the installer additionally
      offers to push OpenClaw OTEL telemetry to the alarm engine.

  --enable-monitor-manager / --no-monitor-manager
      Set MONITOR_MANAGER_ENABLED. The agent runs lightweight latency
      probes against MANAGER_URL each META_PERF_INTERVAL_S seconds and
      emits results under source=manager_self_monitor for graphing on
      the dashboard's Self-Monitor cards. Additive to --role; works
      alongside any inference-provider role.

  --enable-monitor-alarm / --no-monitor-alarm
      Set MONITOR_ALARM_ENGINE_ENABLED. As above but probes ALARM_ENGINE_URL
      and also probes InfluxDB directly (write + 5m/24h queries + disk
      usage). When --role auto is set on Linux, both monitor flags are
      flipped on automatically if the matching systemd unit
      (llm-systems-manager.service / llm-systems-alarm-engine.service)
      is active on the host.

  Log-file watcher (no CLI flag — rules are per-site)
      LOG_WATCH_ENABLED + LOG_WATCH_RULES in agent_config.yaml. The agent
      tails the listed log files, regex-matches new lines, and POSTs each
      match to ALARM_ENGINE_URL/api/alarm/ingest as a generic alert.
      See the example file for the rule schema. Offsets persist across
      restarts in data/log-watch-state.json so historical lines don't
      re-fire.

INSTALL — system integration
  --no-sudoers
      Skip dropping /etc/sudoers.d/llm-systems-agent. Set this if the agent
      will not run perf controller or llama.cpp systemctl actions. Linux
      only. With llama enabled this also leaves the svcconfig helper
      (llama ExecStart editor) uninstalled — /llama/server/svcconfig
      reports unavailable, and root --update won't install the helper
      while the sudoers opt-out is in place.

  --no-service
      Skip enabling the systemd unit (Linux) / launchd plist (macOS).
      Useful for staged installs where you want to run the agent manually
      first.

  --no-start
      Install + enable the systemd unit / launchd plist as usual, but do
      not start it. The operator (or the universal installer) decides
      when to start. Linux + macOS.

  --install-perf-units
      Install example performance.service + powersave.service into
      /etc/systemd/system/. An existing unit is MERGED with the shipped
      example: uncommented / edited / added lines stay, upstream header
      and example comments refresh, lines upstream dropped go away, and a
      <unit>.bak-<timestamp> backup is written first. --update does the
      same merge for units already installed. Drop-ins under
      <unit>.d/override.conf are never touched. Linux only.

  --force-overwrite-perf-units
      Replace existing units with the examples outright instead of
      merging. Backs up the originals to <unit>.bak-<timestamp> first.

  --verbose
      Print the unified diff for each merged perf unit.

INSTALL — prompts
  --no-prereq-install
      If prerequisites (python3, venv, ensurepip, visudo, systemctl) are
      missing, exit 1 with the suggested apt/dnf/brew command instead of
      offering to install them.

  -y, --yes
      Auto-confirm the uninstall destruction prompt. Does NOT cover the
      prereq-install consent prompt — system-package installs always
      require interactive 'y' to be typed.

UPDATE
  --update
      Update the installed agent to the latest version:
        1. Download the agent/ subdir of the upstream repo as a tarball
           and atomically replace <INSTALL_DIR>/src/agent. Anything else
           in <INSTALL_DIR>/src is scrubbed (no .git/, no toplevel files).
        2. Redeploy llm-systems-agent.py + buffered_metric_client.py
        3. Refresh venv against the latest requirements.txt
        4. Append any NEW top-level keys from agent_config.yaml.example
           to the live agent_config.yaml (commented, for review).
        5. Refresh the systemd unit / launchd plist
        6. Restart the service

      Existing agent_config.yaml values are never overwritten. Token
      cache + registry entry on the manager survive untouched. The
      upstream URL is hardcoded — see source for the constant — to
      prevent install-time flag tampering from establishing a persistent
      code-execution channel.

UNINSTALL
  --uninstall
      Stop + disable the systemd service / launchd plist, remove the unit
      file, sudoers snippet, install directory, and rotated agent log
      files. Does NOT delete the agent's entry from the manager's registry
      — remove that from the Admin tab → Agents if you want a clean slate
      there too.

GENERAL
  -h, --help
      Show this message and exit.

ADVANCED (rarely needed; safe to ignore in normal operation)

  --no-pull
      Skip the upstream fetch in --update — redeploy from whatever is
      already in <INSTALL_DIR>/src/agent. Useful when iterating on
      local changes staged into src/agent by hand. The 99% case is
      to leave this off. The root helper, the sudo rules, the service
      file and the perf units always come from the installer you run.

  --own-source
      With --update: deploy the agent code beside this installer instead
      of fetching it. Used when the whole system is updated on this host.

  --from-self-update
      Internal flag used by the agent's /agent/self-update endpoint
      when an operator clicks Update in the admin tab. Implies:
        --update + --skip-service-refresh + --skip-service-restart
      Both skips are because the agent (running as a regular user)
      doesn't have sudoers for `tee /etc/systemd/...` or `systemctl
      restart llm-systems-agent`. Instead the agent SIGTERMs itself
      after the install; systemd Restart=always brings the new code up.
      Operators should use plain --update (or --no-pull); this flag
      is only intended for the agent path.

  --skip-service-refresh
      Skip rewriting /etc/systemd/system/llm-systems-agent.service
      (Linux) or the launchd plist (macOS). Useful when running under
      a restricted shell lacking sudoers for tee, or when you've
      manually customized the unit and want code-only updates.

  --skip-service-restart
      Skip the final `systemctl restart` / `launchctl load -w`.
      Useful when the caller will restart the service some other way.

EXAMPLES
  Install with auto-detected role (probes the host):
      ./install.sh

  Linux llama.cpp host with perf controller, on a fresh box that has no
  performance/powersave units yet:
      ./install.sh --role llama_host --enable-llama --enable-perf \
                   --install-perf-units

  Server running LM Studio:
      ./install.sh --role lms_host --enable-lms

  Uninstall without prompts:
      ./install.sh --uninstall --yes
EOF
}

DO_UPDATE=false       # --update mode: redeploy code + restart; keep config
NO_PULL=false         # --no-pull: skip the upstream tarball fetch in --update.
                       # Default behavior is to download agent/ from upstream
                       # and atomically replace <INSTALL_DIR>/src/agent before
                       # redeploying. Use --no-pull when iterating on local
                       # changes staged into src/agent by hand.
OWN_SOURCE=false       # --own-source: deploy the agent code beside this installer (implies --no-pull)
FROM_SELF_UPDATE=false # set when install.sh is invoked by the agent's
                       # /agent/self-update endpoint. Implies --update +
                       # --skip-service-refresh + --skip-service-restart.
                       # The agent SIGTERMs itself after the install; systemd
                       # Restart=always brings the new code up.
SKIP_SERVICE_REFRESH=false   # don't rewrite the systemd unit / launchd plist
SKIP_SERVICE_RESTART=false   # don't issue systemctl restart at end of update

_need_arg() {
  if [[ -z "${2:-}" || "${2:-}" == --* ]]; then
    echo "ERROR: $1 requires a value" >&2
    exit 2
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --user)         _need_arg "$1" "${2:-}"; USER_ARG="$2"; USER_ARG_EXPLICIT=true; shift 2 ;;
    --install-dir)  _need_arg "$1" "${2:-}"; INSTALL_DIR="$2"; INSTALL_DIR_EXPLICIT=true; shift 2 ;;
    --hostname)     _need_arg "$1" "${2:-}"; HOSTNAME_OVERRIDE="$2"; shift 2 ;;
    --description)  _need_arg "$1" "${2:-}"; DESCRIPTION_OVERRIDE="$2"; shift 2 ;;
    --manager-url)  _need_arg "$1" "${2:-}"; MANAGER_URL="$2"; MANAGER_URL_EXPLICIT=true; shift 2 ;;
    --enrollment-secret) _need_arg "$1" "${2:-}"; ENROLLMENT_SECRET="$2"; shift 2 ;;
    --ca-fingerprint)    _need_arg "$1" "${2:-}"; CA_FINGERPRINT="$2"; shift 2 ;;
    --alarm-engine-url) _need_arg "$1" "${2:-}"; ALARM_ENGINE_URL="$2"; ALARM_ENGINE_URL_EXPLICIT=true; shift 2 ;;
    --role)         _need_arg "$1" "${2:-}"; ROLE="$2"; shift 2 ;;
    --enable-perf)  ENABLE_PERF=true;  PERF_FLAG_EXPLICIT=true; shift ;;
    --no-perf)      ENABLE_PERF=false; PERF_FLAG_EXPLICIT=true; shift ;;
    --enable-llama) ENABLE_LLAMA=true;     LLAMA_FLAG_EXPLICIT=true;    shift ;;
    --no-llama)     ENABLE_LLAMA=false;    LLAMA_FLAG_EXPLICIT=true;    shift ;;
    --install-llama)     INSTALL_LLAMA=true; shift ;;
    --install-llama=*)   INSTALL_LLAMA=true; INSTALL_LLAMA_METHOD="${1#*=}"; shift ;;
    --llama-backend)     _need_arg "$1" "${2:-}"; INSTALL_LLAMA_BACKEND="$2"; shift 2 ;;
    --enable-lms)   ENABLE_LMS=true;       LMS_FLAG_EXPLICIT=true;      shift ;;
    --no-lms)       ENABLE_LMS=false;      LMS_FLAG_EXPLICIT=true;      shift ;;
    --enable-vllm)  ENABLE_VLLM=true;      VLLM_FLAG_EXPLICIT=true;     shift ;;
    --no-vllm)      ENABLE_VLLM=false;     VLLM_FLAG_EXPLICIT=true;     shift ;;
    --vllm-unit)    _need_arg "$1" "${2:-}"; VLLM_SYSTEMD_UNIT_OVERRIDE="$2"; shift 2 ;;
    --install-vllm)   INSTALL_VLLM=true; shift ;;
    --install-vllm=*) INSTALL_VLLM=true; VLLM_VENV_DIR="${1#*=}"; shift ;;
    --enable-openclaw) ENABLE_OPENCLAW=true; OPENCLAW_FLAG_EXPLICIT=true; shift ;;
    --no-openclaw)  ENABLE_OPENCLAW=false; OPENCLAW_FLAG_EXPLICIT=true; shift ;;
    --enable-imggen)   ENABLE_IMGGEN=true;   IMGGEN_FLAG_EXPLICIT=true;   shift ;;
    --no-imggen)       ENABLE_IMGGEN=false;  IMGGEN_FLAG_EXPLICIT=true;   shift ;;
    --enable-monitor-manager) ENABLE_MONITOR_MANAGER=true;  MONITOR_MANAGER_FLAG_EXPLICIT=true; shift ;;
    --no-monitor-manager)     ENABLE_MONITOR_MANAGER=false; MONITOR_MANAGER_FLAG_EXPLICIT=true; shift ;;
    --enable-monitor-alarm)   ENABLE_MONITOR_ALARM=true;    MONITOR_ALARM_FLAG_EXPLICIT=true;   shift ;;
    --no-monitor-alarm)       ENABLE_MONITOR_ALARM=false;   MONITOR_ALARM_FLAG_EXPLICIT=true;   shift ;;
    --enable-monitor-influxdb-disk) ENABLE_MONITOR_INFLUXDB_DISK=true;  MONITOR_INFLUXDB_DISK_FLAG_EXPLICIT=true; shift ;;
    --no-monitor-influxdb-disk)     ENABLE_MONITOR_INFLUXDB_DISK=false; MONITOR_INFLUXDB_DISK_FLAG_EXPLICIT=true; shift ;;
    --no-sudoers)   SKIP_SUDOERS=true; shift ;;
    --no-service)   SKIP_SERVICE=true; shift ;;
    --no-start)     SKIP_START=true;   shift ;;
    -y|--yes)       ASSUME_YES=true; shift ;;
    --no-prereq-install) SKIP_PREREQ_INSTALL=true; shift ;;
    --install-perf-units) INSTALL_PERF_UNITS=true; shift ;;
    --force-overwrite-perf-units) FORCE_OVERWRITE_PERF=true; shift ;;
    --verbose)      VERBOSE=true; shift ;;
    --uninstall)    DO_UNINSTALL=true; shift ;;
    --update)       DO_UPDATE=true; shift ;;
    --no-pull)      NO_PULL=true; shift ;;
    --own-source)   OWN_SOURCE=true; NO_PULL=true; shift ;;
    --from-self-update) DO_UPDATE=true; FROM_SELF_UPDATE=true; SKIP_SERVICE_REFRESH=true; SKIP_SERVICE_RESTART=true; shift ;;
    --skip-service-refresh) SKIP_SERVICE_REFRESH=true; shift ;;
    --skip-service-restart) SKIP_SERVICE_RESTART=true; shift ;;
    -h|--help)      usage; exit 0 ;;
    *) echo "Unknown flag: $1" >&2; exit 2 ;;
  esac
done

# Adds .service to a --vllm-unit name that has no suffix.
if [[ -n "$VLLM_SYSTEMD_UNIT_OVERRIDE" && "$VLLM_SYSTEMD_UNIT_OVERRIDE" != *.service ]]; then
  VLLM_SYSTEMD_UNIT_OVERRIDE+=".service"
fi

# Validate --role against the set the rest of the system understands.
# `auto` is included because the auto-detect path resolves it to one of
# the explicit roles before registration.
case "$ROLE" in
  auto|llama_host|lms_host|vllm_host|mixed|system_only) ;;
  *)
    echo "ERROR: --role must be one of: auto, llama_host, lms_host, vllm_host, mixed, system_only (got '$ROLE')" >&2
    exit 2
    ;;
esac

# Mutually exclusive top-level modes
if $DO_UNINSTALL && $DO_UPDATE; then
  echo "ERROR: --uninstall and --update are mutually exclusive" >&2
  exit 2
fi

OS_KERNEL="$(uname -s)"
case "$OS_KERNEL" in
  Linux)  AGENT_OS="linux" ;;
  Darwin) AGENT_OS="macos" ;;
  *) echo "Unsupported OS: $OS_KERNEL" >&2; exit 1 ;;
esac

# Colorize OK / WARN / ERR markers when stdout is a TTY. Falls back to
# plain glyphs in pipes / log captures so journalctl stays readable.
if [[ -t 1 ]]; then
  _C_GREEN=$'\033[0;32m'; _C_YELLOW=$'\033[0;33m'; _C_RED=$'\033[0;31m'
  _C_DIM=$'\033[2m';      _C_OFF=$'\033[0m'
else
  _C_GREEN=""; _C_YELLOW=""; _C_RED=""; _C_DIM=""; _C_OFF=""
fi
_ok()      { echo "  ${_C_GREEN}✓${_C_OFF} $*"; }
_warn()    { echo "  ${_C_YELLOW}⚠${_C_OFF} $*"; }

# Inline copy of lib-common.sh's native-package guard (#416); keep in sync.
_guard_native_agent_package() {
  [[ "$AGENT_OS" == "linux" ]] || return 0
  [[ "${LLMSYS_IGNORE_NATIVE_PACKAGE:-0}" == "1" ]] && return 0
  local found=1
  if command -v dpkg-query >/dev/null 2>&1; then
    dpkg-query -W -f='${db:Status-Status}' llm-systems-agent 2>/dev/null \
      | grep -qE '^(installed|unpacked|half-configured|half-installed)$' && found=0
  fi
  if (( found )) && command -v rpm >/dev/null 2>&1; then
    rpm -q llm-systems-agent >/dev/null 2>&1 && found=0
  fi
  (( found )) && return 0
  echo "ERROR: the agent on this host is managed by the native llm-systems-agent package." >&2
  echo "  Running this installer would shadow the packaged unit and desync the package" >&2
  echo "  database (#416)." >&2
  echo "  Upgrade with:  apt install <new .deb>   or   dnf upgrade <new .rpm>" >&2
  echo "  Remove with:   apt purge llm-systems-agent   or   dnf remove llm-systems-agent" >&2
  echo "  (set LLMSYS_IGNORE_NATIVE_PACKAGE=1 to override)" >&2
  exit 2
}
_guard_native_agent_package
_err()     { echo "  ${_C_RED}✗${_C_OFF} $*" >&2; }
_section() { echo; echo "── $* ──────────────────────────────────────────────────"; }

SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"
TMPL_DIR="$SRC_DIR/install"
# The folder of the installer that is running. Every root step reads its templates and scripts from here;
# --update moves only SRC_DIR, the code that is copied for the agent's user.
INSTALLER_DIR="$TMPL_DIR"

if $INSTALL_DIR_EXPLICIT; then
  INSTALL_DIR="${INSTALL_DIR%/}"
  if [[ "$(basename "$INSTALL_DIR")" != "llm-systems-agent" ]]; then
    INSTALL_DIR="$INSTALL_DIR/llm-systems-agent"
  fi
elif [[ "$AGENT_OS" == "macos" ]]; then
  # macOS has no sudo escalation here ($SUDO is empty) and the run user can't
  # write /opt, so default the install dir under the run user's home (#160).
  _mac_home="$(eval echo "~$USER_ARG" 2>/dev/null || true)"
  [[ -z "$_mac_home" || "$_mac_home" == "~$USER_ARG" ]] && _mac_home="/Users/$USER_ARG"
  INSTALL_DIR="$_mac_home/llm-systems-agent"
fi

# Populate the global _required_install_files from the CURRENT $SRC_DIR/$TMPL_DIR.
# Called for the initial preflight and again in --update after SRC_DIR is
# re-pointed at the fetched tree, so the post-fetch check sees the right paths.
_compute_required_install_files() {
  _required_install_files=(
    "$SRC_DIR/llm-systems-agent.py"
    "$SRC_DIR/buffered_metric_client.py"
    "$SRC_DIR/_utils.py"
    "$SRC_DIR/_best_effort.py"
    "$SRC_DIR/telemetry_report.py"
    "$SRC_DIR/_bench_replay.py"
    "$SRC_DIR/agent_context.py"
    "$SRC_DIR/stream_pool.py"
    "$SRC_DIR/frozen_self_update.py"
    "$SRC_DIR/unified_config_reader.py"
    "$SRC_DIR/agent_config.yaml.example"
    "$TMPL_DIR/requirements.txt"
    "$TMPL_DIR/requirements-monitor.txt"
    "$SRC_DIR/collectors/__init__.py"
    "$SRC_DIR/collectors/_shared.py"
    "$SRC_DIR/collectors/gpu.py"
    "$SRC_DIR/collectors/ups.py"
    "$SRC_DIR/collectors/liquidctl.py"
    "$SRC_DIR/collectors/system.py"
    "$SRC_DIR/providers/__init__.py"
    "$SRC_DIR/providers/_shared.py"
    "$SRC_DIR/providers/lms.py"
    "$SRC_DIR/providers/llama.py"
    "$SRC_DIR/providers/llama_counters.py"
    "$SRC_DIR/providers/llama_sse.py"
    "$SRC_DIR/providers/terminal.py"
    "$SRC_DIR/providers/vllm.py"
    "$SRC_DIR/bench/speed_bench.py"
    "$SRC_DIR/bench/requirements-bench.txt"
    "$TMPL_DIR/detect_llama.py"
    "$TMPL_DIR/detect_lms.py"
    "$TMPL_DIR/detect_vllm.py"
  )
  case "$(uname -s)" in
    Linux)
      _required_install_files+=("$TMPL_DIR/llm-systems-agent.service.tmpl")
      _required_install_files+=("$TMPL_DIR/llm-systems-agent.sudoers.tmpl")
      _required_install_files+=("$TMPL_DIR/llm-svcconfig-apply.sh.tmpl")
      _required_install_files+=("$TMPL_DIR/vllm.service.tmpl")
      ;;
    Darwin)
      _required_install_files+=("$TMPL_DIR/com.llm-systems-agent.plist.tmpl")
      ;;
  esac
}
_compute_required_install_files
_missing_install_files=()
for _f in "${_required_install_files[@]}"; do
  # `-s` (file exists AND has non-zero size) so a zero-byte half-written
  # .py from a previous failed cp doesn't slip past the preflight.
  [[ -s "$_f" ]] || _missing_install_files+=("$_f")
done
if (( ${#_missing_install_files[@]} > 0 )); then
  echo "ERROR: required source files are missing or empty — refusing to install:" >&2
  for _f in "${_missing_install_files[@]}"; do
    echo "         - $_f" >&2
  done
  echo "       Re-clone the agent/ directory or extract the full tarball, then re-run." >&2
  exit 1
fi
unset _required_install_files _missing_install_files _f

# Need sudo for /opt + sudoers + systemctl on Linux
SUDO=""
if [[ "$AGENT_OS" == "linux" && $EUID -ne 0 ]]; then
  SUDO="sudo"
fi

# Self-update path runs as the agent user — no TTY, no sudo password
# prompt available, and the operations it needs (cp into INSTALL_DIR,
# chown of files the agent user already owns) don't actually require
# root. The two things that DO need root (systemd unit refresh + service
# restart) are already skipped via --skip-service-refresh /
# --skip-service-restart bundled into --from-self-update. So drop sudo
# entirely in this path; sudoers only grants systemctl + reload, never
# cp/chown, which is why the agent's sudo call was prompting for a
# password and failing.
if $FROM_SELF_UPDATE; then
  SUDO=""
fi

# Root steps read the files beside this installer, so with root it runs from a source tree, not from the agent's folder.
# _agent_dir is the agent's folder with links resolved, empty when this user can't enter it.
_agent_dir="$(cd "$INSTALL_DIR" 2>/dev/null && pwd -P)" || _agent_dir=""
if ! $DO_UNINSTALL && ! $FROM_SELF_UPDATE && [[ -n "$SUDO" || $EUID -eq 0 ]] && [[ -n "$_agent_dir" ]] \
   && [[ "$(cd "$INSTALLER_DIR" && pwd -P)/" == "$_agent_dir/"* ]]; then
  echo "ERROR: this installer is inside the agent's own folder ($INSTALL_DIR)." >&2
  echo "  Nothing was changed and the agent keeps running. Run the current installer instead:" >&2
  echo "      bash <(curl -fsSL https://get.llmsysmanager.com/install.sh) --mode 5 -- --update" >&2
  echo "  Without internet, run agent/install/install.sh --update --own-source from an unpacked release." >&2
  echo "  If update.sh started this on the manager's computer, you can also run update.sh again." >&2
  exit 1
fi

# Privilege preflight: every privileged step (useradd, /opt, systemd unit,
# sudoers) needs root. $SUDO is non-empty only for a Linux non-root normal
# install — verify that user can actually escalate, else fail fast with
# actionable guidance instead of a cryptic mid-flow sudo error.
if [[ -n "$SUDO" ]]; then
  if ! command -v sudo >/dev/null 2>&1; then
    _err "Agent install needs root, but 'sudo' is not installed."
    _err "  Re-run as root: open a root shell ('su -') and run this installer again."
    exit 1
  fi
  if ! sudo -v; then
    _err "Agent install needs root, but '$(id -un)' can't escalate via sudo"
    _err "  (not in the sudoers file, sudo auth failed, or no TTY for a password prompt)."
    _err "  Re-run as root, or have an administrator grant '$(id -un)' sudo access."
    exit 1
  fi
fi

# _run_as USER CMD ARGS... — run CMD as USER. Runs directly when already
# that user, else `sudo -u USER`, else `runuser -u USER` when sudo is
# absent (root-without-sudo hosts). Avoids the `$SUDO -u USER` pattern,
# which expands to a bare leading `-u` on macOS where $SUDO is empty.
_run_as() {
  local target="$1"; shift
  if [[ "$(id -un)" == "$target" ]]; then
    "$@"
  elif command -v sudo >/dev/null 2>&1; then
    sudo -u "$target" "$@"
  else
    runuser -u "$target" -- "$@"
  fi
}

# _prepare_install_dir — root's part in the install dir: creates it and gives the agent's user what is not its own yet.
# Works folder by folder without following links; a file that has a second name elsewhere is left as it is.
_prepare_install_dir() {
  [[ -d "$INSTALL_DIR" ]] || $SUDO mkdir -p "$INSTALL_DIR"
  if [[ "$AGENT_OS" != "linux" ]]; then
    # The same with the options BSD find and chown have.
    if (( EUID == 0 )); then
      env PATH=/usr/sbin:/usr/bin:/sbin:/bin find "$INSTALL_DIR" ! -user "$USER_ARG" \( -type d -o -links 1 \) \
        -execdir chown -h "$USER_ARG:$USER_GROUP" {} \;
      if [[ -n "$(env PATH=/usr/bin:/bin find "$INSTALL_DIR" ! -user "$USER_ARG" \( -type d -o -links 1 \) -print)" ]]; then
        echo "ERROR: could not give $INSTALL_DIR to $USER_ARG." >&2
        return 1
      fi
    fi
    return 0
  fi
  $SUDO env PATH=/usr/sbin:/usr/bin:/sbin:/bin find "$INSTALL_DIR" ! -user "$USER_ARG" \( -type d -o -links 1 \) \
    -execdir chown --no-dereference "$USER_ARG:$USER_GROUP" {} +
}

# _copy_in FROM TO NAME... — copies files or folders from FROM into a folder of the install dir:
# read by this installer, written by the agent's user. NAME may be a tar --exclude option.
_copy_in() {
  local from="$1" to="$2"; shift 2
  tar -C "$from" -cf - "$@" | _run_as "$USER_ARG" tar -C "$to" --no-same-owner -xmf -
}

# Run a command with pip's harmless "cache entry deserialization failed" warnings removed from stderr.
# Exit status preserved; the filter ignores Ctrl-C.
_pip_filter() {
  ("$@") 2> >(trap '' INT; grep -vi 'cache entry deserialization failed' >&2)
}

# _yaml_scalar FILE KEY
#   Naive top-level YAML scalar reader. Handles  KEY: value  with optional
#   single/double quotes. Doesn't try to parse nested structure — agent_config
#   keeps MANAGER_URL + TOKEN at the top level so this is enough.
# A quoted value is the quoted text; an unquoted one ends at a trailing " # comment".
# A file this user can't read is read through sudo.
_yaml_scalar() {
  local file="$1" key="$2" as=""
  [[ -r "$file" || ! -f "$file" ]] || as="${SUDO:-}"
  $as cat "$file" 2>/dev/null \
    | grep -E "^${key}:" \
    | head -1 \
    | sed -E "s/^${key}:[[:space:]]*//; /^[\"']/!s/(^|[[:space:]]+)#.*\$//; s/^\"([^\"]*)\".*\$/\\1/; s/^'([^']*)'.*\$/\\1/; s/[[:space:]]*\$//"
}

# _resolved_llama_unit
#   The configured llama systemd unit name — the interactive override, else the
#   existing agent_config.yaml, else the default. Threaded into the sudoers
#   grants, the svcconfig wrapper's unit path, and the self-update guard so a
#   non-default unit name doesn't silently break svcconfig. Sanitised to a
#   systemd unit charset so it's safe to substitute into sudoers.
_resolved_llama_unit() {
  local u="${LLAMA_SYSTEMD_UNIT_OVERRIDE:-}"
  if [[ -z "$u" && -f "$INSTALL_DIR/agent_config.yaml" ]]; then
    u="$(_yaml_scalar "$INSTALL_DIR/agent_config.yaml" LLAMA_SYSTEMD_UNIT)"
  fi
  [[ -n "$u" && "$u" =~ ^[A-Za-z0-9_.@-]+\.service$ ]] || u="llama_server.service"
  printf '%s' "$u"
}

# _runs_llama UNIT — prints yes, no, missing or unknown: whether this service runs llama-server.
# Asked as root, with the detector next to the running installer.
_runs_llama() {
  local _said=""
  _said="$($SUDO timeout -k 5 30 python3 -I -B "$INSTALLER_DIR/detect_vllm.py" --runs-llama "$1" \
           2>/dev/null </dev/null)" || _said=""
  case "$_said" in yes|no|missing) printf '%s' "$_said" ;; *) printf unknown ;; esac
}

# _granted_llama_unit — prints the llama service the installed sudoers file allows, never the agent's own.
_granted_llama_unit() {
  local u
  u="$($SUDO sed -n 's|^Cmnd_Alias LSA_LLAMA .*/systemctl start \([^, ]*\),.*|\1|p' /etc/sudoers.d/llm-systems-agent 2>/dev/null | head -1)" || u=""
  [[ "$u" =~ ^[A-Za-z0-9_][A-Za-z0-9_.@-]*\.service$ && "$u" != llm-systems-agent.service ]] && printf '%s' "$u"
  return 0
}

# _choose_llama_rights — sets LLAMA_RIGHTS_UNIT to the llama service the agent may control as root:
# the configured one when it is confirmed to run llama-server, else llama_server.service.
_choose_llama_rights() {
  local name kept raw fix="bash <(curl -fsSL https://get.llmsysmanager.com/install.sh) --mode 5 -- --update"
  LLAMA_RIGHTS_UNIT=llama_server.service
  name="$(_resolved_llama_unit)"
  raw="${LLAMA_SYSTEMD_UNIT_OVERRIDE:-$(_yaml_scalar "$INSTALL_DIR/agent_config.yaml" LLAMA_SYSTEMD_UNIT || true)}"
  if [[ -n "$raw" && "$raw" != "$name" ]]; then
    _warn "'$(_printable "$raw")' is not a full service name such as llama-server.service; the agent can't start or stop it."
  fi
  if [[ "$name" == llama_server.service ]]; then return 0; fi
  case "$(_runs_llama "$name")" in
    yes) LLAMA_RIGHTS_UNIT="$name" ;;
    missing)
      _warn "service $name is not installed on this computer; the agent can't start or stop it."
      echo "    After you add it, run the one-time root update: $fix" ;;
    no)
      _warn "service $name was not recognized as running llama-server; the agent can't start or stop it."
      echo "    Use the llama-server program itself in the service's start command, then run: $fix" ;;
    *)
      kept="$(_granted_llama_unit)"
      LLAMA_RIGHTS_UNIT="${kept:-llama_server.service}"
      _warn "service $name could not be checked for llama-server; what the agent may start and stop stays as it was" ;;
  esac
}

# _saved_vllm KEY — a value from the live agent_config.yaml, or nothing.
_saved_vllm() {
  local cfg="$INSTALL_DIR/agent_config.yaml"
  [[ -f "$cfg" ]] || return 0
  _yaml_scalar "$cfg" "$1" || true
}

# _vllm_saved_off — 0 iff the live config has VLLM_AUTODETECT off and no
# --vllm-unit was given.
_vllm_saved_off() {
  [[ -z "${VLLM_SYSTEMD_UNIT_OVERRIDE:-}" ]] || return 1
  case "$(_saved_vllm VLLM_AUTODETECT | tr '[:upper:]' '[:lower:]')" in false|no|off) return 0 ;; esac
  return 1
}

# _resolved_vllm_unit — same resolution chain for the vLLM unit name.
_resolved_vllm_unit() {
  local u="${VLLM_SYSTEMD_UNIT_OVERRIDE:-}"
  [[ -n "$u" ]] || u="$(_saved_vllm VLLM_SYSTEMD_UNIT)"
  [[ -z "$u" || "$u" == *.service ]] || u+=".service"
  [[ "$u" =~ ^[A-Za-z0-9_][A-Za-z0-9_.@-]*\.service$ ]] || u="vllm.service"
  printf '%s' "$u"
}

# _vllm_unit_exists UNIT — 0 iff systemd has this service.
_vllm_unit_exists() {
  command -v systemctl >/dev/null 2>&1 || return 1
  [[ -f "/etc/systemd/system/$1" ]] || systemctl cat "$1" >/dev/null 2>&1
}

# _vllm_rule_installed — 0 iff the installed sudoers file already has the vLLM rule.
_vllm_rule_installed() {
  $SUDO grep -q '^Cmnd_Alias LSA_VLLM' /etc/sudoers.d/llm-systems-agent 2>/dev/null
}

# _vllm_detected — 0 iff the detector found a vLLM service, a container, or a
# process that answered as vLLM.
_vllm_detected() {
  [[ "${VLLM_DETECTED_FOUND:-}" == true ]] || return 1
  [[ -n "${VLLM_DETECTED_UNIT:-}" || "${VLLM_DETECTED_CONTAINER:-}" == true \
     || "${VLLM_DETECTED_IDENTIFIED:-}" == true ]]
}

# _vllm_has_service — 0 iff a vLLM service is named by --vllm-unit or the config,
# was detected outside a container, exists, or already has its sudo rule.
_vllm_has_service() {
  [[ -n "${VLLM_SYSTEMD_UNIT_OVERRIDE:-}" || -n "$(_saved_vllm VLLM_SYSTEMD_UNIT)" ]] && return 0
  [[ -n "${VLLM_DETECTED_UNIT:-}" && "${VLLM_DETECTED_CONTAINER:-}" != true ]] && return 0
  _vllm_unit_exists "$(_resolved_vllm_unit)" || _vllm_rule_installed
}

# _vllm_grant_wanted — 0 iff --enable-vllm or --install-vllm was given, or vLLM
# is on (this run or the live config) and has a service.
_vllm_grant_wanted() {
  [[ "$INSTALL_VLLM" == "true" ]] && return 0
  if [[ "$ENABLE_VLLM" == "true" ]]; then
    $VLLM_FLAG_EXPLICIT && return 0
  elif [[ "$(_saved_vllm VLLM_ENABLED | tr '[:upper:]' '[:lower:]')" != "true" ]]; then
    return 1
  fi
  _vllm_has_service
}

# Runs detect_vllm.py once, for at most 30 s, and evals its VLLM_DETECTED_* lines.
# Hints are the saved address and service, else the agent's defaults. Skipped when the config has detection off.
_run_detect_vllm_py() {
  local _out="" _url="" _port=8000
  [[ -z "${VLLM_DETECT_RAN:-}" && "$AGENT_OS" == "linux" ]] || return 0
  if _vllm_saved_off; then return 0; fi
  VLLM_DETECT_RAN=1 VLLM_DETECT_FAILED=1
  VLLM_DETECTED_FOUND="" VLLM_DETECTED_RUNNING="" VLLM_DETECTED_CONTAINER="" VLLM_DETECTED_PORT=""
  VLLM_DETECTED_API_URL="" VLLM_DETECTED_STABLE_URL="" VLLM_DETECTED_MODEL="" VLLM_DETECTED_UNIT=""
  VLLM_DETECTED_UNIT_USER="" VLLM_DETECTED_NEEDS_KEY="" VLLM_DETECTED_IDENTIFIED=""
  command -v python3 >/dev/null 2>&1 || return 0
  _url="$(_saved_vllm VLLM_API_URL)"
  if [[ "$_url" =~ ^([A-Za-z]+://)?[^/]*:([0-9]+)(/.*)?$ ]]; then _port="${BASH_REMATCH[2]}"; fi
  if _out="$(timeout -k 5 30 python3 -I -B "$TMPL_DIR/detect_vllm.py" --port "$_port" \
             --unit "$(_resolved_vllm_unit)" --sh 2>/dev/null </dev/null)" \
     && [[ "$_out" == *VLLM_DETECTED_FOUND=* ]]; then
    eval "$_out"
    VLLM_DETECT_FAILED=""
  fi
}

# _runs_vllm UNIT — prints yes, no or unknown: whether this service runs vLLM.
# Asked as root, with the detector next to the running installer.
_runs_vllm() {
  local _said=""
  _said="$($SUDO timeout -k 5 30 python3 -I -B "$INSTALLER_DIR/detect_vllm.py" --runs-vllm "$1" \
           2>/dev/null </dev/null)" || _said=""
  case "$_said" in yes|no) printf '%s' "$_said" ;; *) printf unknown ;; esac
}

# _granted_vllm_unit — prints the vLLM service the installed sudoers file allows, if any.
_granted_vllm_unit() {
  local u
  _vllm_rule_installed || return 0
  u="$($SUDO sed -n 's|^Cmnd_Alias LSA_VLLM .*/systemctl start \([^, ]*\),.*|\1|p' /etc/sudoers.d/llm-systems-agent 2>/dev/null | head -1)"
  [[ "$u" =~ ^[A-Za-z0-9_][A-Za-z0-9_.@-]*\.service$ ]] && printf '%s' "$u"
  return 0
}

# _choose_vllm_rights — sets VLLM_RIGHTS_UNIT to the vLLM service the agent may control as root, or empty.
# A service only the config or an earlier rule names must run vLLM; --vllm-unit, detection and vllm.service are taken as is.
_choose_vllm_rights() {
  local name kept u last="" unknown=""
  VLLM_RIGHTS_UNIT=""
  _vllm_grant_wanted || return 0
  name="$(_resolved_vllm_unit)"
  if [[ -n "${VLLM_SYSTEMD_UNIT_OVERRIDE:-}" ]]; then
    VLLM_RIGHTS_UNIT="$name"
    return 0
  fi
  kept="$(_granted_vllm_unit)"
  for u in "$name" "$kept"; do
    if [[ -z "$u" || "$u" == "$last" ]]; then continue; fi
    last="$u"
    if [[ "$u" == vllm.service ]]; then VLLM_RIGHTS_UNIT="$u"; break; fi
    case "$(_runs_vllm "$u")" in
      yes) VLLM_RIGHTS_UNIT="$u"; break ;;
      no) _warn "service $u does not run vLLM; the agent can't start or stop it" ;;
      *) unknown=1
         if [[ "$u" == "$kept" ]]; then VLLM_RIGHTS_UNIT="$u"; break; fi ;;
    esac
  done
  if [[ -n "$unknown" ]]; then _warn "vLLM could not be checked; what the agent may start and stop stays as it was"; fi
}

# _root_helper_ours FILE — 0 iff this installed root helper is a file this installer wrote.
_root_helper_ours() {
  [[ -f "$1" && ! -L "$1" ]] && grep -q '^# Managed by llm-systems-agent installer' "$1" 2>/dev/null
}

# _write_vllm_off — turns vLLM and its detection off in the live agent_config.yaml,
# after a backup; every other line stays. Does nothing when both are off already.
_write_vllm_off() {
  local cfg="$INSTALL_DIR/agent_config.yaml" bak
  if [[ "$(_saved_vllm VLLM_ENABLED)" == "false" && "$(_saved_vllm VLLM_AUTODETECT)" == "false" ]]; then return 0; fi
  bak="$cfg.bak-vllm-$(date +%Y%m%d-%H%M%S)"
  _run_as "$USER_ARG" cp -p "$cfg" "$bak" || return 1
  _run_as "$USER_ARG" "${PYTHON3:-python3}" -I - "$cfg" <<'PYEOF' || return 1
import os, re, sys, tempfile

path = sys.argv[1]
with open(path, newline='') as fh:
    text = fh.read()
for key in ('VLLM_AUTODETECT', 'VLLM_ENABLED'):
    live = rf'^{key}:[ \t]*[^\s#]*'
    pattern = live if re.search(live, text, flags=re.M) else rf'^#[ \t]*{key}:[ \t]*[^\s#]*'
    if re.search(pattern, text, flags=re.M):
        text = re.sub(pattern, f'{key}: false', text, count=1, flags=re.M)
    else:
        text += ('' if not text or text.endswith('\n') else '\n') + f'{key}: false\n'
mode = os.stat(path).st_mode & 0o777
fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + '.', dir=os.path.dirname(path))
try:
    with os.fdopen(fd, 'w', newline='') as fh:
        os.fchmod(fd, mode)
        fh.write(text)
    os.replace(tmp, path)
except BaseException:
    os.unlink(tmp)
    raise
PYEOF
  _ok "agent_config.yaml: vLLM turned off (previous copy: $bak)"
}

# _find_vllm_for_update — on --update, a vLLM that is found counts as managed for
# this run: its service gets the sudo rule and log access. Never with --no-vllm; the config stays.
_find_vllm_for_update() {
  if $VLLM_FLAG_EXPLICIT && [[ "$ENABLE_VLLM" != true ]]; then return 0; fi
  if _vllm_grant_wanted; then return 0; fi
  _run_detect_vllm_py
  _vllm_detected || return 0
  ENABLE_VLLM=true
  if [[ -z "$VLLM_SYSTEMD_UNIT_OVERRIDE" && "${VLLM_DETECTED_CONTAINER:-}" != true \
        && -z "$(_saved_vllm VLLM_SYSTEMD_UNIT)" ]]; then
    VLLM_SYSTEMD_UNIT_OVERRIDE="${VLLM_DETECTED_UNIT:-}"
  fi
  if _vllm_grant_wanted; then _ok "vLLM found on this computer"; fi
}

# _grant_vllm_journal_access — on hosts that manage vLLM, lets the agent read
# its log; vLLM logs to journald only (applies on the agent's next start).
_grant_vllm_journal_access() {
  [[ "$AGENT_OS" == "linux" ]] || return 0
  _vllm_grant_wanted || return 0
  if $SUDO usermod -aG systemd-journal "$USER_ARG" 2>/dev/null; then
    _ok "$USER_ARG added to systemd-journal (vllm journal log access)"
  else
    _warn "could not add $USER_ARG to systemd-journal — vllm log tail will fail"
  fi
}

# _svcconfig_wrapper_version FILE
#   Echo the SVCCONFIG_WRAPPER_VERSION marker from FILE (installed helper or
#   staged template), or 0 if the file is unreadable / has no marker.
_svcconfig_wrapper_version() {
  local f="$1" v=""
  [[ -r "$f" ]] && v="$(sed -n 's/^# *SVCCONFIG_WRAPPER_VERSION=\([0-9][0-9]*\).*/\1/p' "$f" | head -1)"
  printf '%s' "${v:-0}"
}

# _svcconfig_wrapper_min_version FILE — oldest helper the agent code still works with (0 = unset).
_svcconfig_wrapper_min_version() {
  local f="$1" v=""
  [[ -r "$f" ]] && v="$(sed -n 's/^# *SVCCONFIG_WRAPPER_MIN_VERSION=\([0-9][0-9]*\).*/\1/p' "$f" | head -1)"
  printf '%s' "${v:-0}"
}

# _svcconfig_wrapper_unit_path FILE
#   Echo the UNIT_PATH baked into an installed wrapper, or empty.
_svcconfig_wrapper_unit_path() {
  local f="$1"
  [[ -r "$f" ]] || return 0
  sed -n "s/^UNIT_PATH='\(.*\)'\$/\1/p" "$f" | head -1
}

# _subst_tokens TEMPLATE_FILE TOKEN VALUE [TOKEN VALUE]... — render to stdout.
# Literal split-and-join (not sed) so & | \ in values can't corrupt output.
_subst_tokens() {
  local text token val out
  text="$(<"$1")"; shift
  while (( $# >= 2 )); do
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

# _install_dir_chars_ok DIR — 0 iff DIR is absolute and free of characters
# that break the rendered unit/plist/sudoers/YAML (whitespace, quotes, \, &, <, >).
_install_dir_chars_ok() {
  [[ "$1" == /* && "$1" != *[[:space:]\"\'\\\&\<\>]* ]]
}

# _xml_escape VALUE — emit VALUE with &, <, > escaped for a plist <string>.
_xml_escape() {
  local s="$1" out="" c i
  for (( i=0; i<${#s}; i++ )); do
    c="${s:i:1}"
    case "$c" in
      '&') out+="&amp;" ;;
      '<') out+="&lt;" ;;
      '>') out+="&gt;" ;;
      *)   out+="$c" ;;
    esac
  done
  printf '%s' "$out"
}

# _install_root_file SRC MODE DEST — puts SRC at DEST, root-owned, in one step; on a failure DEST stays as it was.
_install_root_file() {
  if $SUDO install -m "$2" -o root -g root "$1" "$3.new" && $SUDO mv -f "$3.new" "$3"; then return 0; fi
  $SUDO rm -f "$3.new"
  return 1
}

# _install_svcconfig_helper UNIT DEST — renders the root helper for this service and installs it as DEST.
_install_svcconfig_helper() {
  local tmp rc=1
  tmp="$(mktemp)" || return 1
  if _subst_tokens "$TMPL_DIR/llm-svcconfig-apply.sh.tmpl" \
         '__UNIT_PATH__' "/etc/systemd/system/$1" \
         '__SYSTEMCTL__' /usr/bin/systemctl '__ETC__' /etc/systemd/system > "$tmp" \
     && _install_root_file "$tmp" 0755 "$2"; then rc=0; fi
  rm -f "$tmp"
  return "$rc"
}

# _only_root_can_change FILE — 0 iff FILE is a regular file and it, every folder above it and every link
# on the way belong to root, with no write access for a group or others.
_only_root_can_change() {
  local rest="/$1" cur="" part st owner mode links=0
  while :; do
    st="$($SUDO stat -c '%u %f' "${cur:-/}" 2>/dev/null)" || return 1
    owner="${st% *}" mode="$((16#${st#* }))"
    [[ "$owner" == 0 ]] || return 1
    if (( (mode & 0170000) == 0120000 )); then
      (( ++links <= 20 )) || return 1
      part="$($SUDO readlink "$cur")" || return 1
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

# _build_script_notice — one line when the installed rules allow the build script and the new ones will not.
_build_script_notice() {
  local s="$BUILD_SCRIPT" d="${BUILD_SCRIPT%/*}"
  $SUDO test -e "$s" && $SUDO grep -qF "$s" /etc/sudoers.d/llm-systems-agent 2>/dev/null || return 0
  _warn "the llama.cpp build script must belong to root, in a folder only root can change, to be run from the dashboard; to fix it run: sudo chown root:root $d $s && sudo chmod go-w $d $s, then the root update again"
}

# _render_sudoers LLAMA_UNIT VLLM_UNIT FILE — writes the sudo rules to FILE and validates them;
# without a VLLM_UNIT they have no vLLM root grants at all. The build script is allowed only while just root can change it.
_render_sudoers() {
  local _vout
  _subst_tokens "$TMPL_DIR/llm-systems-agent.sudoers.tmpl" \
      '${AGENT_USER}' "$USER_ARG" '${LLAMA_UNIT}' "$1" \
      '${VLLM_UNIT}' "${2:-vllm.service}" > "$3" || return 1
  if [[ -z "$2" ]]; then
    sed -i -e '/^Cmnd_Alias LSA_VLLM/,/llm-vllm-svcconfig-apply ""$/d' \
           -e 's/, LSA_VLLM$//' "$3" || return 1
  fi
  if ! _only_root_can_change "$BUILD_SCRIPT"; then
    sed -i -e "\\|^ *$BUILD_SCRIPT \"\", |d" "$3" || return 1
  fi
  if ! _vout="$($SUDO visudo -c -f "$3" 2>&1)"; then
    echo "ERROR: visudo validation failed for $3 — NOT installing sudoers." >&2
    printf '%s\n' "$_vout" | sed 's/^/    visudo: /' >&2
    return 1
  fi
}

# _root_helpers_copy save|restore|drop — copies both root helpers aside, puts them back as they
# were (a helper that wasn't there is removed), or deletes the copies.
_root_helpers_copy() {
  local f old
  for f in /usr/local/sbin/llm-svcconfig-apply /usr/local/sbin/llm-vllm-svcconfig-apply; do
    old="$f.llmsys-old"
    if [[ "$1" == restore ]] && ! $SUDO cmp -s "$old" "$f"; then
      if $SUDO test -e "$old"; then $SUDO mv -f "$old" "$f"; else $SUDO rm -f "$f"; fi
    fi
    $SUDO rm -f "$old"
    if [[ "$1" == save ]] && $SUDO test -e "$f"; then
      $SUDO cp -a "$f" "$old" || return 1
    fi
  done
}

# _apply_sudoers_and_wrapper — installs the root helpers and then the validated sudo rules (Linux).
# Returns 1 with the old rules and helpers in place when a step fails; a failed vLLM helper only leaves out the vLLM rule.
_apply_sudoers_and_wrapper() {
  local unit vunit="" tmp_sudoers sbin=/usr/local/sbin
  _choose_llama_rights
  unit="$LLAMA_RIGHTS_UNIT"
  if _choose_vllm_rights; then vunit="$VLLM_RIGHTS_UNIT"; fi
  _only_root_can_change "$BUILD_SCRIPT" || _build_script_notice
  tmp_sudoers="$(mktemp)" || return 1
  if ! _render_sudoers "$unit" "$vunit" "$tmp_sudoers"; then rm -f "$tmp_sudoers"; return 1; fi
  if ! $SUDO install -d -m 0755 "$sbin" || ! _root_helpers_copy save \
     || ! _install_svcconfig_helper "$unit" "$sbin/llm-svcconfig-apply"; then
    echo "ERROR: could not install $sbin/llm-svcconfig-apply — NOT installing sudoers." >&2
    echo "       To install the agent without start/stop control of the servers, add --no-sudoers." >&2
    _root_helpers_copy drop
    rm -f "$tmp_sudoers"; return 1
  fi
  _ok "svcconfig helper installed: /usr/local/sbin/llm-svcconfig-apply"
  # Second wrapper baked for the vLLM unit; no vLLM rule without it.
  if [[ -n "$vunit" ]]; then
    if _install_svcconfig_helper "$vunit" "$sbin/llm-vllm-svcconfig-apply"; then
      _ok "vllm svcconfig helper installed: /usr/local/sbin/llm-vllm-svcconfig-apply"
    else
      _warn "could not install $sbin/llm-vllm-svcconfig-apply; the agent can't start or stop vLLM"
      vunit=""
      if ! _render_sudoers "$unit" "" "$tmp_sudoers"; then
        _root_helpers_copy restore
        rm -f "$tmp_sudoers"; return 1
      fi
    fi
  fi
  if ! _install_root_file "$tmp_sudoers" 0440 /etc/sudoers.d/llm-systems-agent; then
    echo "ERROR: could not install /etc/sudoers.d/llm-systems-agent." >&2
    _root_helpers_copy restore
    rm -f "$tmp_sudoers"; return 1
  fi
  _ok "sudoers rules installed: /etc/sudoers.d/llm-systems-agent"
  _root_helpers_copy drop
  rm -f "$tmp_sudoers"
  if [[ -z "$vunit" ]] && _root_helper_ours "$sbin/llm-vllm-svcconfig-apply"; then
    $SUDO rm -f "$sbin/llm-vllm-svcconfig-apply"
    _ok "vllm svcconfig helper removed: /usr/local/sbin/llm-vllm-svcconfig-apply"
  fi
}

# _ensure_agent_state_dir
#   Create/own/tighten $INSTALL_DIR/state and offer to remove the legacy
#   /tmp state file. Linux only; called from both --update and fresh install.
_ensure_agent_state_dir() {
  [[ "$AGENT_OS" == "linux" ]] || return 0
  _run_as "$USER_ARG" mkdir -p "$INSTALL_DIR/state"
  _run_as "$USER_ARG" chmod 0750 "$INSTALL_DIR/state"
  local legacy_state="/tmp/llama-server-last-state" _ans
  if [[ -f "$legacy_state" && ! -L "$legacy_state" && -t 0 ]]; then
    read -rp "  Remove legacy state file $legacy_state (no longer used)? [y/N] " _ans
    case "$(printf '%s' "$_ans" | tr '[:upper:]' '[:lower:]')" in
      y|yes) $SUDO rm -f "$legacy_state"; echo "  ✓ removed" ;;
      *)     echo "  ✗ left in place" ;;
    esac
  fi
}

# _merge_perf_units install|update
#   Install the example performance/powersave units (install) or merge the
#   shipped example into units already on the host (both modes). Linux only.
_merge_perf_units() {
  local mode="$1" ex_dir="$TMPL_DIR/examples" merge_py="$TMPL_DIR/merge_perf_unit.py"
  [[ "$AGENT_OS" == "linux" ]] || return 0
  if [[ ! -d "$ex_dir" || ! -f "$merge_py" ]]; then
    if [[ "$mode" == "install" ]]; then
      echo "ERROR: example unit dir or merge helper not found under: $TMPL_DIR" >&2
      exit 1
    fi
    return 0
  fi
  # The system's python; the one in the agent's venv is not used here.
  local py="${PYTHON3:-}"
  [[ -n "$py" && -x "$py" ]] || py="$(command -v python3 || true)"
  if [[ -z "$py" ]]; then
    echo "  ⚠ python3 not found — perf units left as they are" >&2
    return 0
  fi
  local unit src dest header=false status line out
  local -a changed=() args
  for unit in performance.service powersave.service; do
    src="$ex_dir/$unit"
    dest="/etc/systemd/system/$unit"
    if [[ ! -f "$src" ]]; then
      echo "  WARNING: $src missing in source — skipping" >&2
      continue
    fi
    # update never adds units; it only refreshes the ones already installed.
    [[ -f "$dest" || "$mode" == "install" ]] || continue
    if ! $header; then
      echo
      echo "── Perf units (performance / powersave) ─────────────────────────────────"
      header=true
    fi
    args=(--example "$src" --dest "$dest")
    $FORCE_OVERWRITE_PERF && args+=(--force)
    $VERBOSE && args+=(--verbose)
    # Self-update runs unprivileged: report what a merge would change and
    # leave the root-owned unit for the operator's next root update.
    $FROM_SELF_UPDATE && args+=(--dry-run)
    if ! out="$($SUDO "$py" "$merge_py" "${args[@]}")"; then
      echo "  ✗ $unit: merge failed" >&2
      exit 1
    fi
    line="${out%%$'\n'*}"
    status="${line%% *}"
    case "$status" in
      unchanged) echo "  = $dest unchanged" ;;
      installed) changed+=("$unit"); echo "  ✓ installed $dest" ;;
      merged|replaced) changed+=("$unit"); echo "  ✓ ${line/$unit/$dest}" ;;
      would-*)
        echo "  ⚠ $dest: the shipped example changed; merging needs root. Run on this host:"
        echo "      sudo bash agent/install/install.sh --update   (from any agent checkout or tarball)"
        ;;
    esac
    if $VERBOSE && [[ "$out" == *$'\n'* ]]; then
      printf '%s\n' "${out#*$'\n'}" | sed 's/^/      /'
    fi
  done
  if (( ${#changed[@]} > 0 )); then
    $SUDO systemctl daemon-reload
    echo "  daemon-reload complete (${changed[*]})"
    echo "  trigger them with:  sudo systemctl reload-or-restart performance"
    echo "                      sudo systemctl reload-or-restart powersave"
    echo "  (the agent will trigger them automatically on model load/unload)"
    echo
    echo "  Tune for your hardware by editing the unit in place (edits survive"
    echo "  --update) or via:  sudo systemctl edit performance"
    echo "  See $ex_dir/README.md for examples."
  fi
  $header && echo "─────────────────────────────────────────────────────────────────────────"
  return 0
}

# _ensure_hf_cli USER HOME
#   Install the HuggingFace 'hf' CLI into the agent venv and symlink it to
#   ~/.local/bin/hf — the path the agent resolves for llama model downloads.
_ensure_hf_cli() {
  local user="$1" home="$2"
  [[ "$AGENT_OS" == "linux" ]] || return 0
  local pip="$INSTALL_DIR/venv/bin/pip"
  local venv_hf="$INSTALL_DIR/venv/bin/hf"
  local link_dir="$home/.local/bin" link="$home/.local/bin/hf"
  [[ -x "$pip" ]] || return 0
  _section "HuggingFace CLI (llama model downloads)"
  if ! _pip_filter _run_as "$user" "$pip" install --quiet --no-cache-dir -U huggingface_hub; then
    _warn "huggingface_hub install failed — 'hf' unavailable; model downloads will error until it's installed"
    return 0
  fi
  if [[ ! -x "$venv_hf" ]]; then
    _warn "huggingface_hub installed but no 'hf' entrypoint at $venv_hf — model downloads unavailable"
    return 0
  fi
  if [[ -e "$link" && ! -L "$link" ]]; then
    _ok "hf installed; existing $link left untouched"
    return 0
  fi
  _run_as "$user" mkdir -p "$link_dir" 2>/dev/null || true
  if _run_as "$user" ln -sfn "$venv_hf" "$link" 2>/dev/null; then
    _ok "hf available at $link"
  else
    _warn "could not symlink $link → $venv_hf; set HF_CLI_PATH=$venv_hf in agent_config.yaml"
  fi
}

# _effective_flag EXPLICIT CLI_VALUE CONFIG_KEY
#   Echo true/false: an explicitly-passed CLI flag wins, else deployed config.
_effective_flag() {
  local explicit="$1" cli="$2" key="$3" val
  if [[ "$explicit" == "true" ]]; then
    printf '%s' "$cli"
    return 0
  fi
  val="$(_yaml_scalar "$INSTALL_DIR/agent_config.yaml" "$key")"
  if [[ "$(printf '%s' "$val" | tr '[:upper:]' '[:lower:]')" == "true" ]]; then
    printf 'true'
  else
    printf 'false'
  fi
}

# _pip_install_if_enabled ENABLED REQFILE [LABEL]
#   pip-install REQFILE into the agent venv when ENABLED is "true".
_pip_install_if_enabled() {
  local enabled="$1" reqfile="$2" label="${3:-}"
  if [[ "$enabled" == "true" ]]; then
    _pip_filter _run_as "$USER_ARG" "$INSTALL_DIR/venv/bin/pip" install --quiet --no-cache-dir -r "$reqfile"
    if [[ -n "$label" ]]; then echo "  ✓ $label"; fi
  fi
  return 0
}

# _verify_tarball_sig TARBALL HEADERS_FILE CA_FILE ALLOW_INSECURE — verify CA signature
#   before extract; mandatory unless ALLOW_INSECURE=1 and no pinned CA. rc 0 ok, 1 reject.
_verify_tarball_sig() {
  local tarball="$1" headers="$2" ca="$3" allow_insecure="$4"
  local d; d="$(dirname "$tarball")"
  local sig_b64
  sig_b64="$(awk -F': ' 'tolower($1)=="x-agent-tarball-sig"{gsub(/\r/,"",$2); v=$2} END{print v}' "$headers" 2>/dev/null)"
  if [[ ! -f "$ca" ]]; then
    if [[ "$allow_insecure" == "1" ]]; then
      echo "  ⚠ no pinned CA ($ca) + LLMSYS_ALLOW_INSECURE_UPDATE=1 — skipping tarball signature check" >&2
      return 0
    fi
    echo "  ⚠ cannot verify update signature: pinned CA $ca missing — start the agent service so a heartbeat delivers the CA, then retry" >&2
    return 1
  fi
  if [[ -z "$sig_b64" ]]; then
    echo "  ⚠ manager did not sign the tarball (no X-Agent-Tarball-Sig header) — refusing update" >&2
    return 1
  fi
  if ! command -v openssl >/dev/null 2>&1; then
    echo "  ⚠ openssl not available to verify the update signature — refusing update" >&2
    return 1
  fi
  if ! printf '%s' "$sig_b64" | openssl base64 -d -A -out "$d/tarball.sig" 2>/dev/null || \
     [[ ! -s "$d/tarball.sig" ]]; then
    echo "  ⚠ malformed X-Agent-Tarball-Sig header — refusing update" >&2
    return 1
  fi
  if ! openssl x509 -in "$ca" -pubkey -noout > "$d/ca-pub.pem" 2>/dev/null; then
    echo "  ⚠ could not extract public key from $ca — refusing update" >&2
    return 1
  fi
  if ! openssl dgst -sha256 -verify "$d/ca-pub.pem" -signature "$d/tarball.sig" "$tarball" >/dev/null 2>&1; then
    echo "  ⚠ tarball signature verification FAILED — refusing update (tampering, or the manager CA changed: run push-ca-to-agents and retry)" >&2
    return 1
  fi
  echo "  ✓ tarball signature verified against pinned CA"
  return 0
}

# _fetch_agent_into DEST USER
#   Download agent/ as a tarball from the manager (GET /api/agent-tarball,
#   bearer-auth with the agent's registry token), extract only the agent/
#   subdir, and atomically replace $DEST/agent. Wipes everything else in
#   $DEST so the only thing left under it is agent/. No .git, no stale
#   toplevel files. Owner = USER. Returns rc=0 on success.
_fetch_agent_into() {
  local dest="$1" user="$2"
  local cfg="$INSTALL_DIR/agent_config.yaml"

  if [[ ! -f "$cfg" ]]; then
    echo "  ⚠ $cfg missing — cannot determine manager URL/token for fetch" >&2
    return 1
  fi
  local mgr_url tok_file tok
  mgr_url="$(_yaml_scalar "$cfg" MANAGER_URL)"
  if [[ -z "$mgr_url" ]]; then
    echo "  ⚠ MANAGER_URL missing in $cfg" >&2
    return 1
  fi
  # TOKEN_FILE in agent_config.yaml may be blank/commented — default to
  # <INSTALL_DIR>/data/token (matches the agent's own resolution logic).
  tok_file="$(_yaml_scalar "$cfg" TOKEN_FILE)"
  [[ -z "$tok_file" ]] && tok_file="$INSTALL_DIR/data/token"
  if ! _run_as "$user" test -r "$tok_file"; then
    echo "  ⚠ token file not readable: $tok_file" >&2
    echo "    (agent not yet approved by the manager? check Admin tab)" >&2
    return 1
  fi
  tok="$(_run_as "$user" cat "$tok_file" | tr -d '[:space:]')"
  if [[ -z "$tok" ]]; then
    echo "  ⚠ token file is empty: $tok_file" >&2
    return 1
  fi

  # The update payload runs as root; refuse a plaintext-HTTP (MITM-able)
  # manager URL unless the operator explicitly opts in for a trusted LAN.
  if [[ "$mgr_url" != https://* ]]; then
    if [[ "${LLMSYS_ALLOW_INSECURE_UPDATE:-}" == "1" ]]; then
      echo "  ⚠ fetching the agent update over plaintext HTTP (LLMSYS_ALLOW_INSECURE_UPDATE=1)." >&2
    else
      echo "  ⚠ refusing to fetch the agent update over a non-HTTPS URL: $mgr_url" >&2
      echo "    Use an https:// MANAGER_URL, or set LLMSYS_ALLOW_INSECURE_UPDATE=1 on a trusted LAN." >&2
      return 1
    fi
  fi

  local _ca_file; _ca_file="$(_yaml_scalar "$cfg" TLS_CA_FILE)"
  [[ -z "$_ca_file" ]] && _ca_file="data/tls-ca.pem"
  [[ "$_ca_file" != /* ]] && _ca_file="$INSTALL_DIR/$_ca_file"
  local _cacert=""
  [[ "$mgr_url" == https://* && -f "$_ca_file" ]] && _cacert="$_ca_file"

  local tmpdir; tmpdir="$(mktemp -d)"
  # The bearer header travels in a curl -K config file, not argv.
  printf 'header = "Authorization: Bearer %s"\n' "$tok" > "$tmpdir/curl-auth.cfg"
  echo "  Downloading agent/ from $mgr_url/api/agent-tarball"
  # Tries the manager's internal CA first, then the system trust store.
  if [[ -n "$_cacert" ]] && curl -fsSL --cacert "$_cacert" -K "$tmpdir/curl-auth.cfg" -D "$tmpdir/resp-headers" \
            "$mgr_url/api/agent-tarball" -o "$tmpdir/agent.tar.gz"; then
    echo "  ✓ downloaded using the manager's internal CA"
  elif curl -fsSL -K "$tmpdir/curl-auth.cfg" -D "$tmpdir/resp-headers" \
            "$mgr_url/api/agent-tarball" -o "$tmpdir/agent.tar.gz"; then
    [[ "$mgr_url" == https://* ]] && echo "  ✓ downloaded using the system's trusted certificates"
  else
    echo "  ⚠ download failed from $mgr_url/api/agent-tarball" >&2
    rm -rf "$tmpdir"
    return 1
  fi

  # Verify the manager's CA signature over the tarball before touching it.
  if ! _verify_tarball_sig "$tmpdir/agent.tar.gz" "$tmpdir/resp-headers" \
                           "$_ca_file" "${LLMSYS_ALLOW_INSECURE_UPDATE:-0}"; then
    rm -rf "$tmpdir"
    return 1
  fi

  # tar-slip guard: reject absolute paths, parent refs, and anything outside
  # agent/ before extracting as root — a member like ../ would escape tmpdir.
  local _bad_member
  _bad_member="$(tar -tzf "$tmpdir/agent.tar.gz" 2>/dev/null | awk '
    /^\// || /(^|\/)\.\.(\/|$)/ { print; exit }
    $0 !~ /^agent(\/|$)/        { print; exit }')"
  if [[ -n "$_bad_member" ]]; then
    echo "  ⚠ refusing tarball: unsafe member path: $_bad_member" >&2
    rm -rf "$tmpdir"
    return 1
  fi

  mkdir -p "$tmpdir/extract"
  if ! tar -xzf "$tmpdir/agent.tar.gz" -C "$tmpdir/extract"; then
    echo "  ⚠ tar extract failed" >&2
    rm -rf "$tmpdir"
    return 1
  fi
  if [[ ! -d "$tmpdir/extract/agent" ]]; then
    echo "  ⚠ tarball did not contain agent/" >&2
    rm -rf "$tmpdir"
    return 1
  fi

  _run_as "$user" rm -rf "$dest/agent.new"
  _run_as "$user" mkdir -p "$dest/agent.new"
  if ! _copy_in "$tmpdir/extract/agent" "$dest/agent.new" .; then
    echo "  ⚠ could not copy the new code to $dest" >&2
    rm -rf "$tmpdir"
    return 1
  fi
  _run_as "$user" rm -rf "$dest/agent"
  _run_as "$user" mv "$dest/agent.new" "$dest/agent"
  # Scrub anything in $dest that isn't agent/ — clears .git from prior
  # git-based installs, plus any toplevel README/LICENSE leftovers.
  (cd / && _run_as "$user" find "$dest" -mindepth 1 -maxdepth 1 ! -name agent -exec rm -rf {} +)

  rm -rf "$tmpdir"
}

# ──────────────────────────────────────────────────────────────────────────
# Uninstall mode — runs and exits before any install logic
# ──────────────────────────────────────────────────────────────────────────
if $DO_UNINSTALL; then
  # Discover the actual install dir from the systemd unit / launchd plist
  # when --install-dir wasn't explicitly passed. Otherwise an uninstall on
  # a host that used a custom --install-dir would silently target the
  # default /opt/llm-systems-agent (which doesn't exist), report success,
  # and leave the real install behind.
  if ! $INSTALL_DIR_EXPLICIT; then
    DISCOVERED=""
    if [[ "$AGENT_OS" == "linux" && -f /etc/systemd/system/llm-systems-agent.service ]]; then
      DISCOVERED="$(awk -F= '/^WorkingDirectory=/{print $2; exit}' \
                         /etc/systemd/system/llm-systems-agent.service 2>/dev/null || true)"
    elif [[ "$AGENT_OS" == "macos" && -f "$HOME/Library/LaunchAgents/com.llm-systems-agent.plist" ]]; then
      # WorkingDirectory key — the value is the line after it. grep -A1.
      DISCOVERED="$(awk '/<key>WorkingDirectory<\/key>/{getline; gsub(/.*<string>|<\/string>.*/,""); print; exit}' \
                         "$HOME/Library/LaunchAgents/com.llm-systems-agent.plist" 2>/dev/null || true)"
    fi
    if [[ -n "$DISCOVERED" && "$DISCOVERED" != "$INSTALL_DIR" ]]; then
      echo "  ⓘ found existing install at $DISCOVERED (from service definition);"
      echo "    using that instead of the default $INSTALL_DIR"
      INSTALL_DIR="$DISCOVERED"
    fi
  fi

  echo "── LLM Systems Agent UNINSTALLER ───────────────────────────────────────"
  echo "  OS:           $AGENT_OS"
  echo "  install-dir:  $INSTALL_DIR"
  echo
  echo "  This will:"
  if [[ "$AGENT_OS" == "linux" ]]; then
    echo "    • systemctl disable --now llm-systems-agent.service"
    echo "    • remove /etc/systemd/system/llm-systems-agent.service"
    echo "    • remove /etc/sudoers.d/llm-systems-agent and the agent's root helpers in /usr/local/sbin"
  else
    echo "    • launchctl unload ~/Library/LaunchAgents/com.llm-systems-agent.plist"
    echo "    • remove ~/Library/LaunchAgents/com.llm-systems-agent.plist"
  fi
  echo "    • rm -rf $INSTALL_DIR  (this WIPES the token cache, buffer, logs)"
  echo "    • leave the manager's registry entry alone — delete from Admin tab"
  echo "      if you want a clean slate there too"
  echo "─────────────────────────────────────────────────────────────────────────"
  echo

  if ! $ASSUME_YES; then
    read -rp "  Proceed with uninstall? [y/N] " REPLY
    case "$(printf '%s' "$REPLY" | tr '[:upper:]' '[:lower:]')" in
      y|yes) ;;
      *)
        echo "  Aborted."
        exit 1
        ;;
    esac
  fi

  echo
  echo "  Stopping + removing service…"
  if [[ "$AGENT_OS" == "linux" ]]; then
    if command -v systemctl >/dev/null 2>&1; then
      $SUDO systemctl disable --now llm-systems-agent.service 2>/dev/null || true
      $SUDO systemctl reset-failed llm-systems-agent.service 2>/dev/null || true
    fi
    if [[ -f /etc/systemd/system/llm-systems-agent.service ]]; then
      $SUDO rm -f /etc/systemd/system/llm-systems-agent.service
      $SUDO systemctl daemon-reload 2>/dev/null || true
      echo "    ✓ removed /etc/systemd/system/llm-systems-agent.service"
    fi
    if $SUDO test -f /etc/sudoers.d/llm-systems-agent; then
      $SUDO rm -f /etc/sudoers.d/llm-systems-agent
      echo "    ✓ removed /etc/sudoers.d/llm-systems-agent"
    fi
    for _helper in /usr/local/sbin/llm-{,vllm-}svcconfig-apply{,.llmsys-old}; do
      if _root_helper_ours "$_helper"; then
        $SUDO rm -f "$_helper"
        echo "    ✓ removed $_helper"
      fi
    done
  else
    PLIST="$HOME/Library/LaunchAgents/com.llm-systems-agent.plist"
    if [[ -f "$PLIST" ]]; then
      launchctl unload "$PLIST" 2>/dev/null || true
      rm -f "$PLIST"
      echo "    ✓ removed $PLIST"
    fi
  fi

  if [[ -d "$INSTALL_DIR" ]]; then
    echo "  Removing $INSTALL_DIR…"
    $SUDO rm -rf "$INSTALL_DIR"
    echo "    ✓ removed $INSTALL_DIR"
  else
    echo "  $INSTALL_DIR does not exist — skipping"
  fi

  # Optional: remove agent log files. Two locations to sweep:
  #   Linux: /var/log/llm-systems-manager/llm-systems-agent.log*
  #   macOS: ~/Library/Logs/llm-systems-agent/   (whole project subdir)
  if [[ "$AGENT_OS" == "linux" ]]; then
    LOG_GLOB="/var/log/llm-systems-manager/llm-systems-agent.log*"
    # shellcheck disable=SC2086
    if compgen -G $LOG_GLOB >/dev/null 2>&1; then
      $SUDO rm -f $LOG_GLOB
      echo "    ✓ removed agent log files under /var/log/llm-systems-manager/"
    fi
  else
    LOG_DIR="$HOME/Library/Logs/llm-systems-agent"
    if [[ -d "$LOG_DIR" ]]; then
      rm -rf "$LOG_DIR"
      echo "    ✓ removed agent log dir $LOG_DIR"
    fi
    # Also sweep the legacy top-level files from earlier installer
    # versions that put logs at ~/Library/Logs/llm-systems-agent.*.log
    rm -f "$HOME/Library/Logs/llm-systems-agent.log"* \
          "$HOME/Library/Logs/llm-systems-agent.stdout.log"* \
          "$HOME/Library/Logs/llm-systems-agent.stderr.log"* 2>/dev/null || true
  fi

  echo
  echo "── Uninstall complete ───────────────────────────────────────────────────"
  echo "  Reminder: the agent's entry in the manager's registry"
  echo "  ($MANAGER_URL → Admin tab → Agents) is NOT deleted by this script."
  echo "─────────────────────────────────────────────────────────────────────────"
  exit 0
fi

# ──────────────────────────────────────────────────────────────────────────
# Update mode — redeploy files, refresh venv, merge new config keys, restart
# ──────────────────────────────────────────────────────────────────────────
# Prints 64 lowercase hex digits for any accepted fingerprint spelling; rc 1 otherwise.
_normalize_fingerprint() {
  local v="${1:-}"
  v="$(printf '%s' "$v" | tr -d '[:space:]:' | tr '[:upper:]' '[:lower:]')"
  v="${v#sha256}"
  [[ "$v" =~ ^[0-9a-f]{64}$ ]] || return 1
  printf '%s' "$v"
}

# GET $MANAGER_URL/api/pki/ca; prints the JSON body (curl -k: the pin, not the chain, is the check).
_probe_pki_ca() {
  curl -fsSk -m 10 "$MANAGER_URL/api/pki/ca" 2>/dev/null
}

# Fetches the manager CA, checks it against CA_FINGERPRINT, keeps it in a temp file,
# and moves MANAGER_URL to the advertised https URL when the manager serves TLS.
_pin_manager_ca() {
  local want body tmp got https_url
  if ! command -v curl >/dev/null 2>&1 || ! command -v openssl >/dev/null 2>&1; then
    echo "ERROR: --ca-fingerprint needs curl and openssl" >&2
    return 1
  fi
  want="$(_normalize_fingerprint "$CA_FINGERPRINT")" || {
    echo "ERROR: --ca-fingerprint must be the SHA-256 fingerprint (64 hex digits, colons optional)" >&2
    return 1
  }
  body="$(_probe_pki_ca)" || { echo "ERROR: could not read $MANAGER_URL/api/pki/ca" >&2; return 1; }
  tmp="$(mktemp)"
  if ! printf '%s' "$body" | python3 -I -c 'import json,sys; d=json.load(sys.stdin); sys.stdout.write(d.get("ca_pem") or "")' > "$tmp" 2>/dev/null \
     || [[ ! -s "$tmp" ]]; then
    echo "ERROR: manager returned no CA certificate from $MANAGER_URL/api/pki/ca" >&2
    rm -f "$tmp"
    return 1
  fi
  https_url="$(printf '%s' "$body" | python3 -I -c 'import json,sys; print((json.load(sys.stdin).get("https_url") or "").rstrip("/"))')"
  got="$(openssl x509 -noout -fingerprint -sha256 -in "$tmp" 2>/dev/null | sed -E 's/.*=//' | tr -d ':' | tr '[:upper:]' '[:lower:]')"
  if [[ "$got" != "$want" ]]; then
    echo "ERROR: manager CA fingerprint does not match the pin" >&2
    echo "       served:  ${got:-<unreadable>}" >&2
    echo "       pinned:  $want" >&2
    rm -f "$tmp"
    return 1
  fi
  CA_PINNED_FILE="$tmp"
  MANAGER_URL_PRE_PIN="$MANAGER_URL"
  echo "  ✓ manager CA verified against the pinned fingerprint"
  if [[ "$https_url" == https://* ]]; then
    MANAGER_URL="$https_url"
    echo "  ✓ agent will talk to the manager over TLS from the start: $MANAGER_URL"
  else
    echo "  ⓘ manager TLS is off; the agent keeps $MANAGER_URL"
  fi
  _install_pinned_ca
}

# Copies the pinned CA to data/tls-ca.pem owned by the agent user; no-op until USER_GROUP is known.
_install_pinned_ca() {
  local dest="$INSTALL_DIR/data/tls-ca.pem"
  [[ -n "${USER_GROUP:-}" && -n "$CA_PINNED_FILE" && "$CA_PINNED_FILE" != "$dest" ]] || return 0
  _run_as "$USER_ARG" mkdir -p "$INSTALL_DIR/data"
  _place_file "$dest" 0644 < "$CA_PINNED_FILE"
  rm -f "$CA_PINNED_FILE"
  CA_PINNED_FILE="$dest"
}

# Writes stdin to DEST (MODE) as the agent's user: a private temp file beside DEST, then a
# rename, so a link at DEST is replaced, never followed.
_place_file() {
  _run_as "$USER_ARG" sh -c 'umask 077
    tmp="$(mktemp "$1.XXXXXX")" || exit 1
    if cat > "$tmp" && chmod "$2" "$tmp" && mv -f "$tmp" "$1"; then exit 0; fi
    rm -f "$tmp"
    exit 1' sh "$1" "$2"
}

# Replaces only the MANAGER_URL: line of an agent_config.yaml, atomically, keeping mode and owner.
_set_manager_url_in_config() {
  _run_as "$USER_ARG" python3 -I - "$1" "$2" <<'PYEOF'
import json, os, re, sys, tempfile
path, url = sys.argv[1], sys.argv[2]
with open(path, "rb") as f:
    lines = f.read().splitlines(keepends=True)
for i, line in enumerate(lines):
    m = re.match(rb"^MANAGER_URL:[ \t]*(\"[^\"]*\"|'[^']*'|[^\s#]*)(.*)$", line, re.DOTALL)
    if m:
        lines[i] = b"MANAGER_URL: " + json.dumps(url).encode() + m.group(2)
        break
else:
    sys.exit("MANAGER_URL line not found in " + path)
st = os.stat(path)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".agent_config.")
try:
    with os.fdopen(fd, "wb") as f:
        f.write(b"".join(lines))
        f.flush()
        os.fchmod(fd, st.st_mode & 0o7777)
        try:
            os.fchown(fd, st.st_uid, st.st_gid)
        except PermissionError:
            pass
    os.replace(tmp, path)
except BaseException:
    os.unlink(tmp)
    raise
PYEOF
}

# Writes the enrollment secret beside the token (0600); an update without a new value keeps the old file.
_write_enrollment_secret() {
  local dest="$INSTALL_DIR/data/enrollment-secret"
  if [[ -z "$ENROLLMENT_SECRET" ]]; then
    [[ "$DO_UPDATE" == true && -f "$dest" ]] && echo "  ⓘ enrollment secret kept from the previous install"
    return 0
  fi
  _run_as "$USER_ARG" mkdir -p "$INSTALL_DIR/data"
  printf '%s' "$ENROLLMENT_SECRET" | _place_file "$dest" 0600
  echo "  ✓ enrollment secret stored"
}

# _stop_if_installer_is_older TREE DONE — ends the update when this installer's root helper is too old for the
# agent code in TREE; DONE says what this run has changed so far.
_stop_if_installer_is_older() {
  local own min
  if $FROM_SELF_UPDATE || [[ "$AGENT_OS" != "linux" ]] || ! $SUDO test -f /etc/sudoers.d/llm-systems-agent; then return 0; fi
  own="$(_svcconfig_wrapper_version "$TMPL_DIR/llm-svcconfig-apply.sh.tmpl")"
  min="$(_svcconfig_wrapper_min_version <(_run_as "$USER_ARG" cat "$1/install/llm-svcconfig-apply.sh.tmpl" 2>/dev/null))"
  if (( own >= min )); then return 0; fi
  echo "ERROR: this installer is older than the agent code it would install" >&2
  echo "  (its root helper is v$own, the new code needs v$min)." >&2
  echo "  $2" >&2
  echo "  The agent keeps running. Run the current installer:" >&2
  echo "      bash <(curl -fsSL https://get.llmsysmanager.com/install.sh) --mode 5 -- --update" >&2
  echo "  If your manager runs newer code than the latest release, add --source git:" >&2
  echo "      bash <(curl -fsSL https://get.llmsysmanager.com/install.sh) --mode 5 --source git -- --update" >&2
  echo "  Without internet, run agent/install/install.sh --update --own-source from an unpacked release." >&2
  exit 1
}

if $DO_UPDATE; then
  echo "── LLM Systems Agent UPDATER ───────────────────────────────────────────"
  echo "  install-dir: $INSTALL_DIR"
  echo "  OS:          $AGENT_OS"
  if $FROM_SELF_UPDATE; then
    echo "  mode:        self-update (invoked by /agent/self-update)"
    echo "  skip:        systemd unit refresh, service restart"
  fi
  echo

  if [[ ! -d "$INSTALL_DIR" ]]; then
    echo "ERROR: $INSTALL_DIR does not exist — nothing to update." >&2
    echo "       Run the installer without --update to do a fresh install." >&2
    exit 1
  fi
  if [[ ! -f "$INSTALL_DIR/agent_config.yaml" ]]; then
    echo "ERROR: $INSTALL_DIR/agent_config.yaml is missing — refusing to update an" >&2
    echo "       incomplete installation. Run the installer without --update." >&2
    exit 1
  fi
  if [[ -n "$CA_FINGERPRINT" ]]; then
    $MANAGER_URL_EXPLICIT || MANAGER_URL="$(_yaml_scalar "$INSTALL_DIR/agent_config.yaml" MANAGER_URL)"
    _pin_manager_ca || exit 1
  fi

  # ── 0. Fetch the latest agent/ from upstream. The self-update source
  # tree lives at $INSTALL_DIR/src — fresh-install creates it (see
  # install-mode block below). The tarball-extract path replaces
  # src/agent atomically and scrubs everything else under src/.
  REPO_DIR_FOR_UPDATE="$INSTALL_DIR/src"

  # Detect run-as user from the existing systemd unit (Linux) or fall back
  # to the dir owner. macOS keeps the plist under the user's LaunchAgents
  # so the launching user is implicit. (Resolved BEFORE the /src/
  # bootstrap and FROM_SELF_UPDATE git-pull below so chown/_run_as have
  # USER_ARG + USER_GROUP available.)
  if [[ "$AGENT_OS" == "linux" && -f /etc/systemd/system/llm-systems-agent.service ]]; then
    EXISTING_USER="$(awk -F= '/^User=/{print $2; exit}' /etc/systemd/system/llm-systems-agent.service)"
    [[ -n "$EXISTING_USER" ]] && USER_ARG="$EXISTING_USER"
  else
    USER_ARG="$(stat -c %U "$INSTALL_DIR" 2>/dev/null || stat -f %Su "$INSTALL_DIR" 2>/dev/null || echo "$USER_ARG")"
  fi
  echo "  run-as user: $USER_ARG (preserved from existing install)"
  echo

  # Resolve user's primary group (linux: usually matches user; macOS:
  # typically 'staff'). `id -gn` is portable across both.
  USER_GROUP="$(id -gn "$USER_ARG" 2>/dev/null || true)"
  if [[ -z "$USER_GROUP" ]]; then
    echo "ERROR: could not resolve primary group for user '$USER_ARG'" >&2
    exit 1
  fi
  if $NO_PULL && ! $OWN_SOURCE; then
    _stop_if_installer_is_older "$REPO_DIR_FOR_UPDATE/agent" "Nothing was changed."
  fi
  $FROM_SELF_UPDATE || _prepare_install_dir
  _ensure_agent_state_dir
  if [[ -n "$CA_FINGERPRINT" ]]; then
    _install_pinned_ca
    if [[ "$MANAGER_URL" == https://* ]]; then
      _set_manager_url_in_config "$INSTALL_DIR/agent_config.yaml" "$MANAGER_URL" || exit 1
      echo "  ✓ agent_config.yaml now points at $MANAGER_URL"
    fi
  fi
  # Same home-dir resolution as the install path (needed for the
  # plist refresh on macOS).
  USER_HOME="$(eval echo "~$USER_ARG" 2>/dev/null || true)"
  if [[ -z "$USER_HOME" || "$USER_HOME" == "~$USER_ARG" ]]; then
    if command -v getent >/dev/null 2>&1; then
      USER_HOME="$(getent passwd "$USER_ARG" 2>/dev/null | cut -d: -f6 || true)"
    elif command -v dscl >/dev/null 2>&1; then
      USER_HOME="$(dscl . -read "/Users/$USER_ARG" NFSHomeDirectory 2>/dev/null | awk '{print $2}')"
    fi
  fi
  if [[ -z "$USER_HOME" ]]; then
    echo "ERROR: could not resolve home directory for user '$USER_ARG'" >&2
    exit 1
  fi

  # Fetch latest agent/ from upstream (default). --no-pull skips this
  # and deploys whatever is already in $REPO_DIR_FOR_UPDATE/agent.
  # The tarball-extract path replaces $REPO_DIR_FOR_UPDATE/agent
  # atomically and scrubs everything else under $REPO_DIR_FOR_UPDATE,
  # so a stale .git/ or toplevel manager files from a prior install
  # get cleaned up here.
  if $OWN_SOURCE && [[ ! "$SRC_DIR" -ef "$REPO_DIR_FOR_UPDATE/agent" ]]; then
    _run_as "$USER_ARG" rm -rf "$REPO_DIR_FOR_UPDATE/agent"
    _run_as "$USER_ARG" mkdir -p "$REPO_DIR_FOR_UPDATE/agent"
    _copy_in "$SRC_DIR" "$REPO_DIR_FOR_UPDATE/agent" --exclude=./venv --exclude=./data --exclude=./agent_config.yaml .
  fi
  if ! $NO_PULL; then
    echo
    echo "── Fetching latest agent/ from upstream ────────────────────────────────"
    if _fetch_agent_into "$REPO_DIR_FOR_UPDATE" "$USER_ARG"; then
      echo "  ✓ $REPO_DIR_FOR_UPDATE/agent refreshed (only agent/ retained)"
    else
      echo "  ⚠ fetch failed — refusing to deploy stale code." >&2
      echo "    To redeploy WITHOUT fetching, re-run with --no-pull:" >&2
      echo "      bash install.sh --update --no-pull" >&2
      exit 1
    fi
  elif [[ ! -d "$REPO_DIR_FOR_UPDATE/agent" ]]; then
    echo "ERROR: --no-pull set but $REPO_DIR_FOR_UPDATE/agent doesn't exist." >&2
    echo "       Drop --no-pull so the installer can fetch the latest agent/," >&2
    echo "       or stage the agent/ tree manually before retrying." >&2
    exit 1
  else
    echo "ⓘ --no-pull set; deploying from $REPO_DIR_FOR_UPDATE/agent without fetching"
  fi
  # SRC_DIR is now the staged tree in src/: the agent's user copies its own code from it.
  # TMPL_DIR stays with the running installer, which is what the root steps read.
  SRC_DIR="$REPO_DIR_FOR_UPDATE/agent"

  # The downloaded code can be checked only now, after the steps above.
  _done_so_far="The installed code, the service and the sudo rules were not changed. The new code is in $SRC_DIR, and the files in $INSTALL_DIR belong to $USER_ARG."
  if [[ -n "$CA_FINGERPRINT" ]]; then
    _done_so_far+=" The manager's certificate was saved"
    if [[ "$MANAGER_URL" == https://* ]]; then _done_so_far+=", and agent_config.yaml points at $MANAGER_URL"; fi
    _done_so_far+="."
  fi
  _stop_if_installer_is_older "$SRC_DIR" "$_done_so_far"

  # Self-update runs unprivileged and cannot install/refresh the root-owned
  # svcconfig helper or rewrite sudoers. On a llama host whose helper is missing,
  # older than the staged template, or baked for a different unit, refuse to
  # deploy new code until a one-time root install/update migrates the host.
  # (Aborting here is BEFORE anything is copied.)
  _lu_guard="$(_resolved_llama_unit)"
  # Skip the guard only when llama is positively disabled — a leftover unit file
  # on a non-llama host must not block self-update. Fire on true/unknown.
  _llama_on="$(_yaml_scalar "$INSTALL_DIR/agent_config.yaml" LLAMA_ENABLED | tr '[:upper:]' '[:lower:]' || true)"
  _lu_unit_file="/etc/systemd/system/$_lu_guard"
  _wrap_bin=/usr/local/sbin/llm-svcconfig-apply
  _want_wrap_ver="$(_svcconfig_wrapper_version "$TMPL_DIR/llm-svcconfig-apply.sh.tmpl")"
  _min_wrap_ver="$(_svcconfig_wrapper_min_version "$TMPL_DIR/llm-svcconfig-apply.sh.tmpl")"
  [[ "$_min_wrap_ver" -gt 0 ]] || _min_wrap_ver="$_want_wrap_ver"
  _have_wrap_ver="$(_svcconfig_wrapper_version "$_wrap_bin")"
  _wrap_stale=false
  { [[ ! -x "$_wrap_bin" ]] || (( _have_wrap_ver < _min_wrap_ver )); } && _wrap_stale=true
  _wrap_behind=false
  [[ -x "$_wrap_bin" ]] && (( _have_wrap_ver >= _min_wrap_ver && _have_wrap_ver < _want_wrap_ver )) && _wrap_behind=true
  # Also fires when the wrapper's baked unit path differs from the configured
  # unit (renamed unit).
  _have_unit_path="$(_svcconfig_wrapper_unit_path "$_wrap_bin")"
  _wrap_mismatch=false
  [[ -x "$_wrap_bin" && -n "$_have_unit_path" && "$_have_wrap_ver" -lt 3 \
        && "$_have_unit_path" != "$_lu_unit_file" ]] && _wrap_mismatch=true
  if $FROM_SELF_UPDATE && { $_wrap_stale || $_wrap_mismatch; } && [[ "$AGENT_OS" == "linux" \
        && "$_llama_on" != "false" && -f "$_lu_unit_file" ]]; then
    if [[ ! -f /etc/sudoers.d/llm-systems-agent ]]; then
      # No managed sudoers grants: the agent can't sudo the wrapper and a root
      # --update won't install it, so warn and proceed instead of aborting.
      echo "⚠ llama is enabled but /etc/sudoers.d/llm-systems-agent is absent, so"
      echo "  llama unit edits (svcconfig) and restarts are unavailable. This is"
      echo "  expected on a --no-sudoers install; if the file was removed by accident,"
      echo "  or to enable svcconfig, re-run the root agent installer without"
      echo "  --no-sudoers. Self-update proceeds."
    else
      echo "ERROR: this update needs a one-time root install/update on THIS host." >&2
      if $_wrap_mismatch; then
        echo "  The installed svcconfig helper is baked for:  $_have_unit_path" >&2
        echo "  but the configured llama unit is:             $_lu_unit_file" >&2
        echo "  Renaming LLAMA_SYSTEMD_UNIT requires a root update to re-bake the" >&2
        echo "  helper and the sudoers grants." >&2
      else
        echo "  llama unit edits go through a root-owned helper" >&2
        echo "  (/usr/local/sbin/llm-svcconfig-apply) that self-update can't install or" >&2
        echo "  refresh without root (installed v$_have_wrap_ver, need v$_want_wrap_ver)." >&2
      fi
      echo "  Refusing to deploy new code that would run against a stale/absent helper." >&2
      echo "  The agent was NOT changed and keeps running. Run this once on this computer:" >&2
      echo "      bash <(curl -fsSL https://get.llmsysmanager.com/install.sh) --mode 5 -- --update" >&2
      exit 1
    fi
  elif $FROM_SELF_UPDATE && $_wrap_behind && [[ "$AGENT_OS" == "linux" && "$_llama_on" != "false" ]]; then
    echo "ⓘ the root helper on this computer is v$_have_wrap_ver (newest v$_want_wrap_ver). Everything that"
    if (( _have_wrap_ver < 3 )); then
      echo "  worked before keeps working; the multi-model switch for a self-managed llama-server"
      echo "  needs a one-time root update on this host:"
    else
      echo "  worked before keeps working. A one-time root update on this host brings the newest"
      echo "  helper and sudo rules:"
    fi
    echo "      bash <(curl -fsSL https://get.llmsysmanager.com/install.sh) --mode 5 -- --update"
  fi

  if $VLLM_FLAG_EXPLICIT && [[ "$ENABLE_VLLM" != "true" && "$INSTALL_VLLM" != "true" ]]; then
    _write_vllm_off || { echo "ERROR: could not turn vLLM off in agent_config.yaml" >&2; exit 1; }
  fi

  # Root --update: a vLLM that runs or is installed here gets the sudo rule and log access.
  if ! $FROM_SELF_UPDATE; then
    _find_vllm_for_update
  fi

  # Root --update: install the sudoers file + root-owned svcconfig helper BEFORE
  # deploying new agent code, so if this privileged step fails the update aborts
  # without ever leaving wrapper-dependent code on disk. Only touch hosts already
  # using the managed sudoers; self-update is handled by the guard above.
  if [[ "$AGENT_OS" == "linux" ]] && ! $FROM_SELF_UPDATE \
       && $SUDO test -f /etc/sudoers.d/llm-systems-agent; then
    echo
    echo "── Refreshing sudoers + svcconfig helper ───────────────────────────────"
    _apply_sudoers_and_wrapper || exit 1
  fi

  # Root --update: log access on hosts with vLLM on in the config or found here.
  if ! $FROM_SELF_UPDATE; then
    _grant_vllm_journal_access
  fi

  # 1. Refresh agent code. Packages copied BEFORE top-level .py files so
  # a partial-cp failure leaves the OLD working agent.py in place.
  _section "Updating agent code"
  # Lists the required files again, for the staged tree, and checks each one.
  TMPL_DIR="$SRC_DIR/install" _compute_required_install_files
  for _f in "${_required_install_files[@]}"; do
    [[ -e "$_f" ]] || { echo "ERROR: post-fetch required file missing: $_f" >&2; exit 1; }
  done
  # The agent's user copies its own code: src/ and the install dir both belong to it.
  for _pkg in collectors providers bench; do
    [[ -d "$SRC_DIR/$_pkg" ]] || { echo "ERROR: $SRC_DIR/$_pkg missing — refusing to wipe $INSTALL_DIR/$_pkg" >&2; exit 1; }
    # Stage into .new, then rename-swap over the live dir.
    _run_as "$USER_ARG" rm -rf "$INSTALL_DIR/$_pkg.new"
    _run_as "$USER_ARG" cp -r "$SRC_DIR/$_pkg" "$INSTALL_DIR/$_pkg.new"
    _run_as "$USER_ARG" rm -rf "$INSTALL_DIR/$_pkg"
    _run_as "$USER_ARG" mv "$INSTALL_DIR/$_pkg.new" "$INSTALL_DIR/$_pkg"
  done
  # detect_llama.py, detect_lms.py and detect_vllm.py are imported by the agent from <install>/install.
  _run_as "$USER_ARG" mkdir -p "$INSTALL_DIR/install"
  _run_as "$USER_ARG" cp "$SRC_DIR/install/detect_llama.py" "$INSTALL_DIR/install/detect_llama.py"
  _run_as "$USER_ARG" cp "$SRC_DIR/install/detect_lms.py" "$INSTALL_DIR/install/detect_lms.py"
  _run_as "$USER_ARG" cp "$SRC_DIR/install/detect_vllm.py" "$INSTALL_DIR/install/detect_vllm.py"
  _run_as "$USER_ARG" chmod 0755 "$INSTALL_DIR/install"
  _run_as "$USER_ARG" chmod 0644 "$INSTALL_DIR/install/detect_llama.py"
  _run_as "$USER_ARG" chmod 0644 "$INSTALL_DIR/install/detect_lms.py"
  _run_as "$USER_ARG" chmod 0644 "$INSTALL_DIR/install/detect_vllm.py"
  # Same stage-then-rename swap for the top-level .py files.
  for _f in llm-systems-agent.py buffered_metric_client.py _utils.py \
            _best_effort.py _bench_replay.py agent_context.py \
            stream_pool.py frozen_self_update.py unified_config_reader.py \
            telemetry_report.py; do
    _run_as "$USER_ARG" cp -f "$SRC_DIR/$_f" "$INSTALL_DIR/$_f.new"
    _run_as "$USER_ARG" mv -f "$INSTALL_DIR/$_f.new" "$INSTALL_DIR/$_f"
  done
  _ok "agent code refreshed"

  # Prune install-dir files listed in the running installer's removed-paths.manifest
  # (upstream-deleted); a missing manifest is a no-op.
  _rm_manifest="$TMPL_DIR/removed-paths.manifest"
  if [[ -f "$_rm_manifest" ]]; then
    _rm_pruned=0
    while IFS='|' read -r _rm_d _rm_pr _rm_rel; do
      [[ -z "$_rm_d" || "$_rm_d" == \#* ]] && continue
      [[ "$_rm_d" == "file" ]] || continue
      # Reject absolute paths, "..", and protected trees/files.
      if [[ "$_rm_rel" = /* || "/$_rm_rel/" == *"/../"* ]]; then
        _warn "removed-paths.manifest: rejected path (absolute or ..): $_rm_rel"
        continue
      fi
      case "/$_rm_rel/" in
        */venv/*|*/src/*|*/data/*|*/agent_config.yaml*|*.bak*)
          _warn "removed-paths.manifest: protected path skipped: $_rm_rel"
          continue ;;
      esac
      _rm_target="$INSTALL_DIR/$_rm_rel"
      if [[ -f "$_rm_target" ]]; then
        # Timestamped .bak first; a failed backup leaves the file in place.
        if ! _run_as "$USER_ARG" cp -a "$_rm_target" "$_rm_target.bak.$(date +%Y%m%d-%H%M%S)"; then
          _warn "backup of $_rm_rel failed — leaving it in place"
          continue
        fi
        _run_as "$USER_ARG" rm -f "$_rm_target"
        _ok "pruned upstream-removed file: $_rm_rel (backup kept as .bak)"
        _rm_pruned=$((_rm_pruned+1))
      fi
      # Also drop the module's stale __pycache__ bytecode.
      if [[ "$_rm_rel" == *.py ]]; then
        _rm_pycache="$(dirname "$_rm_target")/__pycache__"
        if [[ -d "$_rm_pycache" ]]; then
          (cd / && _run_as "$USER_ARG" find "$_rm_pycache" -maxdepth 1 \
            -name "$(basename "$_rm_rel" .py).cpython-*.pyc" -delete 2>/dev/null) || true
        fi
      fi
    done < "$_rm_manifest"
    [[ "$_rm_pruned" -gt 0 ]] || _ok "no upstream-removed files to prune"
  fi

  # 2. Refresh venv against current requirements (no-op if already satisfied)
  echo
  echo "── Refreshing venv ──────────────────────────────────────────────────────"
  if [[ ! -x "$INSTALL_DIR/venv/bin/pip" ]]; then
    echo "  venv missing or broken — rebuilding"
    _run_as "$USER_ARG" rm -rf "$INSTALL_DIR/venv"
    [[ -n "${PYTHON3:-}" ]] || PYTHON3="$(command -v python3)"
    _run_as "$USER_ARG" "$PYTHON3" -I -m venv "$INSTALL_DIR/venv"
  fi
  _pip_filter _run_as "$USER_ARG" "$INSTALL_DIR/venv/bin/pip" install --quiet --no-cache-dir --upgrade pip
  _pip_filter _run_as "$USER_ARG" "$INSTALL_DIR/venv/bin/pip" install --quiet --no-cache-dir -r "$SRC_DIR/install/requirements.txt"
  echo "  ✓ requirements installed"

  _monitor_alarm_on="$(_effective_flag "$MONITOR_ALARM_FLAG_EXPLICIT" "$ENABLE_MONITOR_ALARM" MONITOR_ALARM_ENGINE_ENABLED)"
  _pip_install_if_enabled "$_monitor_alarm_on" "$SRC_DIR/install/requirements-monitor.txt" "monitor extras (influxdb-client) installed"

  _hf_llama_on="$(_effective_flag "$LLAMA_FLAG_EXPLICIT" "$ENABLE_LLAMA" LLAMA_ENABLED)"
  if [[ "$_hf_llama_on" == "true" ]]; then
    _ensure_hf_cli "$USER_ARG" "$USER_HOME"
  fi

  # 3. Reconcile the live config against agent_config.yaml.example.
  #    Goal: end with a live file structurally identical to the example
  #    (same section headers, same key order, same semantic blocks), with
  #    only the *values* reflecting operator overrides. Removed keys land
  #    in a trailing block, commented, with a note explaining why.
  #
  #    Backup of the live config is taken INSIDE the Python heredoc, but
  #    only when the reconcile actually produces different bytes —
  #    otherwise every --update run was leaving a timestamped .bak even
  #    when nothing changed (operators reported piles of identical .bak
  #    files accumulating in INSTALL_DIR).
  _write_enrollment_secret
  echo
  echo "── Reconciling live config with agent_config.yaml.example ──────────────"
  # Runs as the agent's user, who owns the config, its backups and the staged example.
  _run_as "$USER_ARG" python3 -I -u - "$INSTALL_DIR/agent_config.yaml" "$SRC_DIR/agent_config.yaml.example" "$USER_ARG" "$USER_GROUP" <<'PYEOF'
import sys, re

live_path, example_path, user_arg, group_arg = sys.argv[1:5]
KEY_RE = re.compile(r'^(#?)(\s*)([A-Z][A-Z0-9_]*)\s*:(.*)$')

def parse(text):
    """Walk lines; index each top-level key to its block span (start, end).
    A block runs from the key line through any indented continuation lines
    (block style) OR column-0 list items starting with '- ' (compact style)
    — covers both shapes of multi-line YAML values like PROCESS_WATCHLIST.
    Returns (lines, [(key, start, end, commented)] in order)."""
    lines = text.splitlines()
    blocks = []
    i, n = 0, len(lines)
    while i < n:
        m = KEY_RE.match(lines[i])
        if not m:
            i += 1
            continue
        hash_, _ws, key, _rest = m.groups()
        commented = bool(hash_)
        start = i
        i += 1
        while i < n:
            nxt = lines[i]
            if not nxt.strip():
                break
            if KEY_RE.match(nxt):
                break
            if nxt.startswith((' ', '\t', '-')):
                i += 1
                continue
            if re.match(r'^#\s{2,}', nxt) or re.match(r'^#\s*-', nxt):
                i += 1
                continue
            break
        blocks.append((key, start, i, commented))
    return lines, blocks

live_text = open(live_path).read()
live_lines, live_blocks = parse(live_text)
example_lines, example_blocks = parse(open(example_path).read())

live_by_key = {k: (s, e, c) for k, s, e, c in live_blocks}
example_keys = {k for k, *_ in example_blocks}

example_key_at = {start: (key, end, commented)
                  for key, start, end, commented in example_blocks}

# Split a single-line "KEY: value  # inline" into (value, inline). Used to
# transplant the operator's value into the example's line template so inline
# annotations and column alignment survive the merge.
VALUE_RE = re.compile(r'^(?P<lead>#?\s*[A-Z][A-Z0-9_]*\s*:)(?P<val>.*?)(?P<inline>\s+#.*)?$')

def _value_only(line):
    m = VALUE_RE.match(line)
    if not m:
        return None, ''
    return m.group('val').strip(), m.group('inline') or ''

SUBKEY_RE = re.compile(r'^#?\s+([a-z][a-z0-9_]*)\s*:')

def _subkeys(block_lines):
    """Lowercase sub-key names in a block, skipping the KEY: header line."""
    return [m.group(1) for ln in block_lines[1:]
            for m in [SUBKEY_RE.match(ln)] if m]

output = []
added_keys = []
refreshed_subkeys = []
preserved_new_subkeys = []
i, n = 0, len(example_lines)
while i < n:
    if i in example_key_at:
        key, ex_end, ex_commented = example_key_at[i]
        ex_is_multi = (ex_end - i) > 1
        if key in live_by_key:
            ls, le, _ = live_by_key[key]
            live_is_multi = (le - ls) > 1
            if not ex_is_multi and not live_is_multi:
                # Single-line both sides — substitute operator value into the
                # example's line template (keeps inline comments + alignment),
                # and preserve operator's commented/uncommented state.
                live_val, _ = _value_only(live_lines[ls])
                ex_line = example_lines[i]
                ex_val, _ = _value_only(ex_line)
                live_commented = live_lines[ls].lstrip().startswith('#')
                same_commented = live_commented == ex_commented
                if live_val is None or (live_val == ex_val and same_commented):
                    output.append(ex_line)
                else:
                    m = VALUE_RE.match(ex_line)
                    lead = m.group('lead').lstrip('#').lstrip(' ')
                    if live_commented:
                        lead = '# ' + lead
                    inline = m.group('inline') or ''
                    pad_match = re.match(r'^(\s+)', m.group('val') or ' ')
                    pad = pad_match.group(1) if pad_match else ' '
                    output.append(f"{lead}{pad}{live_val}{inline}")
            else:
                live_blk = live_lines[ls:le]
                ex_blk = example_lines[i:ex_end]
                live_untouched = all(
                    (not ln.strip()) or ln.lstrip().startswith('#') for ln in live_blk
                )
                new_subs = [s for s in _subkeys(ex_blk) if s not in _subkeys(live_blk)]
                # Untouched (all-commented) block tracks the example so new
                # sub-keys propagate; an activated block is preserved verbatim.
                if live_untouched:
                    output.extend(ex_blk)
                    if new_subs:
                        refreshed_subkeys.append((key, new_subs))
                else:
                    output.extend(live_blk)
                    if new_subs:
                        # List-style blocks ('- ' items) only get flagged;
                        # mapping blocks get their missing keys appended.
                        is_list = any(ln.lstrip('#').strip().startswith('-')
                                      for ln in live_blk[1:] + ex_blk[1:])
                        if is_list:
                            preserved_new_subkeys.append((key, new_subs))
                        else:
                            output.extend([ln for ln in ex_blk[1:]
                                           for m in [SUBKEY_RE.match(ln)]
                                           if m and m.group(1) in new_subs])
                            refreshed_subkeys.append((key, new_subs))
        else:
            output.extend(example_lines[i:ex_end])
            added_keys.append(key)
        i = ex_end
        continue
    output.append(example_lines[i])
    i += 1

removed_keys = [k for k, *_ in live_blocks if k not in example_keys]
if removed_keys:
    output.append('')
    output.append('# ── Keys not present in agent_config.yaml.example ─────────────────────')
    output.append('# These keys were in your live config but are no longer defined in the')
    output.append('# upstream example. They have been commented out so the agent ignores')
    output.append('# them while preserving your values for reference. If you still need')
    output.append('# one, restore it manually; otherwise it can be deleted.')
    seen = set()
    for k in removed_keys:
        if k in seen:
            continue
        seen.add(k)
        ls, le, _ = live_by_key[k]
        for line in live_lines[ls:le]:
            output.append(line if line.lstrip().startswith('#') else '# ' + line)

# ── LOG_WATCH_RULES re-seeding (idempotent) ───────────────────────────────
# The fresh-install path writes per-host commented stubs into the
# LOG_WATCH_RULES block at first deploy. On --update we re-emit those
# stubs ONLY when the existing block in the live config is still in its
# untouched "every line commented" state — meaning the operator hasn't
# activated or customized it. If they have (any non-comment line in the
# block), leave their value alone.
import os as _os, subprocess as _sp
def _unit_present(unit):
    for d in ('/etc/systemd/system', '/lib/systemd/system', '/usr/lib/systemd/system'):
        if _os.path.isfile(_os.path.join(d, unit)):
            return True
    return False
text_now = '\n'.join(output) + '\n'
# Locate the existing LOG_WATCH_RULES block (commented or live).
lw_re = re.compile(
    r'(?ms)^# LOG_WATCH_RULES:[^\n]*(?:\n#[^\n]*)*'
    r'|^LOG_WATCH_RULES:[^\n]*(?:\n(?:\s+[^\n]*|#\s+[^\n]*))*'
)
mblk = lw_re.search(text_now)
if mblk:
    block = mblk.group(0)
    # "Untouched stub" heuristic: every line in the block starts with '#'
    # (allowing leading whitespace). Any uncommented line → operator has
    # activated/edited it; skip the re-seed.
    is_untouched = all(
        (not ln.strip()) or ln.lstrip().startswith('#')
        for ln in block.splitlines()
    )
    if is_untouched:
        has_mgr    = _unit_present('llm-systems-manager.service')
        has_ae     = _unit_present('llm-systems-alarm-engine.service')
        has_influx = _unit_present('influxdb.service')
        has_llama  = _unit_present('llama_server.service')
        def _rule(name, path, pattern, severity, cooldown, message):
            return (f"#   - name: {name}\n"
                    f"#     path: {path}\n"
                    f"#     pattern: {pattern!r}\n"
                    f"#     severity: {severity}\n"
                    f"#     cooldown_s: {cooldown}\n"
                    f"#     message: {message!r}\n")
        rules = []
        if has_mgr:
            rules.append(_rule("manager-error",
                "/var/log/llm-systems-manager/llm-systems-manager.log",
                r"\[(ERROR|CRITICAL)\]", "critical", 300, "manager log: {line}"))
            rules.append(_rule("manager-traceback",
                "/var/log/llm-systems-manager/llm-systems-manager.log",
                r"^Traceback \(most recent call last\)", "critical", 300,
                "manager traceback: {line}"))
        if has_ae:
            rules.append(_rule("ae-error",
                "/var/log/llm-systems-manager/llm-systems-alarm-engine.log",
                r"\[(ERROR|CRITICAL)\]", "critical", 300, "alarm-engine log: {line}"))
            rules.append(_rule("ae-influx-write-fail",
                "/var/log/llm-systems-manager/llm-systems-alarm-engine.log",
                r"(?i)influx.*(write.*fail|unavailable|circuit.*open)",
                "critical", 600, "alarm-engine: {line}"))
        if has_influx:
            rules.append(_rule("influxdb-error",
                "/var/log/syslog",
                r"(?i)influxd.*?(error|panic|fatal|out of disk)",
                "critical", 300, "influxdb: {line}"))
        if has_llama:
            llama_log_path = "/usr/local/llama-server/llama-server.log"
            rules.append(_rule("llama-oom", llama_log_path,
                r"(?i)cuda out of memory|ggml_cuda.*out of memory|HIP out of memory",
                "critical", 300, "llama-server OOM: {line}"))
            rules.append(_rule("llama-fatal", llama_log_path,
                r"(?i)\bfatal\b|GGML_ASSERT|terminate called",
                "critical", 300, "llama-server fatal: {line}"))
            rules.append(_rule("amdgpu-reset", "/var/log/syslog",
                r"(?i)amdgpu.*(GPU\s+(smu\s+)?mode\d+\s+reset|ring\s+\S+\s+timeout|gpu hang)",
                "critical", 600, "amdgpu reset/hang: {line}"))
        if rules:
            header = (
                "# Installer-seeded log-watch rules for components detected on this\n"
                "# host. To enable: set LOG_WATCH_ENABLED: true above, then uncomment\n"
                "# the LOG_WATCH_RULES: line AND every rule line below it (drop the\n"
                "# leading '# '). Indent is significant — keep the two-space indent\n"
                "# before the leading '-' on each rule, four-space on rule fields.\n"
            )
            new_block = header + "# LOG_WATCH_RULES:\n" + "".join(rules)
            text_now = text_now.replace(block, new_block, 1)
            log_watch_reseeded = True
        else:
            log_watch_reseeded = False
    else:
        log_watch_reseeded = False
else:
    log_watch_reseeded = False

if text_now == live_text:
    # Bytes-equal — no rewrite, no backup. Keeps INSTALL_DIR free of the
    # pile of identical .bak files that --update used to leave behind.
    print(f"  ✓ {live_path} already matches the example — no rewrite, no backup")
else:
    import shutil, pwd, grp, datetime, os
    bak_path = f"{live_path}.{datetime.datetime.now():%Y%m%d-%H%M%S}.bak"
    shutil.copy2(live_path, bak_path)
    try:
        uid = pwd.getpwnam(user_arg).pw_uid
        gid = grp.getgrnam(group_arg).gr_gid
        os.chown(bak_path, uid, gid)
    except (KeyError, PermissionError) as e:
        print(f"  ⚠ couldn't chown {bak_path} to {user_arg}:{group_arg}: {e}")
    open(live_path, 'w').write(text_now)
    print(f"  ✓ saved backup {bak_path}")
    print(f"  ✓ reconciled {live_path} against {example_path}")

if log_watch_reseeded:
    print( "  ✓ re-seeded LOG_WATCH_RULES stubs (untouched commented block detected)")
if added_keys:
    print("")
    print("  ╔═══ NEW CONFIG KEYS ═══════════════════════════════════════════════╗")
    print(f"  ║ +++ added {len(added_keys)} new key(s) from the upstream example:")
    for k in added_keys:
        print(f"  ║       + {k}")
    print( "  ║ Review them in agent_config.yaml — defaults are off / inert until")
    print( "  ║ you opt in. Edit the file and restart the agent to enable.")
    print( "  ╚═══════════════════════════════════════════════════════════════════╝")
    print("")
if refreshed_subkeys:
    print("")
    print("  ╔═══ NEW CONFIG OPTIONS ════════════════════════════════════════════╗")
    print("  ║ +++ added new option(s) to existing block(s):")
    for key, subs in refreshed_subkeys:
        for s in subs:
            print(f"  ║       + {key}.{s}")
    print( "  ║ Review them in agent_config.yaml — defaults are off / inert until")
    print( "  ║ you opt in. Edit the file and restart the agent to enable.")
    print( "  ╚═══════════════════════════════════════════════════════════════════╝")
    print("")
if preserved_new_subkeys:
    print("")
    print("  ⚠ new option(s) exist in the example for block(s) you've customized —")
    print("    your values were kept; add these manually if you want them:")
    for key, subs in preserved_new_subkeys:
        for s in subs:
            print(f"      + {key}.{s}")
    print("")
if removed_keys:
    print("")
    print(f"  ⚠ commented out {len(removed_keys)} key(s) no longer in the example:")
    for k in removed_keys:
        print(f"      - {k}  (key removed from upstream agent_config.yaml.example)")
    print("")
PYEOF

  # 4. Refresh systemd unit / launchd plist (so unit-level changes —
  #    Restart=always, env tweaks, etc. — take effect)
  if $SKIP_SERVICE_REFRESH; then
    echo
    echo "── Skipping service-definition refresh (--skip-service-refresh) ────────"
    echo "  Self-update path: agent runs as a regular user without sudoers entry"
    echo "  for tee /etc/systemd/system/, so the unit file isn't rewritten. Re-run"
    echo "  install.sh --update interactively to pick up unit-template changes."
  else
    echo
    echo "── Refreshing service definition ───────────────────────────────────────"
    if [[ "$AGENT_OS" == "linux" ]]; then
      UNIT_DEST="/etc/systemd/system/llm-systems-agent.service"
      _subst_tokens "$TMPL_DIR/llm-systems-agent.service.tmpl" \
          '${AGENT_USER}' "$USER_ARG" \
          '${AGENT_GROUP}' "$USER_GROUP" \
          '${AGENT_INSTALL_DIR}' "$INSTALL_DIR" | $SUDO tee "$UNIT_DEST" >/dev/null
      $SUDO systemctl daemon-reload
      echo "  ✓ unit refreshed: $UNIT_DEST"
    else
      PLIST_DEST="$HOME/Library/LaunchAgents/com.llm-systems-agent.plist"
      sudo -u "$USER_ARG" mkdir -p "$USER_HOME/Library/Logs/llm-systems-agent" 2>/dev/null || \
        mkdir -p "$USER_HOME/Library/Logs/llm-systems-agent"
      _subst_tokens "$TMPL_DIR/com.llm-systems-agent.plist.tmpl" \
          '${AGENT_USER}' "$(_xml_escape "$USER_ARG")" \
          '${AGENT_USER_HOME}' "$(_xml_escape "$USER_HOME")" \
          '${AGENT_INSTALL_DIR}' "$(_xml_escape "$INSTALL_DIR")" > "$PLIST_DEST"
      if command -v plutil >/dev/null 2>&1 && ! plutil -lint "$PLIST_DEST" >/dev/null 2>&1; then
        echo "  ⚠ plist failed plutil -lint: $PLIST_DEST" >&2
      fi
      echo "  ✓ plist refreshed: $PLIST_DEST"
    fi
  fi

  # Perf units already on the host pick up the shipped example's changes.
  _merge_perf_units update

  if $SKIP_SERVICE_RESTART; then
    echo
    echo "── Skipping service restart (--skip-service-restart) ───────────────────"
    echo "  Self-update path: the agent triggers its own SIGTERM after this script"
    echo "  exits; systemd's Restart=always brings the new code up cleanly."
  else
    if [[ "$AGENT_OS" == "linux" ]]; then
      $SUDO systemctl restart llm-systems-agent.service
      echo "  ✓ service restarted"
    else
      launchctl unload "$HOME/Library/LaunchAgents/com.llm-systems-agent.plist" 2>/dev/null || true
      launchctl load -w "$HOME/Library/LaunchAgents/com.llm-systems-agent.plist"
      echo "  ✓ plist reloaded"
    fi
  fi

  # Wipe src/ now that the deploy is done. The next --update re-fetches
  # from the manager; nothing on the agent host needs to persist between
  # updates. --no-pull workflows must re-stage src/agent before each run.
  if [[ -d "$REPO_DIR_FOR_UPDATE" ]]; then
    (cd / && _run_as "$USER_ARG" find "$REPO_DIR_FOR_UPDATE" -mindepth 1 -maxdepth 1 -exec rm -rf {} +)
    echo "  ✓ $REPO_DIR_FOR_UPDATE wiped (re-fetched on next --update)"
  fi

  echo
  echo "── Update complete ─────────────────────────────────────────────────────"
  echo "  enrollment:  $([[ -f "$INSTALL_DIR/data/enrollment-secret" ]] && echo "secret on file" || echo "no secret")"
  echo "  agent_config.yaml reconciled against the example — your values were kept"
  echo "  and new keys merged in place. See the notes above; changes apply on restart."
  if [[ "$AGENT_OS" == "linux" ]]; then
    echo "  Tail logs:  journalctl -u llm-systems-agent -f"
  else
    echo "  Tail logs:  tail -f /Users/$USER_ARG/Library/Logs/llm-systems-agent/agent.log"
  fi
  echo "─────────────────────────────────────────────────────────────────────────"
  exit 0
fi

# ──────────────────────────────────────────────────────────────────────────
# Install mode (default)
# ──────────────────────────────────────────────────────────────────────────

# ── Manager URL: prompt + connectivity test ─────────────────────────────────
# The agent is useless without a reachable manager — it would register
# nowhere and buffer metrics into a black hole. Prompt the user (unless
# --manager-url was passed explicitly) and verify reachability before
# touching anything else.

# HTTP probe helper — uses curl if available, falls back to python3.
# Returns the HTTP status code on stdout, or "000" on connection failure.
_probe_http_code() {
  local url="$1" code=""
  if command -v curl >/dev/null 2>&1; then
    # `-w "%{http_code}"` prints "000" on connection failure but curl still
    # exits non-zero — capture into a var so set -e doesn't fire and so we
    # don't accidentally double-emit "000" via a fallback echo.
    code="$(curl -s -m 5 ${CA_PINNED_FILE:+--cacert "$CA_PINNED_FILE"} -o /dev/null -w "%{http_code}" "$url" 2>/dev/null)" || code="${code:-000}"
    echo "${code:-000}"
  elif command -v python3 >/dev/null 2>&1; then
    code="$(python3 -I - "$url" 2>/dev/null <<'PYEOF'
import sys, urllib.request, urllib.error
try:
    r = urllib.request.urlopen(sys.argv[1], timeout=5)
    print(r.status)
except urllib.error.HTTPError as e:
    print(e.code)
except Exception:
    print("000")
PYEOF
)" || code="000"
    echo "${code:-000}"
  else
    echo "no-tester"
  fi
}

# Greeting — always shown at install start so the user sees what's about to run.
if ! $DO_UNINSTALL; then
  cat <<EOF
╭───────────────────────────────────────────────────────────────────────╮
│   LLM Systems Agent $VERSION installer                                │
│                                                                       │
│   Universal agent for Linux + macOS hosts. Self-registers with the    │
│   LLM Systems Manager and waits for admin approval before pushing     │
│   metrics. Optionally manages llama.cpp / LM Studio / OpenClaw and    │
│   the perf-controller power-profile transitions.                      │
│                                                                       │
│   This script will:                                                   │
│     1. Verify Python + venv + (Linux) sudoers/systemctl prerequisites │
│     2. Probe the host for llama.cpp / LM Studio / OpenClaw            │
│     3. Install the agent under /opt/llm-systems-agent (configurable)  │
│     4. Drop a systemd unit (Linux) or launchd plist (macOS)           │
│     5. (Linux only, opt-in) drop a sudoers snippet for systemctl      │
│                                                                       │
│   Re-run with --uninstall to remove everything except the registry    │
│   entry on the manager.                                               │
╰───────────────────────────────────────────────────────────────────────╯
EOF
fi

if ! $MANAGER_URL_EXPLICIT; then
  if [[ ! -t 0 ]]; then
    echo "ERROR: --manager-url is required (stdin is not a TTY for prompting)" >&2
    echo "       Pass --manager-url http://host:5000 to set it explicitly." >&2
    exit 1
  fi
  echo
  echo "── Manager URL ──────────────────────────────────────────────────────────"
  echo "  The agent self-registers with the LLM Systems Manager on startup and"
  echo "  forwards metrics there. Provide its base URL (host:port; no trailing"
  echo "  slash needed)."
  echo
  read -rp "  Manager URL [${MANAGER_URL}]: " URL_INPUT
  if [[ -n "$URL_INPUT" ]]; then
    MANAGER_URL="$URL_INPUT"
  fi
fi

if [[ -z "$ENROLLMENT_SECRET" && -t 0 && "$DO_UPDATE" != true ]]; then
  echo
  echo "── Enrollment secret ────────────────────────────────────────────────────"
  echo "  If the manager requires one, copy it from Admin › Agents → Manage ▾ →"
  echo "  Enrollment. Press ENTER to skip."
  read -rsp "  Enrollment secret: " ENROLLMENT_SECRET; echo
fi

# Normalize: trim whitespace + trailing slash, auto-prepend http:// when
# missing a scheme, and append the given default port when missing one. So
# with port 5000, "192.0.2.10" → "http://192.0.2.10:5000" and
# "192.0.2.10:5000" → "http://192.0.2.10:5000". Without a scheme, requests
# fails inside the agent with "No connection adapters were found"; without a
# port, the probe hits :80 and silently times out.
_normalize_url() {
  local raw="${1:-}" default_port="${2:-5000}"
  raw="${raw#"${raw%%[![:space:]]*}"}"
  raw="${raw%"${raw##*[![:space:]]}"}"
  raw="${raw%/}"
  [[ -z "$raw" ]] && { printf ''; return 0; }
  if [[ "$raw" != http://* && "$raw" != https://* ]]; then
    raw="http://$raw"
  fi
  if [[ "$raw" =~ ^https?://[^/]+:[0-9]+(/.*)?$ ]]; then
    printf '%s' "$raw"; return 0
  fi
  local scheme="${raw%%://*}" rest="${raw#*://}" host path=""
  if [[ "$rest" == *"/"* ]]; then
    host="${rest%%/*}"; path="/${rest#*/}"
  else
    host="$rest"
  fi
  printf '%s://%s:%s%s' "$scheme" "$host" "$default_port" "$path"
}
_before="$MANAGER_URL"
MANAGER_URL="$(_normalize_url "$MANAGER_URL" 5000)"
if [[ "$_before" != "$MANAGER_URL" ]]; then
  echo "  ⓘ normalized '$_before' → '$MANAGER_URL'"
fi

_alarm_engine_url_from_manager() {
  # Resolution order:
  #   1. --alarm-engine-url passed on CLI (operator override).
  #   2. [manager].alarm_engine_url in the live manager config — works when
  #      the manager is on this same host (a split install would set a
  #      remote URL there, e.g. http://10.0.0.5:8081). Read via $SUDO
  #      because the file is mode 0600.
  #   3. Fall back to "<manager-host>:8081" (legacy behavior; assumes the
  #      AE is colocated with the manager).
  if $ALARM_ENGINE_URL_EXPLICIT && [[ -n "$ALARM_ENGINE_URL" ]]; then
    echo "$ALARM_ENGINE_URL"; return 0
  fi
  local mgr_toml="/opt/llm-systems-manager/config/llm-systems.toml" found=""
  if $SUDO test -f "$mgr_toml" 2>/dev/null; then
    # Match: alarm_engine_url = "http://..."  (in any section; only the
    # one under [manager] should exist, but grep -m1 is safe regardless).
    found="$($SUDO grep -E '^[[:space:]]*alarm_engine_url[[:space:]]*=' "$mgr_toml" 2>/dev/null \
              | head -n1 | sed -E 's/[^"]*"([^"]+)".*/\1/')"
  fi
  if [[ -n "$found" ]]; then
    echo "$found"; return 0
  fi
  local base="${MANAGER_URL_PRE_PIN:-$MANAGER_URL}"
  if [[ "$base" =~ ^(https?://[^:/]+)(:[0-9]+)?(/.*)?$ ]]; then
    echo "${BASH_REMATCH[1]}:8081"
  else
    echo "$base"
  fi
}

if ! $ALARM_ENGINE_URL_EXPLICIT; then
  _derived_ae_url="$(_alarm_engine_url_from_manager)"
  _mgr_toml_present=false
  $SUDO test -f "/opt/llm-systems-manager/config/llm-systems.toml" 2>/dev/null \
    && _mgr_toml_present=true
  if $_mgr_toml_present; then
    ALARM_ENGINE_URL="$_derived_ae_url"
  elif [[ -t 0 ]]; then
    echo
    echo "  • Alarm engine URL"
    echo "    The agent pushes metrics directly to the alarm engine. On a"
    echo "    split install the AE lives on a different host than the manager;"
    echo "    enter its URL below. Default assumes AE colocated with the manager."
    echo "    (Agents also refresh this from heartbeat acks, so a wrong value"
    echo "    here gets corrected within ~60s of first contact.)"
    read -rp "  Alarm engine URL [${_derived_ae_url}]: " URL_INPUT
    if [[ -n "$URL_INPUT" ]]; then
      ALARM_ENGINE_URL="$URL_INPUT"
    else
      ALARM_ENGINE_URL="$_derived_ae_url"
    fi
  else
    ALARM_ENGINE_URL="$_derived_ae_url"
  fi
fi

# Lock in the resolved AE URL: normalize it (scheme + default :8081) the same
# way as the manager URL, and mark it explicit so the summary, OpenClaw OTEL
# suggestion, and config writer all use exactly this value. Without this they
# re-derive via _alarm_engine_url_from_manager, which on a split/agent-only
# host (no manager TOML) falls back to the manager IP and silently discards
# an operator-entered URL.
if [[ -n "$ALARM_ENGINE_URL" ]]; then
  _ae_before="$ALARM_ENGINE_URL"
  ALARM_ENGINE_URL="$(_normalize_url "$ALARM_ENGINE_URL" 8081)"
  ALARM_ENGINE_URL_EXPLICIT=true
  [[ "$_ae_before" != "$ALARM_ENGINE_URL" ]] \
    && echo "  ⓘ normalized '$_ae_before' → '$ALARM_ENGINE_URL'"
fi

# Reachability test — loops until we get any HTTP response from
# /api/agents that proves the manager is serving. 200 means the
# endpoint is open (legacy auth_mode=disabled / trusted_cidr admitting
# this host); 401/403 means the dashboard auth gate is active and
# declined us — still proof the manager is up and routing. Either
# answer is good enough to proceed: the actual /api/agents/register
# call below carries its own credentials. For --manager-url (explicit)
# we sleep+retry 3× without prompting, since the manager may just be
# warming up. Without --manager-url we prompt for a new URL on each
# failure (same 3-attempt budget).
#
# After a full batch of MAX_CHECK_ATTEMPTS failures we DO NOT exit
# automatically — the universal installer fires the agent install
# right after starting the manager, so a slow first start can hit a
# brief reachability gap that the operator just needs to wait through
# (instead of re-running the whole install). On TTY we drop to a
# Retry/Quit prompt; on non-TTY there's no way to ask so we exit 1.
if [[ -n "$CA_FINGERPRINT" ]] && ! $DO_UNINSTALL; then
  _pin_manager_ca || exit 1
fi
CHECK_ATTEMPT=0
MAX_CHECK_ATTEMPTS=3
RETRY_SLEEP_S=5
while true; do
  CHECK_ATTEMPT=$((CHECK_ATTEMPT + 1))
  echo
  echo "  Testing reachability of $MANAGER_URL  (attempt $CHECK_ATTEMPT/$MAX_CHECK_ATTEMPTS) ..."
  HTTP_CODE="$(_probe_http_code "$MANAGER_URL/api/agents")"
  case "$HTTP_CODE" in
    200|401|403)
      # 401/403 = manager up but dashboard auth gate declined an
      # unauthenticated probe. Registration itself uses /api/agents/register
      # which is in _AUTH_OPEN_PATHS, so this is safe to proceed past.
      echo "  ✓ manager reachable (HTTP $HTTP_CODE — registry endpoint responding)"
      break
      ;;
    no-tester)
      echo "  ERROR: neither curl nor python3 are available to test the URL." >&2
      echo "         Install one and re-run." >&2
      exit 1
      ;;
    *)
      echo "  ✗ manager not reachable (HTTP $HTTP_CODE for $MANAGER_URL/api/agents)"
      ;;
  esac

  if (( CHECK_ATTEMPT >= MAX_CHECK_ATTEMPTS )); then
    echo
    echo "  $MAX_CHECK_ATTEMPTS attempts failed, ${RETRY_SLEEP_S}s apart."
    if [[ ! -t 0 ]]; then
      echo "  Cannot prompt for a decision (stdin is not a TTY). Verify the"
      echo "  manager is running and reachable from this host (firewall,"
      echo "  port 5000), then re-run the installer."
      exit 1
    fi
    while true; do
      read -rp "  [R]etry another $MAX_CHECK_ATTEMPTS attempts, or [Q]uit? " _ans
      case "$(printf '%s' "$_ans" | tr '[:upper:]' '[:lower:]')" in
        r|retry|"")
          CHECK_ATTEMPT=0
          echo "  Restarting probe batch …"
          break
          ;;
        q|quit|exit)
          echo "  Verify the manager is running and reachable, then re-run the"
          echo "  installer when ready."
          exit 1
          ;;
        *)
          echo "  Please answer R (retry) or Q (quit)."
          ;;
      esac
    done
    continue
  fi

  # Explicit URL: just wait + retry the same one — most likely cause is
  # the manager is still warming up. Don't prompt; the operator chose
  # this URL via the CLI flag.
  if $MANAGER_URL_EXPLICIT; then
    echo "  Retrying in ${RETRY_SLEEP_S}s …"
    sleep "$RETRY_SLEEP_S"
    continue
  fi

  if [[ ! -t 0 ]]; then
    echo "  Cannot prompt for a different URL (stdin is not a TTY)."
    echo "  Retrying same URL in ${RETRY_SLEEP_S}s …"
    sleep "$RETRY_SLEEP_S"
    continue
  fi

  echo
  read -rp "  Enter a different URL (or press ENTER to retry the same one): " URL_INPUT
  if [[ -n "$URL_INPUT" ]]; then
    _before="$URL_INPUT"
    MANAGER_URL="$(_normalize_url "$URL_INPUT" 5000)"
    [[ "$_before" != "$MANAGER_URL" ]] && echo "  ⓘ normalized '$_before' → '$MANAGER_URL'"
  else
    sleep "$RETRY_SLEEP_S"
  fi
done
echo "─────────────────────────────────────────────────────────────────────────"

_HOSTNAME_TO_REGISTER="${HOSTNAME_OVERRIDE:-$(hostname)}"
echo
echo "── Checking hostname uniqueness on the manager ────────────────────────"
echo "  Hostname this agent will register as: $_HOSTNAME_TO_REGISTER"
_AGENTS_JSON="$(curl -fsS -m 5 ${CA_PINNED_FILE:+--cacert "$CA_PINNED_FILE"} "$MANAGER_URL/api/agents" 2>/dev/null || true)"
if [[ -z "$_AGENTS_JSON" ]] || ! printf '%s' "$_AGENTS_JSON" | grep -q '"agents"'; then
  echo "  ⓘ couldn't read the registry (HTTP 401/403 or not JSON) — skipping"
  echo "    check. If the hostname collides at runtime the agent's CRITICAL"
  echo "    log will spell out the recovery steps."
else
  if ! command -v python3 >/dev/null 2>&1; then
    echo "  ⓘ python3 not on PATH — skipping uniqueness check"
  else
    # Registry JSON via temp file (env/argv cap ~128 KiB — a large fleet would
    # abort the installer); the program via heredoc reads the file by path. A
    # failed check degrades to "skip" instead of killing install under set -e.
    _agents_tmp="$(mktemp)"
    printf '%s' "$_AGENTS_JSON" > "$_agents_tmp"
    _COLLISION="$(_LLMSYS_COLL_NAME="$_HOSTNAME_TO_REGISTER" _LLMSYS_COLL_FILE="$_agents_tmp" python3 -I - <<'PYEOF'
import json, os
name = os.environ["_LLMSYS_COLL_NAME"]
try:
    with open(os.environ["_LLMSYS_COLL_FILE"]) as f:
        data = json.load(f) or {}
except Exception:
    raise SystemExit(0)
for a in (data.get("agents") or []):
    if a.get("hostname") == name:
        print(f'{a.get("agent_id","?")}|{a.get("registered_from","?")}|{a.get("status","?")}|{a.get("last_seen","?")}')
        break
PYEOF
)" || _COLLISION=""
    rm -f "$_agents_tmp"
    if [[ -n "$_COLLISION" ]]; then
      IFS='|' read -r _C_ID _C_IP _C_STATUS _C_LAST <<<"$_COLLISION"
      echo "  ⚠ A different agent is already registered with this hostname:"
      echo "        agent_id       $_C_ID"
      echo "        registered_from $_C_IP"
      echo "        status         $_C_STATUS"
      echo "        last_seen      $_C_LAST"
      echo
      echo "  Installing a second agent with the same hostname will be rejected"
      echo "  by the manager with HTTP 403 unless this install can present the"
      echo "  prior agent's token. Two clean paths:"
      echo "    (a) Set a unique hostname for this host BEFORE installing the agent"
      echo "        (sudo hostnamectl set-hostname <name>), then re-run this installer."
      echo "    (b) Delete the existing record from the dashboard's Admin tab,"
      echo "        then re-run this installer."
      if [[ -t 0 ]]; then
        # Auto-suggest a unique name and let the operator accept with ENTER.
        _SUGGEST="${_HOSTNAME_TO_REGISTER}-$(date +%s | tail -c 6)"
        echo
        read -rp "  Override the hostname this agent registers as? Suggested [$_SUGGEST] or type a different name, or ENTER to abort: " _NEW_HN
        if [[ -z "$_NEW_HN" ]]; then
          echo
          echo "  Aborted. Pick option (a) or (b) above and re-run."
          exit 1
        fi
        [[ "$_NEW_HN" == "y" || "$_NEW_HN" == "yes" ]] && _NEW_HN="$_SUGGEST"
        HOSTNAME_OVERRIDE="$_NEW_HN"
        echo "  ✓ this agent will register as: $HOSTNAME_OVERRIDE"
      else
        echo
        echo "  ✗ Non-interactive install + hostname collision — aborting."
        echo "    Pass --hostname <unique-name> on the next run, or pre-resolve."
        exit 1
      fi
    else
      echo "  ✓ hostname is unique"
    fi
  fi
fi
unset _AGENTS_JSON _COLLISION _C_ID _C_IP _C_STATUS _C_LAST _SUGGEST _NEW_HN
echo "─────────────────────────────────────────────────────────────────────────"

# _user_exists USER → 0 if exists, 1 otherwise.
_user_exists() { id -u "$1" >/dev/null 2>&1; }

# Runs detect_llama.py and evals its LLAMA_DETECTED_* lines; $1 = port hint.
_run_detect_llama_py() {
  LLAMA_DETECTED_FOUND="" LLAMA_DETECTED_PORT="" LLAMA_DETECTED_HOST=""
  LLAMA_DETECTED_BINARY="" LLAMA_DETECTED_PRESETS_FILE="" LLAMA_DETECTED_MODE=""
  LLAMA_DETECTED_UNIT="" LLAMA_DETECTED_UNIT_USER="" LLAMA_DETECTED_PROCESS_USER=""
  if ! command -v python3 >/dev/null 2>&1; then
    echo "      ⓘ python3 not found; unit name not detected"
    return 0
  fi
  # At most 30 s; python3 holds the limit where there is no timeout command.
  local _out="" _limit=(timeout -k 5 30)
  command -v timeout >/dev/null 2>&1 || _limit=(python3 -I -c \
    'import subprocess, sys; sys.exit(subprocess.run(sys.argv[2:], timeout=float(sys.argv[1])).returncode)' 30)
  _out="$("${_limit[@]}" python3 -I -B "$TMPL_DIR/detect_llama.py" --port "${1:-}" --sh 2>/dev/null)" || _out=""
  eval "$_out"
}

# Runs detect_lms.py and evals its LMS_DETECTED_* lines.
_run_detect_lms_py() {
  LMS_DETECTED_FOUND="" LMS_DETECTED_PROCESS_USER="" LMS_DETECTED_PORT=""
  LMS_DETECTED_API_URL="" LMS_DETECTED_LMS_CMD="" LMS_DETECTED_LMS_USER=""
  if ! command -v python3 >/dev/null 2>&1; then
    echo "      ⓘ python3 not found; LM Studio not detected"
    return 0
  fi
  # At most 30 s; python3 holds the limit where there is no timeout command.
  local _out="" _limit=(timeout -k 5 30)
  command -v timeout >/dev/null 2>&1 || _limit=(python3 -I -c \
    'import subprocess, sys; sys.exit(subprocess.run(sys.argv[2:], timeout=float(sys.argv[1])).returncode)' 30)
  _out="$("${_limit[@]}" python3 -I -B "$TMPL_DIR/detect_lms.py" --sh 2>/dev/null)" || _out=""
  eval "$_out"
}

# Fresh installs: proposes the llama-server's (else LM Studio's) non-root user as the agent user (prompts on a TTY).
# With $1 = vllm, the user of vLLM's service comes after those two.
_propose_agent_user() {
  local _srv="${LLAMA_DETECTED_UNIT_USER:-${LLAMA_DETECTED_PROCESS_USER:-}}" _v="" _name="llama-server" _home=""
  [[ "$_srv" == *[!0-9]* ]] || _srv=""
  if [[ -z "$_srv" || "$_srv" == "root" ]] || ! _user_exists "$_srv"; then
    _srv="${LMS_DETECTED_PROCESS_USER:-}" _name="LM Studio"
    # No running server: the lms file's owner, only when lms sits inside that user's own home.
    if [[ -z "$_srv" && -n "${LMS_DETECTED_LMS_USER:-}" ]]; then
      _home="$(getent passwd "$LMS_DETECTED_LMS_USER" 2>/dev/null | cut -d: -f6 || true)"
      _home="${_home%/}"
      if [[ -n "$_home" && "${LMS_DETECTED_LMS_CMD:-}" == "$_home"/* ]]; then _srv="$LMS_DETECTED_LMS_USER"; fi
    fi
  fi
  if [[ "${1:-}" == vllm && "${VLLM_DETECTED_CONTAINER:-}" != true ]] \
     && { [[ -z "$_srv" || "$_srv" == "root" ]] || ! _user_exists "$_srv"; }; then
    _srv="${VLLM_DETECTED_UNIT_USER:-}" _name="vLLM"
    [[ "$_srv" == *[!0-9]* ]] || _srv=""
  fi
  [[ -z "${EXISTING_USER:-}" && "${USER_ARG_EXPLICIT:-false}" != true ]] || return 0
  [[ -n "$_srv" && "$_srv" != "root" && "$_srv" != "$USER_ARG" && -z "${LLAMA_USER_PROPOSED:-}" ]] || return 0
  _user_exists "$_srv" || return 0
  LLAMA_USER_PROPOSED=1
  if [[ "$_name" == "LM Studio" ]]; then
    echo "      LM Studio runs as $_srv; running the agent as the same user lets it see the server's models."
  elif [[ "$_name" == "vLLM" ]]; then
    echo "      vLLM runs as $_srv; running the agent as the same user lets it read and change the server's settings."
  else
    echo "      llama-server runs as $_srv; running the agent as the same user lets it see the server's models and presets."
  fi
  if [[ -t 0 ]]; then
    read -rp "      Agent run-as user [$_srv]: " _v
    _v="${_v:-$_srv}"
    if _user_exists "$_v"; then USER_ARG="$_v"; else echo "      ⚠ user '$_v' not found; keeping '$USER_ARG'"; fi
  else
    USER_ARG="$_srv"
    echo "      ⓘ running the agent as $_srv (${_name}'s user)"
  fi
}

# _can_write_to PARENT → 0 if we (or sudo) can create files there, 1 otherwise.
# Tests by attempting a no-op `mkdir -p && touch && rm`. The parent of the
# target install dir must already exist; we don't `mkdir` arbitrary chains
# of new directories under root paths because that's surprising.
_can_write_to() {
  local parent="$1"
  if [[ -d "$parent" ]]; then
    # Probe write access — first as the current user, then via sudo if available.
    local tmp="$parent/.lsa-installer-write-probe.$$"
    if (touch "$tmp" 2>/dev/null && rm -f "$tmp"); then
      return 0
    fi
    if [[ -n "$SUDO" ]] && $SUDO test -w "$parent"; then
      return 0
    fi
    # Last-resort sudo touch — covers cases where `test -w` lies due to ACLs.
    if [[ -n "$SUDO" ]] && $SUDO sh -c "touch '$tmp' && rm -f '$tmp'" 2>/dev/null; then
      return 0
    fi
  fi
  return 1
}

echo
echo "── Validating run-as user + install dir ───────────────────────────────"
# Hostname (when overridden) — reject whitespace / control chars / empty
# strings now rather than ship them into the manager registry where they'd
# look like silent corruption.
if [[ -n "$HOSTNAME_OVERRIDE" ]]; then
  if [[ "$HOSTNAME_OVERRIDE" =~ [[:space:]] ]] || [[ ! "$HOSTNAME_OVERRIDE" =~ ^[[:print:]]+$ ]]; then
    echo "  ✗ --hostname must be a single non-empty token without whitespace (got: '$HOSTNAME_OVERRIDE')" >&2
    exit 2
  fi
  echo "  ✓ hostname override: '$HOSTNAME_OVERRIDE'"
fi

# Free-text description — prompt when not passed via --description and we
# have a TTY. Spaces are fine; we just refuse newlines / nulls so the YAML
# write is well-formed (a stray newline would split the value across two
# lines and break parsing).
if [[ -z "$DESCRIPTION_OVERRIDE" && -t 0 ]]; then
  _default_desc="${HOSTNAME_OVERRIDE:-$(hostname)} ($AGENT_OS)"
  read -rp "  Agent description (free text, shown in admin tab) [$_default_desc]: " _v
  DESCRIPTION_OVERRIDE="${_v:-$_default_desc}"
fi
if [[ -n "$DESCRIPTION_OVERRIDE" ]]; then
  # Reject control chars (newline, tab, NUL) that would corrupt the YAML.
  if [[ "$DESCRIPTION_OVERRIDE" =~ [[:cntrl:]] ]]; then
    echo "  ✗ --description must not contain newlines / tabs / control chars" >&2
    exit 2
  fi
  echo "  ✓ description: '$DESCRIPTION_OVERRIDE'"
fi
# Fresh auto installs: a running llama-server's user (else LM Studio's) replaces a missing default user before the account step.
if [[ "$ROLE" == "auto" ]] && ! _user_exists "$USER_ARG"; then
  { $LLAMA_FLAG_EXPLICIT && ! $INSTALL_LLAMA; } || _run_detect_llama_py ""
  $LMS_FLAG_EXPLICIT || _run_detect_lms_py
  if [[ "${LLAMA_DETECTED_FOUND:-}" == true || "${LMS_DETECTED_FOUND:-}" == true ]]; then
    _propose_agent_user
  fi
fi
# Fresh auto installs: else vLLM's user, when neither of those gave one.
if [[ "$ROLE" == "auto" ]] && ! _user_exists "$USER_ARG" && ! $VLLM_FLAG_EXPLICIT && ! $INSTALL_VLLM; then
  _run_detect_vllm_py
  if _vllm_detected; then
    _propose_agent_user vllm
  fi
fi
while ! _user_exists "$USER_ARG"; do
  echo "  ✗ user '$USER_ARG' does not exist on this system"
  if [[ ! -t 0 ]]; then
    echo "    (no TTY — cannot prompt; pass --user EXISTING_USER or pre-create '$USER_ARG'; aborting)" >&2
    exit 1
  fi
  if [[ "$AGENT_OS" == "linux" ]]; then
    echo "    Options:"
    echo "      [c] create '$USER_ARG' now (system user, home /home/$USER_ARG, shell /bin/bash)"
    echo "      [u] enter a different existing username"
    read -rp "    Choice [c/u]: " _choice
    case "$(printf '%s' "${_choice:-c}" | tr '[:upper:]' '[:lower:]')" in
      c|create|"")
        if $SUDO useradd --system --create-home --home-dir "/home/$USER_ARG" --shell /bin/bash "$USER_ARG"; then
          echo "  ✓ created user '$USER_ARG'"
        else
          echo "  ✗ useradd failed for '$USER_ARG' — pick a different user"
          read -rp "    Enter username: " _v
          [[ -n "$_v" ]] && USER_ARG="$_v"
        fi
        ;;
      *)
        read -rp "    Enter username: " _v
        [[ -n "$_v" ]] && USER_ARG="$_v"
        ;;
    esac
  else
    echo "    (macOS user creation isn't automated — create one with System Settings or dscl, then re-run)"
    read -rp "  Enter a different --user (or Ctrl-C to abort): " _v
    [[ -n "$_v" ]] && USER_ARG="$_v"
  fi
done
echo "  ✓ user '$USER_ARG' exists (uid=$(id -u "$USER_ARG"))"

while true; do
  INSTALL_DIR="${INSTALL_DIR%/}"
  PARENT_DIR="$(dirname "$INSTALL_DIR")"
  if ! _install_dir_chars_ok "$INSTALL_DIR"; then
    echo "  ✗ install-dir must be absolute with no whitespace, quotes, or & < > \\ (got: '$INSTALL_DIR')"
  elif [[ -z "$PARENT_DIR" || "$PARENT_DIR" == "$INSTALL_DIR" ]]; then
    echo "  ✗ install-dir '$INSTALL_DIR' has no usable parent"
  elif [[ ! -d "$PARENT_DIR" ]]; then
    echo "  ✗ parent of install-dir does not exist: $PARENT_DIR"
  elif ! _can_write_to "$PARENT_DIR"; then
    echo "  ✗ cannot write to install-dir parent: $PARENT_DIR (need sudo or ownership)"
  else
    echo "  ✓ install-dir parent OK: $PARENT_DIR (target: $INSTALL_DIR)"
    break
  fi
  if [[ ! -t 0 ]]; then
    echo "    (no TTY — cannot prompt for a different install-dir; aborting)" >&2
    exit 1
  fi
  read -rp "  Enter a different --install-dir (or Ctrl-C to abort): " _v
  if [[ -n "$_v" ]]; then
    INSTALL_DIR="${_v%/}"
    # Re-apply the project-name suffix rule for this prompted value.
    if [[ "$(basename "$INSTALL_DIR")" != "llm-systems-agent" ]]; then
      INSTALL_DIR="$INSTALL_DIR/llm-systems-agent"
      echo "    → appended /llm-systems-agent: $INSTALL_DIR"
    fi
  fi
done
echo "─────────────────────────────────────────────────────────────────────────"

# ── Auto-detect providers (only when --role auto) ───────────────────────────
# Comprehensive checks for llama.cpp / LM Studio / OpenClaw, with prompts to
# fill in gaps. Results are folded into ENABLE_* flags + path overrides
# before YAML rendering.

_proc_running() {
  # Returns 0 if any process matches the regex (pgrep -f), 1 otherwise.
  pgrep -f "$1" >/dev/null 2>&1
}

# _first_existing PATHS... → echoes the first path that exists + is executable
# (or just exists for plain config files — stick with -e). Returns 1 if none.
_first_existing() {
  local p
  for p in "$@"; do
    [[ -n "$p" ]] || continue
    if [[ -e "$p" ]]; then
      echo "$p"
      return 0
    fi
  done
  return 1
}

# _binary_from_pid PID → echoes the resolved binary path of a running pid
# by walking, in order:  /proc/<pid>/exe (Linux) → `lsof -p <pid>` txt entry
# (macOS + Linux fallback) → `ps -p <pid> -o comm=` (last resort, may be a
# truncated basename). Empty echo + rc=1 if nothing yields a usable absolute
# path that exists on disk.
#
# Validates the result before returning: must be absolute (/-prefixed) and
# must exist on disk. Without this, when the caller can't ptrace the
# target pid (running as root, /proc/<pid>/exe unreadable), partial
# lsof error output gets parsed by awk and 'denied)' or similar leaks
# back as if it were a binary path — leaving the prompt with garbage.
_binary_from_pid() {
  local pid="$1" path=""
  [[ -z "$pid" ]] && return 1
  if [[ -r "/proc/$pid/exe" ]]; then
    path="$(readlink -f "/proc/$pid/exe" 2>/dev/null || true)"
  fi
  if [[ -z "$path" ]] && command -v lsof >/dev/null 2>&1; then
    # `lsof -p <pid>` lists open files; the FD column 'txt' is the
    # process's running executable. Format is whitespace-delimited;
    # column 9 is NAME (the path). Pipe stderr to /dev/null AND filter
    # out lines that aren't proper file rows (lsof leaks 'access denied'
    # warnings that include the word 'denied' in odd places).
    path="$(lsof -p "$pid" 2>/dev/null \
            | awk 'NR>1 && $4=="txt" && $9 ~ "^/" {print $9; exit}')"
  fi
  if [[ -z "$path" ]]; then
    # `ps -o comm=` may give a basename (less useful) but at least
    # confirms the binary name; combined with `command -v` we can
    # resolve to an absolute path.
    local comm
    comm="$(ps -p "$pid" -o comm= 2>/dev/null | head -1 | xargs)"
    if [[ -n "$comm" ]]; then
      if [[ "$comm" == /* && -x "$comm" ]]; then
        path="$comm"
      elif command -v "$(basename "$comm")" >/dev/null 2>&1; then
        path="$(command -v "$(basename "$comm")")"
      fi
    fi
  fi
  # Final validation: must be absolute, must exist on disk. Empty
  # otherwise so the caller falls through to the known-locations walk
  # instead of recording garbage.
  if [[ -n "$path" && "$path" == /* && -e "$path" ]]; then
    echo "$path"
    return 0
  fi
  return 1
}

# _print_llama_method_help METHODS... — one-line description per build/install method.
_print_llama_method_help() {
  local m
  for m in "$@"; do
    case "$m" in
      custom_script)  echo "        custom_script   run a local build script (default /usr/local/llama-server/build-llama-cpp.sh)" ;;
      source)         echo "        source          git clone + cmake build from source (needs git, cmake, a compiler)" ;;
      release_binary) echo "        release_binary  download a prebuilt llama.cpp release (no compiler/build tools needed)" ;;
      conda)          echo "        conda           install the prebuilt package via conda/mamba (needs conda)" ;;
      homebrew)       echo "        homebrew        install via Homebrew (macOS; needs brew)" ;;
    esac
  done
}

# _print_llama_backend_help — one-line description per source/release_binary backend.
_print_llama_backend_help() {
  echo "        cpu      CPU only — works anywhere, no GPU acceleration"
  echo "        cuda     NVIDIA GPU (CUDA)"
  echo "        vulkan   cross-vendor GPU (AMD/Intel/NVIDIA via Vulkan)"
  echo "        rocm     AMD GPU (ROCm/HIP)"
  echo "        metal    Apple GPU (macOS Metal)"
}

# _install_llama_now METHOD BACKEND — fresh-install llama.cpp as the agent user
# via install/install_llama.py; prints the binary then the build dir, one per line.
_install_llama_now() {
  local method="$1" backend="$2"
  local helper="$SRC_DIR/install/install_llama.py"
  if [[ ! -f "$helper" ]]; then
    _err "install helper not found: $helper"; return 1
  fi
  echo "      → installing llama.cpp (method=$method, backend=$backend) as $USER_ARG …" >&2
  local out
  if ! out="$(_run_as "$USER_ARG" python3 "$helper" \
                --method "$method" --backend "$backend" --agent-user "$USER_ARG")"; then
    _err "llama.cpp install failed"; return 1
  fi
  local bin builddir
  bin="$(printf '%s\n' "$out" | sed -n 's/^RESOLVED_BIN=//p' | head -1)"
  if [[ -z "$bin" ]]; then
    _err "installer did not report a binary path"; return 1
  fi
  builddir="$(printf '%s\n' "$out" | sed -n 's/^RESOLVED_BUILD_DIR=//p' | head -1)"
  printf '%s\n%s\n' "$bin" "$builddir"
}

# _render_llama_unit BIN USER CFG LOG — emit the starter unit text to stdout,
# injecting --metrics, install-chosen --models-preset/--log-file, and --perf.
_render_llama_unit() {
  local bin="$1" user="$2" cfg="$3" log="$4"
  local extra=""
  # Escape \ and " so the values survive systemd's double-quote parsing.
  bin="${bin//\\/\\\\}"; bin="${bin//\"/\\\"}"
  cfg="${cfg//\\/\\\\}"; cfg="${cfg//\"/\\\"}"
  log="${log//\\/\\\\}"; log="${log//\"/\\\"}"
  [[ -n "$cfg" ]] && extra="$extra --models-preset \"$cfg\""
  [[ -n "$log" ]] && extra="$extra --log-file \"$log\""
  extra="$extra --perf"
  extra="${extra# }"
  _subst_tokens "$SRC_DIR/install/llama_server.service.tmpl" \
      '__LLAMA_BIN__' "$bin" '__USER__' "$user" '__EXTRA_ARGS__' "$extra"
}

# _offer_llama_unit UNIT BIN — offer a starter systemd unit pointing at BIN.
# Never overwrites an existing unit; never enables/starts.
_offer_llama_unit() {
  local unit="$1" bin="$2"
  [[ -n "$unit" && -n "$bin" ]] || return 0
  command -v systemctl >/dev/null 2>&1 || return 0
  local target="/etc/systemd/system/$unit"
  if [[ -e "$target" ]]; then
    echo "      ⓘ $unit already exists — leaving it; ensure ExecStart runs '$bin --metrics'"
    return 0
  fi
  local tmpl="$SRC_DIR/install/llama_server.service.tmpl"
  if [[ ! -f "$tmpl" ]]; then
    echo "      ⓘ no unit template; create $unit manually with ExecStart='$bin --metrics …'"
    return 0
  fi
  if [[ ! -t 0 ]]; then
    echo "      ⓘ no TTY — not fabricating $unit; create it with ExecStart='$bin --metrics …'"
    return 0
  fi
  local REPLY
  read -rp "      Create a starter $unit pointing at the new binary? [y/N] " REPLY
  case "$(printf '%s' "$REPLY" | tr '[:upper:]' '[:lower:]')" in
    y|yes) ;;
    *) echo "      → skipped; create $unit manually with ExecStart='$bin --metrics …'"; return 0 ;;
  esac
  _render_llama_unit "$bin" "$USER_ARG" \
    "${LLAMA_CONFIG_INI_OVERRIDE:-}" "${LLAMA_LOG_FILE_OVERRIDE:-}" \
    | $SUDO tee "$target" >/dev/null
  $SUDO chmod 644 "$target"
  $SUDO systemctl daemon-reload || true
  if [[ -n "${LLAMA_CONFIG_INI_OVERRIDE:-}" ]]; then
    _ok "wrote $target (disabled). Review it, then: sudo systemctl enable --now $unit"
  else
    _ok "wrote $target (disabled). Set a model preset/flag, then: sudo systemctl enable --now $unit"
  fi
}

# _offer_vllm_unit UNIT BIN — starter vllm unit; never overwrites/enables.
_offer_vllm_unit() {
  local unit="$1" bin="$2"
  [[ -n "$unit" && -n "$bin" ]] || return 0
  command -v systemctl >/dev/null 2>&1 || return 0
  local target="/etc/systemd/system/$unit"
  if [[ -e "$target" ]]; then
    echo "      ⓘ $unit already exists — leaving it"
    return 0
  fi
  local tmpl="$SRC_DIR/install/vllm.service.tmpl"
  if [[ ! -f "$tmpl" ]]; then
    echo "      ⓘ no vllm unit template; create $unit manually (ExecStart='$bin serve <model> …')"
    return 0
  fi
  _subst_tokens "$tmpl" '__VLLM_BIN__' "$bin" '__USER__' "$USER_ARG" \
      '__MODEL__' "CHANGE-ME-MODEL-ID" '__EXTRA_ARGS__' "" \
    | $SUDO tee "$target" >/dev/null
  $SUDO chmod 644 "$target"
  $SUDO systemctl daemon-reload || true
  _ok "wrote $target (disabled). Edit the model in ExecStart, then: sudo systemctl enable --now $unit"
}

# _printable VALUE — the value's printable ASCII characters, at most 120.
_printable() {
  local LC_ALL=C s="$1"
  s="${s//[^[:print:]]/}"
  printf '%s' "${s:0:120}"
}

# _vllm_owns_port PORT — 0 iff the running vLLM that was found answers on 127.0.0.1:PORT.
_vllm_owns_port() {
  _vllm_detected && [[ "${VLLM_DETECTED_RUNNING:-}" == true && "${VLLM_DETECTED_API_URL:-}" =~ ^https?://127\.0\.0\.1:$1$ ]]
}

# _port_lists_only_vllm PORT — 0 iff every model listed on 127.0.0.1:PORT says vLLM owns it.
_port_lists_only_vllm() {
  [[ "$AGENT_OS" == "linux" ]] || return 1
  timeout -k 1 5 python3 -I -c '
import json, sys, urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open(sys.argv[1], timeout=3) as resp:
    models = json.loads(resp.read(1 << 20))["data"]
sys.exit(not (models and all(m["owned_by"] == "vllm" for m in models)))
' "http://127.0.0.1:$1/v1/models" >/dev/null 2>&1
}

# _llama_port_answers PORT — 0 iff a server that is not vLLM lists its models there.
_llama_port_answers() {
  [[ "$(_probe_http_code "http://127.0.0.1:$1/v1/models")" == "200" ]] && ! _port_lists_only_vllm "$1"
}

# Prints what was found, and a line about the API key when the server wants one.
_vllm_summary_line() {
  local _model _unit _state="stopped" _note=""
  _model="$(_printable "${VLLM_DETECTED_MODEL:-}")"
  _unit="$(_printable "${VLLM_DETECTED_UNIT:-}")"
  if [[ "${VLLM_DETECTED_RUNNING:-}" == true ]]; then
    _state="running"
    if [[ "${VLLM_DETECTED_CONTAINER:-}" == true ]]; then _state="in a container"; fi
  fi
  if [[ -n "${VLLM_DETECTED_API_URL:-}" && "${VLLM_DETECTED_STABLE_URL:-}" != true ]]; then
    _note=" (address not saved, it can change when the container restarts)"
  fi
  echo "      Found vLLM: port ${VLLM_DETECTED_PORT:-unknown}, model ${_model:-unknown}," \
       "service ${_unit:-none}, ${_state}${_note}"
  if [[ "${VLLM_DETECTED_NEEDS_KEY:-}" == true ]]; then
    echo "      This server needs an API key. The agent uses the key it finds when it can read it; otherwise set VLLM_API_KEY in agent_config.yaml."
  fi
}

# Takes the address and service from detection; a --vllm-unit or saved service is kept.
_vllm_set_overrides() {
  local _unit=""
  [[ "${VLLM_DETECTED_CONTAINER:-}" == true ]] || _unit="${VLLM_DETECTED_UNIT:-}"
  [[ "$_unit" =~ ^[A-Za-z0-9_][A-Za-z0-9_.@-]*\.service$ ]] || _unit=""
  if [[ -n "$VLLM_SYSTEMD_UNIT_OVERRIDE" ]]; then
    if [[ "$VLLM_SYSTEMD_UNIT_OVERRIDE" != "${VLLM_DETECTED_UNIT:-}" ]]; then
      echo "      Using $VLLM_SYSTEMD_UNIT_OVERRIDE from --vllm-unit; the address above is not saved."
      return 0
    fi
  elif [[ -z "$(_saved_vllm VLLM_SYSTEMD_UNIT)" ]]; then
    VLLM_SYSTEMD_UNIT_OVERRIDE="$_unit"
  fi
  if [[ "${VLLM_DETECTED_STABLE_URL:-}" == true ]]; then
    VLLM_API_URL_OVERRIDE="${VLLM_DETECTED_API_URL:-}"
  fi
}

# _detect_vllm — enable vLLM when a server or its systemd unit exists on this host.
# When absent on a Linux TTY, offers a pip install (runs later in the script).
_detect_vllm() {
  echo
  echo "  • vLLM"
  local unit
  if _vllm_saved_off; then
    echo "      skipping probe (turned off in agent_config.yaml)"
    if [[ "$(_saved_vllm VLLM_ENABLED | tr '[:upper:]' '[:lower:]')" == true ]]; then ENABLE_VLLM=true; fi
    return 0
  fi
  unit="$(_resolved_vllm_unit)"
  _run_detect_vllm_py
  if [[ -n "${VLLM_DETECT_FAILED:-}" ]]; then
    echo "      ⓘ vLLM could not be checked; the agent looks for it again once it runs"
  fi
  if _vllm_detected; then
    ENABLE_VLLM=true
    _vllm_summary_line
    _vllm_set_overrides
    _propose_agent_user vllm
  elif _vllm_unit_exists "$unit"; then
    ENABLE_VLLM=true
    echo "  ✓ vLLM detected (unit $unit present)"
  else
    echo "  ✗ vLLM not detected (no $unit unit)"
    if [[ "${VLLM_DETECTED_FOUND:-}" == true ]]; then
      echo "      ⓘ a vLLM process runs here but doesn't answer yet; the agent looks for it again once it runs"
    fi
    if [[ "$AGENT_OS" == "linux" && -t 0 ]]; then
      local REPLY _v
      read -rp "      Install vLLM now with pip into a dedicated venv? [y/N] " REPLY
      case "$(printf '%s' "$REPLY" | tr '[:upper:]' '[:lower:]')" in
        y|yes)
          read -rp "      venv directory [$VLLM_VENV_DIR]: " _v
          if [[ -n "$_v" && "$_v" != /* ]]; then
            echo "      ⚠ not an absolute path — keeping $VLLM_VENV_DIR"
            _v=""
          fi
          VLLM_VENV_DIR="${_v:-$VLLM_VENV_DIR}"
          INSTALL_VLLM=true
          echo "      → vLLM will be pip-installed into $VLLM_VENV_DIR later in this run"
          echo "        (needs an NVIDIA GPU with driver CUDA >= 12.8 — checked at install time)"
          ;;
        *) echo "      → skipped (re-run with --install-vllm to install later)" ;;
      esac
    fi
  fi
}

# _offer_vllm_install — CUDA-gated pip install of vLLM into a dedicated venv.
# Pre-built vLLM wheels need CUDA >= 12.8 and an NVIDIA GPU.
_offer_vllm_install() {
  local venv="${VLLM_VENV_DIR:-/opt/vllm}"
  if ! command -v nvidia-smi >/dev/null 2>&1; then
    _warn "vLLM install: no NVIDIA GPU detected (nvidia-smi missing) — skipping (vLLM pip wheels are CUDA-only)"
    return 1
  fi
  local cuda major minor
  cuda="$(nvidia-smi 2>/dev/null | grep -o 'CUDA Version: [0-9.]*' | head -1 | awk '{print $3}')"
  if [[ -n "$cuda" ]]; then
    major="${cuda%%.*}"; minor="${cuda#*.}"; minor="${minor%%.*}"
    if (( major < 12 || (major == 12 && minor < 8) )); then
      _warn "vLLM install: driver CUDA $cuda < 12.8 — pre-built vLLM wheels need >= 12.8"
      if [[ ! -t 0 ]]; then
        echo "      → aborting vLLM install (non-interactive). Upgrade the driver or build from source."
        return 1
      fi
      local REPLY
      read -rp "      Continue anyway (pip install may fail)? [y/N] " REPLY
      case "$(printf '%s' "$REPLY" | tr '[:upper:]' '[:lower:]')" in y|yes) ;; *) return 1 ;; esac
    fi
  else
    _warn "vLLM install: could not read the driver CUDA version from nvidia-smi — proceeding"
  fi
  _section "Installing vLLM (pip) into $venv"
  $SUDO install -d -m 0755 "$venv"
  $SUDO chown "$USER_ARG:$USER_GROUP" "$venv"
  _run_as "$USER_ARG" python3 -I -m venv "$venv" || { _warn "vllm venv creation failed"; return 1; }
  _run_as "$USER_ARG" "$venv/bin/pip" install --upgrade pip >/dev/null 2>&1 || true
  if ! _run_as "$USER_ARG" "$venv/bin/pip" install vllm; then
    _warn "pip install vllm failed — see output above"
    return 1
  fi
  _ok "vLLM installed: $venv/bin/vllm"
  ENABLE_VLLM=true
  _offer_vllm_unit "$(_resolved_vllm_unit)" "$venv/bin/vllm"
}

# Prints the one-line detection summary; $1 = binary, $2 = port, $3 = presets file.
_llama_summary_line() {
  local _mode="unknown"
  case "${LLAMA_DETECTED_MODE:-}" in
    router) _mode="many models" ;;
    single) _mode="one model" ;;
  esac
  echo "      Found llama-server: ${1:-unknown}, port ${2:-unknown}," \
       "unit ${LLAMA_DETECTED_UNIT:-none}, presets ${3:-none}, mode $_mode," \
       "runs as ${LLAMA_DETECTED_UNIT_USER:-${LLAMA_DETECTED_PROCESS_USER:-unknown}}"
}

# No-TTY: sets API URL and unit overrides from detection; $1 = host, $2 = port, $3 = presets file.
_llama_notty_overrides() {
  local _h="${1:-127.0.0.1}"
  [[ "$_h" == "0.0.0.0" || "$_h" == "::" ]] && _h="127.0.0.1"
  if [[ -n "${2:-}" ]]; then
    LLAMA_API_URL_OVERRIDE="http://${_h}:$2"
  else
    echo "      ⓘ using default LLAMA_API_URL"
  fi
  if [[ -n "${LLAMA_DETECTED_UNIT:-}" ]]; then
    LLAMA_SYSTEMD_UNIT_OVERRIDE="$LLAMA_DETECTED_UNIT"
  else
    echo "      ⓘ using default LLAMA_SYSTEMD_UNIT"
  fi
  [[ -n "${3:-}" ]] || echo "      ⓘ using default LLAMA_CONFIG_INI"
}

_detect_llama() {
  echo
  echo "  • llama.cpp"

  # Try to derive sensible defaults from the running process: binary
  # path, install dir, listening host:port. Without this the prompt
  # would default to /usr/local/llama-server + :8080 even when llama
  # was clearly running with different values.
  local detected_bin=""
  local detected_dir=""
  local detected_host=""
  local detected_port=""
  local detected_config=""
  local detected_log=""
  local pid=""
  # Match the llama-server binary specifically — `pgrep -x` compares
  # against argv[0]'s basename, so things like `tail -F llama-server.log`
  # (which root often runs alongside) don't false-match.
  if pgrep -x 'llama-server' >/dev/null 2>&1; then
    pid="$(pgrep -x 'llama-server' | head -1)"
    # Resolve the running binary path via /proc/exe → lsof → ps fallback.
    detected_bin="$(_binary_from_pid "$pid" 2>/dev/null || true)"
    # LM Studio ships its llama.cpp backend as a binary literally named
    # 'llama-server' under ~/.lmstudio/extensions/backends/. That's LM Studio's
    # engine, not a standalone llama.cpp server — don't enable the llama
    # provider for it; the host is detected as an LM Studio provider instead. (#160)
    if [[ "$detected_bin" == *"/.lmstudio/"* ]]; then
      echo "      ⓘ ignoring LM Studio's bundled llama backend ($detected_bin)"
      echo "        — not a standalone llama.cpp server"
      detected_bin=""
      pid=""
    fi
    if [[ -n "$detected_bin" ]]; then
      detected_dir="$(dirname "$detected_bin")"
      echo "      ✓ llama-server binary discovered at: $detected_bin"
    fi

    # Parse --port and --host from the process's argv. llama-server
    # accepts both `--port 8080` and `--port=8080`, same for --host.
    # On Linux: read /proc/<pid>/cmdline (NUL-separated). On macOS or
    # if /proc isn't available: fall back to `ps -o args=`.
    local cmdline=""
    if [[ -r "/proc/$pid/cmdline" ]]; then
      cmdline="$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)"
    fi
    if [[ -z "$cmdline" ]]; then
      cmdline="$(ps -p "$pid" -o args= 2>/dev/null || true)"
    fi
    if [[ -n "$cmdline" ]]; then
      # `|| true` on each: under `set -euo pipefail` a no-match grep in the
      # pipeline (e.g. argv with no --port/--host) returns 1, and with pipefail
      # that propagates to the assignment and kills the script (#160).
      detected_port="$(echo "$cmdline" | grep -oE -- '--port[ =][0-9]+' | grep -oE '[0-9]+' | head -1 || true)"
      detected_host="$(echo "$cmdline" | grep -oE -- '--host[ =][^ ]+' | sed 's/^--host[ =]//' | head -1 || true)"
      # llama-server's config-file flag has had a few names — try them
      # all. Most modern installs use --models-preset (which the user's
      # llama-server configs do); older builds used --config or -c.
      # Only take the first non-empty match.
      detected_config="$(echo "$cmdline" \
                         | grep -oE -- '(--models-preset|--config|-c)[ =][^ ]+' \
                         | sed -E 's/^(--models-preset|--config|-c)[ =]//' \
                         | head -1 || true)"
      detected_log="$(echo "$cmdline" \
                      | grep -oE -- '--log-file[ =][^ ]+' \
                      | sed 's/^--log-file[ =]//' \
                      | head -1 || true)"
    fi
  fi

  # Last-resort port discovery: HTTP probe of common ports + lsof.
  # Done after the cmdline parse so an explicit --port wins.
  # The port of a vLLM that was found is left out.
  local _llama_probe_ports="" _try_port
  for _try_port in 8080 9931 8081; do
    _vllm_owns_port "$_try_port" || _llama_probe_ports+=" $_try_port"
  done
  if [[ -n "$pid" && -z "$detected_port" ]]; then
    for _try_port in $_llama_probe_ports; do
      if _llama_port_answers "$_try_port"; then
        detected_port="$_try_port"
        echo "      ✓ port $_try_port discovered via HTTP probe"
        break
      fi
    done
    if [[ -z "$detected_port" ]] && command -v lsof >/dev/null 2>&1; then
      local _lsof_port
      _lsof_port="$(lsof -nP -iTCP -sTCP:LISTEN -p "$pid" 2>/dev/null \
                    | awk '{print $9}' | grep -oE ':[0-9]+$' | tr -d ':' | head -1)"
      if [[ -n "$_lsof_port" ]]; then
        detected_port="$_lsof_port"
        echo "      ✓ port $_lsof_port discovered via lsof"
      fi
    fi
  fi

  local found=false
  if [[ -n "$detected_bin" ]]; then
    echo "      ✓ found running 'llama-server' (binary: $detected_bin)"
    if [[ -n "$detected_port" ]]; then
      echo "        listening on ${detected_host:-127.0.0.1}:$detected_port"
    else
      echo "        ⓘ port not auto-discovered — prompt will default to 8080 (override at the prompt)"
    fi
    found=true
  elif [[ -n "$detected_port" ]]; then
    echo "      ✓ llama-server (pid $pid) listening on :$detected_port"
    found=true
  else
    for _try_port in $_llama_probe_ports; do
      if _llama_port_answers "$_try_port"; then
        echo "      ✓ HTTP API responding at http://127.0.0.1:$_try_port"
        detected_port="$_try_port"
        found=true
        break
      fi
    done
  fi

  # If we have no binary yet (HTTP-only detection, or pid-extraction
  # failed), walk known install locations. Caller sees the picked path
  # in the binary-prompt default below.
  if $found && [[ -z "$detected_bin" ]]; then
    local _llama_bin=""
    if _llama_bin="$(_first_existing \
                      "$(command -v llama-server 2>/dev/null)" \
                      "/usr/local/llama-server/llama-server" \
                      "/usr/local/bin/llama-server" \
                      "/opt/homebrew/bin/llama-server" \
                      "$HOME/llama.cpp/build/bin/llama-server")"; then
      # Same LM Studio exclusion as the pid path — `command -v` can resolve to
      # LM Studio's bundled backend if it's on PATH (#160).
      if [[ "$_llama_bin" == *"/.lmstudio/"* ]]; then
        echo "      ⓘ ignoring LM Studio's bundled llama backend ($_llama_bin)"
      else
        detected_bin="$_llama_bin"
        detected_dir="$(dirname "$_llama_bin")"
        echo "      ✓ llama-server binary discovered at: $_llama_bin"
      fi
    fi
  fi

  if ! $found; then
    echo "      ✗ no llama-server process; HTTP probes on common ports failed"
    local _llama_just_installed=false _llama_installed_method="" _llama_installed_backend=""
    local _llama_installed_build_dir=""
    local _want_install=false
    if $INSTALL_LLAMA; then
      _want_install=true
    elif [[ -t 0 ]]; then
      read -rp "      Install llama.cpp now with the agent's installer? [y/N] " REPLY
      case "$(printf '%s' "$REPLY" | tr '[:upper:]' '[:lower:]')" in
        y|yes) _want_install=true ;;
      esac
    fi
    if $_want_install; then
      local _m="$INSTALL_LLAMA_METHOD" _b="$INSTALL_LLAMA_BACKEND" _out="" _newbin="" _v
      # Retry loop: on failure, offer another method / quit / skip to manual.
      while true; do
        if [[ -t 0 ]] && ! $INSTALL_LLAMA; then
          echo "      Install methods:"
          _print_llama_method_help source release_binary conda homebrew
          read -rp "      Install method [$_m]: " _v
          _m="${_v:-$_m}"
          echo "      Backends:"
          _print_llama_backend_help
          read -rp "      Backend (cpu/cuda/vulkan/rocm/metal) [$_b]: " _v
          _b="${_v:-$_b}"
        fi
        if _out="$(_install_llama_now "$_m" "$_b")"; then
          _newbin="$(printf '%s\n' "$_out" | sed -n '1p')"
          _llama_installed_build_dir="$(printf '%s\n' "$_out" | sed -n '2p')"
          detected_bin="$_newbin"
          detected_dir="$(dirname "$_newbin")"
          _llama_just_installed=true
          LLAMA_INSTALLED_THIS_RUN=true
          LLAMA_INSTALLED_METHOD="$_m" LLAMA_INSTALLED_BACKEND="$_b"
          _llama_installed_method="$_m"
          _llama_installed_backend="$_b"
          found=true
          _ok "llama.cpp installed → $_newbin"
          break
        fi
        _err "llama.cpp install failed — see the error above"
        # No TTY or CLI-driven (--install-llama): can't prompt; give up the attempt.
        if [[ ! -t 0 ]] || $INSTALL_LLAMA; then
          break
        fi
        echo "      A different method may avoid this — 'release_binary' needs no"
        echo "      compiler/cmake; 'conda'/'homebrew' need that package manager installed."
        echo "      [r] retry with another method   [q] quit to install prerequisites   [s] skip and configure manually"
        read -rp "      Choose [r/q/s]: " _v
        case "$(printf '%s' "$_v" | tr '[:upper:]' '[:lower:]')" in
          r|retry) continue ;;
          q|quit)  _err "aborting install — re-run the installer after installing the prerequisites"; exit 1 ;;
          *)       break ;;
        esac
      done
    fi
    if ! $found; then
      if [[ ! -t 0 ]]; then
        echo "      → skipped (stdin is not a TTY for prompting)"
        return
      fi
      read -rp "      Manually configure llama.cpp now? [y/N] " REPLY
      case "$(printf '%s' "$REPLY" | tr '[:upper:]' '[:lower:]')" in
        y|yes) ;;
        *) echo "      → skipped"; return ;;
      esac
    fi
  fi

  # When found OR the user opted into manual configuration, gather paths.
  # Prefer detect_llama.py results (port, host, presets, unit, users) over the bash probe.
  _run_detect_llama_py "${detected_port:-}"
  if [[ "${LLAMA_DETECTED_FOUND:-}" == true ]]; then
    detected_port="${LLAMA_DETECTED_PORT:-$detected_port}"
    detected_host="${LLAMA_DETECTED_HOST:-$detected_host}"
    detected_config="${LLAMA_DETECTED_PRESETS_FILE:-$detected_config}"
    detected_bin="${detected_bin:-$LLAMA_DETECTED_BINARY}"
  fi
  if [[ "${LLAMA_DETECTED_FOUND:-}" == true || -n "$detected_bin" ]]; then
    _llama_summary_line "$detected_bin" "$detected_port" "$detected_config"
  fi
  _propose_agent_user

  # Detect existing install method from the binary path.
  detected_build_method="custom_script"
  case "$detected_bin" in
    */homebrew/*)                            detected_build_method="homebrew" ;;
    */envs/*|*/miniconda*/*|*/anaconda*/*)   detected_build_method="conda" ;;
  esac
  if [[ "$detected_build_method" == "custom_script" \
        && ! -f /usr/local/llama-server/build-llama-cpp.sh ]] \
     && command -v brew >/dev/null 2>&1 && [[ -x /opt/homebrew/bin/llama-server ]]; then
    detected_build_method="homebrew"
  fi
  # Prefer the method we installed with over path-based detection.
  if [[ "${_llama_just_installed:-false}" == true && -n "${_llama_installed_method:-}" ]]; then
    detected_build_method="$_llama_installed_method"
  fi

  # Skip prompts only if there's no TTY (auto-detect with no terminal).
  ENABLE_LLAMA=true

  if [[ ! -t 0 ]]; then
    # No TTY: keep blank overrides so the agent's class defaults apply.
    # The user will need to edit agent_config.yaml after install if they
    # want non-default paths. We log the caveat clearly.
    echo "      ⓘ no TTY; using agent built-in path defaults — edit agent_config.yaml to override"
    _llama_notty_overrides "$detected_host" "$detected_port" "$detected_config"
    LLAMA_BIN_OVERRIDE="${detected_bin}"
    LLAMA_LOG_FILE_OVERRIDE="${detected_log:-${detected_dir:+$detected_dir/llama-server.log}}"
    LLAMA_CONFIG_INI_OVERRIDE="${detected_config}"
    LLAMA_BUILD_METHOD_OVERRIDE="${detected_build_method:-custom_script}"
    case "$LLAMA_BUILD_METHOD_OVERRIDE" in
      source|release_binary)
        if [[ "${_llama_just_installed:-false}" == true ]]; then
          LLAMA_BUILD_DIR_OVERRIDE="${_llama_installed_build_dir:-}"
          LLAMA_BUILD_BACKEND_OVERRIDE="${_llama_installed_backend:-}"
        fi
        ;;
      *) [[ -n "${detected_bin}" ]] && LLAMA_BUILD_DIR_OVERRIDE="$(dirname "$detected_bin")" ;;
    esac
    return 0
  fi

  local _v _default_dir _default_bin _default_log _default_ini _bin_dir
  _default_dir="${detected_dir:-/usr/local/llama-server}"
  _default_bin="${detected_bin:-$_default_dir/llama-server}"

  read -rp "      Binary path [$_default_bin]: " _v
  LLAMA_BIN_OVERRIDE="${_v:-$_default_bin}"
  # Seed config/log defaults from the directory of the binary just entered.
  _bin_dir="$(dirname "$LLAMA_BIN_OVERRIDE")"

  # Config file: argv-parsed wins, then next-to-binary, then known locations;
  # falls back to a <binary-dir>/config.ini suggestion when nothing exists.
  if [[ -n "$detected_config" && -f "$detected_config" ]]; then
    _default_ini="$detected_config"
    echo "      ✓ config file discovered from running argv: $_default_ini"
  elif _default_ini="$(_first_existing \
                        "$_bin_dir/config.ini" \
                        "$_default_dir/config.ini" \
                        "/usr/local/llama-server/config.ini" \
                        "/etc/llama-server/config.ini" \
                        "/etc/llama-cpp/config.ini" \
                        "$HOME/.config/llama-server/config.ini" \
                        "$HOME/.llama-server/config.ini")"; then
    echo "      ✓ config file found at: $_default_ini"
  else
    _default_ini="$_bin_dir/config.ini"
    echo "      ⓘ no existing config file — suggesting $_default_ini (edit at the prompt)"
  fi

  # Log file: same approach — argv > next-to-binary > known locations > binary dir.
  if [[ -n "$detected_log" && -f "$detected_log" ]]; then
    _default_log="$detected_log"
    echo "      ✓ log file discovered from running argv: $_default_log"
  elif _default_log="$(_first_existing \
                        "$_bin_dir/llama-server.log" \
                        "$_default_dir/llama-server.log" \
                        "/usr/local/llama-server/llama-server.log" \
                        "/var/log/llama-server.log")"; then
    echo "      ✓ log file found at: $_default_log"
  else
    _default_log="$_bin_dir/llama-server.log"
    echo "      ⓘ no existing log file — suggesting $_default_log (edit at the prompt)"
  fi

  # Config-file prompt allows blank when nothing was found; emit a
  # warning if the path the user supplies (or accepts) doesn't exist
  # so they don't ship a config that points at a non-existent file.
  if [[ -n "$_default_ini" ]]; then
    read -rp "      Config file [$_default_ini]: " _v
    LLAMA_CONFIG_INI_OVERRIDE="${_v:-$_default_ini}"
  else
    read -rp "      Config file (full path): " _v
    LLAMA_CONFIG_INI_OVERRIDE="$_v"
  fi
  if [[ -n "$LLAMA_CONFIG_INI_OVERRIDE" && ! -f "$LLAMA_CONFIG_INI_OVERRIDE" ]]; then
    echo "      ⚠ '$LLAMA_CONFIG_INI_OVERRIDE' not found at that path — agent will retry at runtime"
  fi

  if [[ -n "$_default_log" ]]; then
    read -rp "      Log file [$_default_log]: " _v
    LLAMA_LOG_FILE_OVERRIDE="${_v:-$_default_log}"
  else
    read -rp "      Log file (full path): " _v
    LLAMA_LOG_FILE_OVERRIDE="$_v"
  fi
  if [[ -n "$LLAMA_LOG_FILE_OVERRIDE" && ! -f "$LLAMA_LOG_FILE_OVERRIDE" ]]; then
    echo "      ⚠ '$LLAMA_LOG_FILE_OVERRIDE' not found at that path — perf controller will wait for it to appear"
  fi

  local _api_host="${detected_host:-127.0.0.1}"
  if [[ "$_api_host" == "0.0.0.0" || "$_api_host" == "::" ]]; then
    _api_host="127.0.0.1"
  fi
  local _default_api_url="http://${_api_host}:${detected_port:-8080}"
  read -rp "      API URL [$_default_api_url]: " _v
  LLAMA_API_URL_OVERRIDE="${_v:-$_default_api_url}"
  if [[ -n "$LLAMA_API_URL_OVERRIDE" \
        && "$LLAMA_API_URL_OVERRIDE" != http://* \
        && "$LLAMA_API_URL_OVERRIDE" != https://* ]]; then
    LLAMA_API_URL_OVERRIDE="http://$LLAMA_API_URL_OVERRIDE"
  fi

  read -rp "      systemd unit [${LLAMA_DETECTED_UNIT:-llama_server.service}]: " _v
  LLAMA_SYSTEMD_UNIT_OVERRIDE="${_v:-${LLAMA_DETECTED_UNIT:-llama_server.service}}"

  echo "      Build method — how a llama upgrade from the control page will rebuild:"
  _print_llama_method_help custom_script source release_binary conda homebrew
  read -rp "      Build method [$detected_build_method]: " _v
  LLAMA_BUILD_METHOD_OVERRIDE="${_v:-$detected_build_method}"

  # Persist build dir + backend so a later llama upgrade matches the install.
  # source/release: managed root (authoritative when we just installed; blank
  # otherwise so _build_root defaults rather than mis-rooting on dir(bin)).
  case "$LLAMA_BUILD_METHOD_OVERRIDE" in
    source|release_binary)
      if [[ "${_llama_just_installed:-false}" == true ]]; then
        LLAMA_BUILD_DIR_OVERRIDE="${_llama_installed_build_dir:-}"
        LLAMA_BUILD_BACKEND_OVERRIDE="${_llama_installed_backend:-}"
      else
        # Not a fresh install — the backend drives how a later upgrade rebuilds, so ask.
        echo "      Backend — the GPU/CPU variant a $LLAMA_BUILD_METHOD_OVERRIDE upgrade builds:"
        _print_llama_backend_help
        read -rp "      Backend (cpu/cuda/vulkan/rocm/metal) [cpu]: " _v
        LLAMA_BUILD_BACKEND_OVERRIDE="${_v:-cpu}"
      fi
      ;;
    *) LLAMA_BUILD_DIR_OVERRIDE="$_bin_dir" ;;
  esac

  # custom_script: record the build script so a later upgrade reruns the right one.
  if [[ "$LLAMA_BUILD_METHOD_OVERRIDE" == "custom_script" ]]; then
    read -rp "      Build script path [/usr/local/llama-server/build-llama-cpp.sh]: " _v
    LLAMA_BUILD_SCRIPT_OVERRIDE="${_v:-/usr/local/llama-server/build-llama-cpp.sh}"
  fi

  if [[ "${_llama_just_installed:-false}" == true ]]; then
    _offer_llama_unit "$LLAMA_SYSTEMD_UNIT_OVERRIDE" "$LLAMA_BIN_OVERRIDE"
  fi

  echo "      → llama.cpp configured"

  # Once configured, check whether --metrics flag is on the systemd unit
  # or on the running process.
  _check_llama_metrics_flag
}

_check_llama_metrics_flag() {
  local unit="${LLAMA_SYSTEMD_UNIT_OVERRIDE:-llama_server.service}"
  local catout
  catout="$(systemctl cat "$unit" 2>/dev/null || true)"

  # Check the unit file first; if not present (or doesn't have the flag),
  # fall back to inspecting the running process's command line. Either
  # source confirming --metrics is enough.
  if [[ -n "$catout" ]] && echo "$catout" | grep -q -- '--metrics\b'; then
    echo "      ✓ --metrics flag present in $unit"
    return
  fi

  # Process check — `ps -o args` shows the full command line for any
  # llama-server process. `pgrep -af` is also fine but ps is more portable.
  local procargs
  procargs="$(ps -C llama-server -o args= 2>/dev/null || true)"
  if [[ -z "$procargs" ]]; then
    procargs="$(pgrep -af 'llama-server' 2>/dev/null || true)"
  fi
  if echo "$procargs" | grep -q -- '--metrics\b'; then
    echo "      ✓ --metrics flag present on running llama-server process"
    return
  fi

  if [[ -z "$catout" && -z "$procargs" ]]; then
    echo "      ⓘ '$unit' not installed and no running llama-server found;"
    echo "        cannot verify --metrics flag. Add --metrics to llama-server's"
    echo "        args before enabling the unit."
    return
  fi

  echo "      ⚠ --metrics flag NOT found in $unit ExecStart or on the running process"
  echo "        Without it, llama-server's /metrics endpoint stays empty"
  echo "        and tps / KV cache stats won't be collected."
  if [[ -n "$catout" ]]; then
    echo
    echo "        To add it, edit the unit:"
    echo "            sudo systemctl edit --full $unit"
    echo "        Append --metrics to the ExecStart= line, then:"
    echo "            sudo systemctl daemon-reload"
    echo "            sudo systemctl restart $unit"
  fi
}

_detect_lms() {
  echo
  echo "  • LM Studio"

  # a) detect_lms.py: running server (owner, port) or an installed lms command.
  _run_detect_lms_py
  if [[ "${LMS_DETECTED_FOUND:-}" == true ]]; then
    ENABLE_LMS=true
    [[ -z "${LMS_DETECTED_API_URL:-}" ]] || LMS_API_URL_OVERRIDE="$LMS_DETECTED_API_URL"
    [[ -z "${LMS_DETECTED_LMS_CMD:-}" ]] || LMS_CMD_OVERRIDE="$LMS_DETECTED_LMS_CMD"
    local _srv="not running"
    if [[ -n "${LMS_DETECTED_API_URL:-}" && -n "${LMS_DETECTED_PORT:-}" ]]; then
      _srv="running on port $LMS_DETECTED_PORT"
    fi
    echo "      Found LM Studio: server $_srv, lms ${LMS_DETECTED_LMS_CMD:-not found}," \
         "runs as ${LMS_DETECTED_PROCESS_USER:-${LMS_DETECTED_LMS_USER:-unknown}}"
    _propose_agent_user
  fi

  # b) Not detected at all → ask the user whether to configure manually.
  if ! $ENABLE_LMS; then
    echo "      ✗ no LM Studio server and no lms command found"
    if [[ ! -t 0 ]]; then
      echo "      → skipped (stdin is not a TTY for prompting)"
      return
    fi
    read -rp "      Manually configure LM Studio now? [y/N] " REPLY
    case "$(printf '%s' "$REPLY" | tr '[:upper:]' '[:lower:]')" in
      y|yes) ENABLE_LMS=true ;;
      *) echo "      → skipped"; return ;;
    esac
  fi

  if [[ ! -t 0 ]]; then
    echo "      ⓘ no TTY; using detected settings: cmd=${LMS_CMD_OVERRIDE:-default} url=${LMS_API_URL_OVERRIDE:-default}"
    return
  fi

  # Confirm/override binary path. Try `which lms`, then platform conventions.
  local _v _default_cmd
  _default_cmd="$LMS_CMD_OVERRIDE"
  if [[ -z "$_default_cmd" ]]; then
    if command -v lms >/dev/null 2>&1; then
      _default_cmd="$(command -v lms)"
    elif [[ "$AGENT_OS" == "macos" ]]; then
      _default_cmd="$HOME/.lmstudio/bin/lms"
    else
      _default_cmd="/usr/local/bin/lms"
    fi
  fi
  read -rp "      lms binary [$_default_cmd]: " _v
  LMS_CMD_OVERRIDE="${_v:-$_default_cmd}"
  if [[ ! -x "$LMS_CMD_OVERRIDE" && ! -f "$LMS_CMD_OVERRIDE" ]]; then
    echo "      ⚠ '$LMS_CMD_OVERRIDE' not found at that path — agent will retry at runtime"
  fi

  # Confirm/override API URL; defaults to the detected server, else port 1234.
  local _default_url
  _default_url="${LMS_API_URL_OVERRIDE:-http://127.0.0.1:1234}"
  read -rp "      API URL [$_default_url]: " _v
  LMS_API_URL_OVERRIDE="${_v:-$_default_url}"
  # Auto-prepend http:// if the user typed "127.0.0.1:1234"
  if [[ -n "$LMS_API_URL_OVERRIDE" && "$LMS_API_URL_OVERRIDE" != http://* && "$LMS_API_URL_OVERRIDE" != https://* ]]; then
    LMS_API_URL_OVERRIDE="http://$LMS_API_URL_OVERRIDE"
  fi

  echo "      → LM Studio configured (cmd=$LMS_CMD_OVERRIDE  url=$LMS_API_URL_OVERRIDE)"
}

_detect_openclaw() {
  echo
  echo "  • OpenClaw"
  local detected=""

  # a) default install dir ~/.openclaw
  local home_oc="$HOME/.openclaw"
  local home_agents="$home_oc/agents"
  if [[ -d "$home_oc" ]]; then
    detected="installed at $home_oc"
    [[ -d "$home_agents" ]] && OPENCLAW_AGENTS_DIR_OVERRIDE="$home_agents"
  # b) running gateway process
  elif _proc_running 'gateway --port 18789|openclaw.*gateway'; then
    detected="gateway running on port 18789"
  # c) `which openclaw`
  elif command -v openclaw >/dev/null 2>&1; then
    detected="openclaw binary at $(command -v openclaw)"
  fi

  if [[ -n "$detected" ]]; then
    echo "      ✓ $detected"
    ENABLE_OPENCLAW=true
  else
    echo "      ✗ no ~/.openclaw, no gateway process on :18789, no openclaw binary"
    if [[ -t 0 ]]; then
      read -rp "      Manually configure OpenClaw now? [y/N/skip] " REPLY
      case "$(printf '%s' "$REPLY" | tr '[:upper:]' '[:lower:]')" in
        y|yes)
          local _v
          read -rp "      Install dir [$HOME/.openclaw]: " _v
          local _dir="${_v:-$HOME/.openclaw}"
          OPENCLAW_AGENTS_DIR_OVERRIDE="$_dir/agents"
          ENABLE_OPENCLAW=true
          echo "      → OpenClaw manually configured (agents dir: $OPENCLAW_AGENTS_DIR_OVERRIDE)"
          ;;
        *)
          echo "      → skipped"
          ;;
      esac
    fi
  fi

  if $ENABLE_OPENCLAW && [[ -t 0 ]]; then
    echo
    local ae_url
    ae_url="$(_alarm_engine_url_from_manager)"
    echo "      OpenClaw can push OTLP metrics/traces/logs to the alarm engine."
    echo "      Suggested OTEL endpoint: $ae_url"
    if ! command -v openclaw >/dev/null 2>&1; then
      echo "      ⓘ 'openclaw' is not on PATH — if you say yes, the installer"
      echo "        will try anyway and tell you which commands failed so you"
      echo "        can run them manually with the correct binary path."
    fi
    read -rp "      Configure OpenClaw OTEL now (writes via 'openclaw config set')? [y/N] " REPLY
    case "$(printf '%s' "$REPLY" | tr '[:upper:]' '[:lower:]')" in
      y|yes)
        _configure_openclaw_otel "$ae_url"
        ;;
      *)
        echo "      → skipped (you can run the openclaw config set commands manually later)"
        ;;
    esac
  fi
}

_detect_imggen() {
  echo
  echo "  • Image Generation (stable-diffusion.cpp)"
  local detected=""
  # a) running sd-server process
  if _proc_running 'sd-server'; then
    detected="sd-server process running"
  # b) HTTP probe on the well-known sd.cpp port, only when LM Studio is off
  #    and vLLM isn't on that port.
  elif [[ "$ENABLE_LMS" != "true" ]] && ! _vllm_owns_port 1234 \
       && [[ "$(_probe_http_code http://127.0.0.1:1234/)" =~ ^(200|404)$ ]] \
       && ! _port_lists_only_vllm 1234; then
    detected="HTTP responder on 127.0.0.1:1234"
  fi

  if [[ -n "$detected" ]]; then
    echo "      ✓ $detected"
    ENABLE_IMGGEN=true
  else
    if [[ "$ENABLE_LMS" == "true" ]]; then
      echo "      ✗ no sd-server process (skipped :1234 probe — LM Studio owns that port)"
    else
      echo "      ✗ no sd-server process, nothing on :1234"
    fi
    if [[ -t 0 ]]; then
      read -rp "      Enable image generation capability anyway? [y/N] " REPLY
      case "$(printf '%s' "$REPLY" | tr '[:upper:]' '[:lower:]')" in
        y|yes)
          ENABLE_IMGGEN=true
          echo "      → image_gen capability advertised (operator confirmed)"
          ;;
        *)
          echo "      → skipped"
          ;;
      esac
    fi
  fi
}

_configure_openclaw_otel() {
  local endpoint="$1"
  echo "      Running openclaw config set commands…"
  local cmds=(
    "diagnostics.enabled=true"
    "diagnostics.otel.enabled=true"
    "diagnostics.otel.traces=true"
    "diagnostics.otel.metrics=true"
    "diagnostics.otel.logs=true"
    "diagnostics.otel.protocol=http/protobuf"
    "diagnostics.otel.endpoint=$endpoint"
    "diagnostics.otel.serviceName=openclaw-gateway"
  )
  local fail=0
  for kv in "${cmds[@]}"; do
    local k="${kv%%=*}" v="${kv#*=}"
    if openclaw config set "$k" "$v" >/dev/null 2>&1; then
      echo "        ✓ $k = $v"
    else
      echo "        ✗ failed: openclaw config set $k \"$v\""
      fail=1
    fi
  done
  if [[ $fail -eq 0 ]]; then
    echo "      ✓ OpenClaw OTEL configured. Restart the gateway for changes to take effect."
  else
    echo "      ⚠ Some openclaw config commands failed — review above output."
  fi
}

if $INSTALL_LLAMA && [[ "$ROLE" != "auto" ]]; then
  _warn "--install-llama only applies with --role auto; ignoring for role=$ROLE"
fi

if [[ "$ROLE" == "auto" ]]; then
  echo
  echo "── Auto-detecting providers (role=auto) ────────────────────────────────"
  # vLLM is looked for first, so the probes below can leave out its port.
  _run_detect_vllm_py
  if $LLAMA_FLAG_EXPLICIT && ! $INSTALL_LLAMA; then
    echo
    echo "  • llama.cpp — skipping probe (--$([ "$ENABLE_LLAMA" = "true" ] && echo "enable" || echo "no")-llama set on CLI)"
  else
    _detect_llama
  fi
  if $LMS_FLAG_EXPLICIT; then
    echo
    echo "  • LM Studio — skipping probe (--$([ "$ENABLE_LMS" = "true" ] && echo "enable" || echo "no")-lms set on CLI)"
  else
    _detect_lms
  fi
  if $VLLM_FLAG_EXPLICIT || $INSTALL_VLLM; then
    echo
    echo "  • vLLM — skipping probe (vllm flag set on CLI)"
  else
    _detect_vllm
  fi
  if $OPENCLAW_FLAG_EXPLICIT; then
    echo
    echo "  • OpenClaw — skipping probe (--$([ "$ENABLE_OPENCLAW" = "true" ] && echo "enable" || echo "no")-openclaw set on CLI)"
  else
    _detect_openclaw
  fi
  if ${IMGGEN_FLAG_EXPLICIT:-false}; then
    echo
    echo "  • Image Generation — skipping probe (--$([ "$ENABLE_IMGGEN" = "true" ] && echo "enable" || echo "no")-imggen set on CLI)"
  else
    _detect_imggen
  fi

  # Resolve role from what was found. The role label only encodes the
  # three inference providers (llama / lms / vllm); OpenClaw is observability
  # and doesn't shift the role.
  _providers=0
  $ENABLE_LLAMA && _providers=$((_providers + 1))
  $ENABLE_LMS && _providers=$((_providers + 1))
  [[ "$ENABLE_VLLM" == "true" ]] && _providers=$((_providers + 1))
  if [[ $_providers -gt 1 ]]; then
    ROLE="mixed"
  elif $ENABLE_LLAMA; then
    ROLE="llama_host"
  elif $ENABLE_LMS; then
    ROLE="lms_host"
  elif [[ "$ENABLE_VLLM" == "true" ]]; then
    ROLE="vllm_host"
  else
    ROLE="system_only"
  fi
  # The YAML keeps "auto" so the agent re-probes at start and picks up a llama-server installed later.
  ROLE_WRITTEN="auto"
  echo
  echo "  → resolved role: $ROLE"

    if [[ "$AGENT_OS" == "linux" ]]; then
    echo
    echo "  • Self-monitor probes (manager / alarm engine)"
    if $MONITOR_MANAGER_FLAG_EXPLICIT; then
      echo "      manager:       skipping probe (--$([ "$ENABLE_MONITOR_MANAGER" = "true" ] && echo "enable" || echo "no")-monitor-manager set on CLI)"
    elif systemctl is-active --quiet llm-systems-manager.service 2>/dev/null; then
      ENABLE_MONITOR_MANAGER=true
      echo "      manager:       llm-systems-manager.service is active → enabling MONITOR_MANAGER_ENABLED"
    else
      echo "      manager:       llm-systems-manager.service not active → leaving MONITOR_MANAGER_ENABLED=false"
    fi
    if $MONITOR_ALARM_FLAG_EXPLICIT; then
      echo "      alarm engine:  skipping probe (--$([ "$ENABLE_MONITOR_ALARM" = "true" ] && echo "enable" || echo "no")-monitor-alarm set on CLI)"
    elif systemctl is-active --quiet llm-systems-alarm-engine.service 2>/dev/null; then
      ENABLE_MONITOR_ALARM=true
      echo "      alarm engine:  llm-systems-alarm-engine.service is active → enabling MONITOR_ALARM_ENGINE_ENABLED"
    else
      echo "      alarm engine:  llm-systems-alarm-engine.service not active → leaving MONITOR_ALARM_ENGINE_ENABLED=false"
    fi
    if $MONITOR_INFLUXDB_DISK_FLAG_EXPLICIT; then
      echo "      influxdb disk: skipping probe (--$([ "$ENABLE_MONITOR_INFLUXDB_DISK" = "true" ] && echo "enable" || echo "no")-monitor-influxdb-disk set on CLI)"
    elif systemctl is-active --quiet influxdb.service 2>/dev/null; then
      if systemctl is-active --quiet llm-systems-alarm-engine.service 2>/dev/null; then
        ENABLE_MONITOR_INFLUXDB_DISK=false
        echo "      influxdb disk: alarm engine is colocated → leaving MONITOR_INFLUXDB_DISK_ENABLED=false (AE's influx_monitor owns the probe here)"
      else
        ENABLE_MONITOR_INFLUXDB_DISK=true
        echo "      influxdb disk: influxdb.service is active without AE → enabling MONITOR_INFLUXDB_DISK_ENABLED (agent is the only probe source)"
      fi
    else
      ENABLE_MONITOR_INFLUXDB_DISK=false
      echo "      influxdb disk: influxdb.service not active → leaving MONITOR_INFLUXDB_DISK_ENABLED=false"
    fi
  fi
  echo "─────────────────────────────────────────────────────────────────────────"
fi

# Tri-state collector flags: "auto" defers to the runtime probe; detection
# upgrades it to an affirmative "true". macOS gets "false" (Linux-only helpers).
_hw_default=auto
[[ "$AGENT_OS" == "linux" ]] || _hw_default=false
COLLECT_GPU=$_hw_default
COLLECT_SENSORS=$_hw_default
COLLECT_LIQUIDCTL=$_hw_default
COLLECT_UPS=$_hw_default
COLLECT_ISCSI=$_hw_default

# _offer_apt_install LABEL PKGS BINARY DESCRIPTION
#   Returns 0 if BINARY ends up on PATH (already there OR installed now).
#   Returns 1 if missing AND operator declined / non-interactive / apt fails.
_offer_apt_install() {
  local label="$1" pkgs="$2" binary="$3" description="$4"
  if command -v "$binary" >/dev/null 2>&1; then
    return 0
  fi
  if $SKIP_PREREQ_INSTALL; then
    echo "    $label: '$binary' missing, --no-prereq-install set → skipping"
    return 1
  fi
  if [[ ! -t 0 ]]; then
    echo "    $label: '$binary' missing, no TTY → skipping (apt-get install $pkgs to enable)"
    return 1
  fi
  if ! command -v apt-get >/dev/null 2>&1; then
    echo "    $label: '$binary' missing and apt-get not available → skipping"
    return 1
  fi
  echo "    $label: '$binary' not installed — $description"
  read -rp "      Install $pkgs now? [Y/n] " _ans
  case "$(printf '%s' "$_ans" | tr '[:upper:]' '[:lower:]')" in
    ""|y|yes) ;;
    *) echo "      declined — leaving disabled"; return 1 ;;
  esac
  # Wait for another apt/dpkg process instead of failing at once; show apt's error on failure.
  local _out
  # shellcheck disable=SC2086
  if _out="$($SUDO apt-get -o "DPkg::Lock::Timeout=${LLMSYS_APT_LOCK_TIMEOUT:-300}" install -y $pkgs 2>&1)"; then
    hash -r 2>/dev/null || true
    if command -v "$binary" >/dev/null 2>&1; then
      echo "      ✓ installed"
      return 0
    fi
    echo "      ✗ apt reported success but '$binary' still not on PATH"
    return 1
  fi
  printf '%s\n' "$_out" | tail -n 5 | sed 's/^/        /'
  echo "      ✗ apt-get install $pkgs failed — run: sudo apt-get install -y $pkgs, then re-run the installer"
  return 1
}

# GPU: PCI vendor 0x1002 (AMD) or 0x10de (NVIDIA) on any DRM card, for every role.
_gpu_vendor=""
for _v in /sys/class/drm/card[0-9]*/device/vendor; do
  [[ -f "$_v" ]] || continue
  case "$(cat "$_v" 2>/dev/null)" in
    0x1002) _gpu_vendor=AMD;    break ;;
    0x10de) _gpu_vendor=NVIDIA; break ;;
  esac
done
if [[ "$AGENT_OS" == "linux" ]] && [[ "$ROLE" != "system_only" ]]; then
  echo
  echo "── Host hardware collectors ────────────────────────────────────────────"
  # AMD reads sysfs; NVIDIA needs nvidia-smi from nvidia-utils, which is offered for install.
  case "$_gpu_vendor" in
    AMD)
      COLLECT_GPU=true
      echo "    GPU:         AMD detected → COLLECT_GPU_ENABLED=true (sysfs, no binary needed)"
      ;;
    NVIDIA)
      if _offer_apt_install "GPU" "nvidia-utils-535" "nvidia-smi" \
           "needed to read NVIDIA GPU metrics (temperature, VRAM, power, util)"; then
        COLLECT_GPU=true
        echo "    GPU:         NVIDIA detected + nvidia-smi available → COLLECT_GPU_ENABLED=true"
      else
        echo "    GPU:         NVIDIA detected but nvidia-smi missing → COLLECT_GPU_ENABLED=auto (re-probed at runtime)"
      fi
      ;;
    *)
      echo "    GPU:         no AMD/NVIDIA card → COLLECT_GPU_ENABLED=auto (re-probed at runtime)"
      ;;
  esac

  if _offer_apt_install "lm-sensors" "lm-sensors" "sensors" \
       "reads CPU / motherboard temperature, voltage, and fan sensors"; then
    if sensors -j 2>/dev/null | grep -q '[^[:space:]]'; then
      COLLECT_SENSORS=true
      echo "    lm-sensors:  installed and reporting → COLLECT_SENSORS_ENABLED=true"
    else
      echo "    lm-sensors:  installed but no sensors detected — run 'sudo sensors-detect' first → COLLECT_SENSORS_ENABLED=auto (re-probed at runtime)"
    fi
  fi

  if _offer_apt_install "liquidctl" "liquidctl" "liquidctl" \
       "controls NZXT Kraken AIOs, Corsair PSUs, NZXT Smart Device V2, etc."; then
    # Binary present — only enable if a supported device is actually wired up.
    # The collector reads Kraken / HX1000i / Smart Device, so gate on those.
    if $SUDO liquidctl list 2>/dev/null | grep -qiE 'kraken|hx1000i|smart device'; then
      COLLECT_LIQUIDCTL=true
      echo "    liquidctl:   supported device found → COLLECT_LIQUIDCTL_ENABLED=true"
    else
      echo "    liquidctl:   installed, no Kraken/HX1000i/Smart Device → COLLECT_LIQUIDCTL_ENABLED=auto (re-probed at runtime)"
    fi
  fi

  if command -v upower >/dev/null 2>&1 && upower -e 2>/dev/null | grep -qi ups; then
    COLLECT_UPS=true
    echo "    UPS:         upower reports a UPS → COLLECT_UPS_ENABLED=true"
  else
    echo "    UPS:         no UPS via upower → COLLECT_UPS_ENABLED=auto (re-probed at runtime)"
  fi
  if [[ -d /sys/class/iscsi_session ]] && [[ -n "$(ls -A /sys/class/iscsi_session 2>/dev/null)" ]]; then
    COLLECT_ISCSI=true
    echo "    iSCSI:       active session(s) → COLLECT_ISCSI_ENABLED=true"
  else
    echo "    iSCSI:       no active sessions → COLLECT_ISCSI_ENABLED=auto (re-probed at runtime)"
  fi
  echo "─────────────────────────────────────────────────────────────────────────"
fi

# Affirmative "true" only — "auto" means nothing was detected at install time.
_hw_monitoring=false
if [[ "$COLLECT_GPU" == "true" || "$COLLECT_SENSORS" == "true" || "$COLLECT_LIQUIDCTL" == "true" ]]; then
  _hw_monitoring=true
fi
if [[ "$AGENT_OS" == "linux" ]] \
   && ! $PERF_FLAG_EXPLICIT \
   && $_hw_monitoring \
   && { [[ "$ENABLE_LLAMA" == "true" ]] || [[ "$ENABLE_LMS" == "true" ]]; }; then
  if [[ "$ENABLE_LLAMA" == "true" && "$ENABLE_LMS" == "true" ]]; then
    _providers="llama + lms"
  elif [[ "$ENABLE_LLAMA" == "true" ]]; then
    _providers="llama"
  else
    _providers="lms"
  fi
  echo
  echo "── Perf controller (optional) ──────────────────────────────────────────"
  echo "  This host has hardware monitoring enabled and runs $_providers."
  echo "  The perf controller switches CPU governor + GPU power profile when"
  echo "  llama-server transitions between awake/sleeping, saving power when"
  echo "  idle and ramping for inference. Requires llama-server (LLM Studio"
  echo "  hosts won't see transitions and the controller will idle)."
  echo "  Caveat: runs 'sudo systemctl reload-or-restart performance|powersave'"
  echo "  on each transition — modifies host state."
  if [[ -t 0 ]]; then
    read -rp "  Enable PERF_CONTROLLER_ENABLED? [y/N] " _ans
    case "$(printf '%s' "$_ans" | tr '[:upper:]' '[:lower:]')" in
      y|yes) ENABLE_PERF=true;  echo "  ✓ enabled" ;;
      *)     ENABLE_PERF=false; echo "  ✗ left disabled" ;;
    esac
  else
    echo "  (no TTY — leaving disabled; pass --enable-perf to opt in non-interactively)"
  fi
  echo "─────────────────────────────────────────────────────────────────────────"
fi

# Auto-install the example perf units when the controller is enabled so it has
# targets to trigger; refuse-to-overwrite (section 7) keeps tuned hosts safe (#138).
if $ENABLE_PERF && [[ "$AGENT_OS" == "linux" ]] && ! $INSTALL_PERF_UNITS; then
  INSTALL_PERF_UNITS=true
  echo "  ⓘ perf controller enabled → will install example performance/powersave units"
fi

echo
echo "── LLM Systems Agent install Summary ─────────────────────────────────────────"
echo "  OS:           $AGENT_OS"
echo "  user:         $USER_ARG"
echo "  install-dir:  $INSTALL_DIR"
echo "  hostname:     ${HOSTNAME_OVERRIDE:-$(hostname) (auto)}"
echo "  description:  ${DESCRIPTION_OVERRIDE:-(none)}"
echo "  manager-url:  $MANAGER_URL"
_enroll_state="no secret"
[[ -n "$ENROLLMENT_SECRET" || -f "$INSTALL_DIR/data/enrollment-secret" ]] && _enroll_state="secret on file"
echo "  enrollment:   $_enroll_state"
echo "  manager CA:   $([[ -n "$CA_PINNED_FILE" ]] && echo "pinned at install" || echo "delivered after approval")"
echo "  alarm-url:    $(_alarm_engine_url_from_manager)"
echo "  role:         $ROLE"
echo "  enable-perf:  $ENABLE_PERF"
echo "  perf-units:   $INSTALL_PERF_UNITS"
echo "  enable-llama: $ENABLE_LLAMA"
echo "  enable-lms:   $ENABLE_LMS"
echo "  enable-openclaw: $ENABLE_OPENCLAW"
echo "  enable-imggen:   $ENABLE_IMGGEN"
echo "  monitor-manager: $ENABLE_MONITOR_MANAGER"
echo "  monitor-alarm:   $ENABLE_MONITOR_ALARM"
echo "  collect-gpu:     $COLLECT_GPU"
echo "  collect-sensors: $COLLECT_SENSORS"
echo "  collect-liquidctl: $COLLECT_LIQUIDCTL"
echo "  collect-ups:     $COLLECT_UPS"
echo "  collect-iscsi:   $COLLECT_ISCSI"
echo "  skip-sudoers: $SKIP_SUDOERS"
echo "  skip-service: $SKIP_SERVICE"
echo "─────────────────────────────────────────────────────────────────────────"
echo
echo "── Checking prerequisites ───────────────────────────────────────────────"

PREREQ_MISSING=()             # human-friendly list for display
APT_PKGS=()                   # what to install via apt
DNF_PKGS=()                   # what to install via dnf
BREW_PKGS=()                  # what to install via brew

PYTHON3=""
_is_modern_python() {
  local cand="$1" v=""
  [[ -n "$cand" && -x "$cand" ]] || return 1
  v="$("$cand" -I -c 'import sys
if sys.version_info >= (3, 10):
    print(f"{sys.version_info.major}.{sys.version_info.minor}")
' 2>/dev/null)" || return 1
  [[ -n "$v" ]] || return 1
  echo "$v"
}

_python3_candidates=(
  "${PYTHON3:-}"
  "$(command -v python3 2>/dev/null || true)"
  "$(command -v python3.13 2>/dev/null || true)"
  "$(command -v python3.12 2>/dev/null || true)"
  "$(command -v python3.11 2>/dev/null || true)"
  "$(command -v python3.10 2>/dev/null || true)"
  /opt/homebrew/bin/python3
  /opt/homebrew/bin/python3.13
  /opt/homebrew/bin/python3.12
  /opt/homebrew/bin/python3.11
  /opt/homebrew/bin/python3.10
  /usr/local/bin/python3
  /usr/local/bin/python3.13
  /usr/local/bin/python3.12
  /usr/local/bin/python3.11
  /usr/local/bin/python3.10
  /usr/bin/python3
)
PY_FOUND_VER=""
for _cand in "${_python3_candidates[@]}"; do
  [[ -n "$_cand" ]] || continue
  if PY_FOUND_VER="$(_is_modern_python "$_cand")"; then
    PYTHON3="$_cand"
    break
  fi
done
unset _python3_candidates _cand

if [[ -z "$PYTHON3" ]]; then
  # Nothing modern enough was found. Decide what to install.
  PY_VER_DETECTED="?"
  if command -v python3 >/dev/null 2>&1; then
    PY_VER_DETECTED="$(python3 -I -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || echo "?")"
  fi
  PREREQ_MISSING+=("python3 >= 3.10 (system python3 = $PY_VER_DETECTED)")
  APT_PKGS+=("python3" "python3-venv" "python3-pip")
  DNF_PKGS+=("python3" "python3-pip")
  BREW_PKGS+=("python@3.12")
else
  echo "  ✓ python3 $PY_FOUND_VER at: $PYTHON3"
  _probe_dir="$(mktemp -d -t lsa-venv-probe.XXXXXX)"
  if ! "$PYTHON3" -I -m venv "$_probe_dir/v" >/dev/null 2>&1; then
    PREREQ_MISSING+=("python3 venv (build a venv with bundled pip)")
    APT_PKGS+=("python3-venv" "python3-pip")
    DNF_PKGS+=("python3-pip")
  fi
  rm -rf "$_probe_dir"
  unset _probe_dir
fi

if [[ "$AGENT_OS" == "linux" && "$SKIP_SUDOERS" == "false" \
      && "$ENABLE_LLAMA" != "true" && "$ENABLE_PERF" != "true" \
      && "$ENABLE_VLLM" != "true" && "$INSTALL_VLLM" != "true" ]]; then
  echo "  ⓘ installing sudoers now (no llama, no vllm, no perf controller yet — a llama-server installed later is picked up without a root update)"
elif [[ "$AGENT_OS" == "linux" && "$SKIP_SUDOERS" == "true" \
      && ( "$ENABLE_LLAMA" == "true" || "$ENABLE_PERF" == "true" \
           || "$ENABLE_VLLM" == "true" || "$INSTALL_VLLM" == "true" ) ]]; then
  _warn "--no-sudoers with llama/vllm/perf enabled: the agent's sudo-backed actions"
  echo "    (managed unit restarts; ExecStart edits via svcconfig) will"
  echo "    fail safe as unavailable. Re-run without --no-sudoers to enable them."
fi

# Linux-specific: visudo (for sudoers validation), systemctl
if [[ "$AGENT_OS" == "linux" ]]; then
  if ! $SKIP_SUDOERS && ! command -v visudo >/dev/null 2>&1; then
    PREREQ_MISSING+=("visudo (sudo package)")
    APT_PKGS+=("sudo")
    DNF_PKGS+=("sudo")
  fi
  if ! $SKIP_SERVICE && ! command -v systemctl >/dev/null 2>&1; then
    PREREQ_MISSING+=("systemctl (systemd)")
    # Both apt + dnf already include systemd in base; if it's missing, the
    # VM is unusual enough that we punt.
    SKIP_PREREQ_INSTALL=true
  fi
fi

# Dedupe pkg lists
if (( ${#APT_PKGS[@]} )); then
  IFS=$'\n' read -r -d '' -a APT_PKGS < <(printf "%s\n" "${APT_PKGS[@]}" | sort -u && printf '\0')
fi
if (( ${#DNF_PKGS[@]} )); then
  IFS=$'\n' read -r -d '' -a DNF_PKGS < <(printf "%s\n" "${DNF_PKGS[@]}" | sort -u && printf '\0')
fi
if (( ${#BREW_PKGS[@]} )); then
  IFS=$'\n' read -r -d '' -a BREW_PKGS < <(printf "%s\n" "${BREW_PKGS[@]}" | sort -u && printf '\0')
fi

if (( ${#PREREQ_MISSING[@]} == 0 )); then
  echo "  ✓ all prerequisites present"
else
  echo "  ✗ missing prerequisites:"
  printf "      - %s\n" "${PREREQ_MISSING[@]}"

  # Pick the install command for this distro. Prefix with $SUDO (empty when
  # already root) so installing the sudo package itself works on a root box
  # that has no sudo — `sudo apt-get install sudo` would be a chicken-and-egg.
  _S="${SUDO:+$SUDO }"
  INSTALL_CMD=""
  if [[ "$AGENT_OS" == "linux" ]]; then
    if [[ -f /etc/debian_version ]] && command -v apt-get >/dev/null 2>&1 && (( ${#APT_PKGS[@]} )); then
      INSTALL_CMD="${_S}apt-get update && ${_S}apt-get install -y ${APT_PKGS[*]}"
    elif [[ -f /etc/redhat-release ]] && command -v dnf >/dev/null 2>&1 && (( ${#DNF_PKGS[@]} )); then
      INSTALL_CMD="${_S}dnf install -y ${DNF_PKGS[*]}"
    elif command -v yum >/dev/null 2>&1 && (( ${#DNF_PKGS[@]} )); then
      INSTALL_CMD="${_S}yum install -y ${DNF_PKGS[*]}"
    fi
  elif [[ "$AGENT_OS" == "macos" ]]; then
    if command -v brew >/dev/null 2>&1 && (( ${#BREW_PKGS[@]} )); then
      INSTALL_CMD="brew install ${BREW_PKGS[*]}"
    fi
  fi

  if $SKIP_PREREQ_INSTALL || [[ -z "$INSTALL_CMD" ]]; then
    echo
    echo "  Cannot auto-install on this system. Please install manually and re-run."
    if [[ -n "$INSTALL_CMD" ]]; then
      echo "  Suggested:  $INSTALL_CMD"
    fi
    exit 1
  fi

  echo
  echo "  The installer can run this for you:"
  echo "      $INSTALL_CMD"
  echo
  echo "  System packages will only be installed with your explicit consent."
  echo "  -y/--yes does NOT cover this — touching system packages always asks."

  # Refuse to auto-install in any non-interactive context. We require the
  # user to type the confirmation themselves so the installer never silently
  # touches system-package state.
  if [[ ! -t 0 ]]; then
    echo
    echo "ERROR: stdin is not a TTY — cannot prompt for prereq-install consent." >&2
    echo "       Run interactively, or install the packages manually:" >&2
    echo "         $INSTALL_CMD" >&2
    exit 1
  fi
  read -rp "  Install missing prerequisites now? [Y/n] " REPLY
  case "$(printf '%s' "$REPLY" | tr '[:upper:]' '[:lower:]')" in
    ""|y|yes)
      echo "  Running prereq install…"
      eval "$INSTALL_CMD"
      hash -r 2>/dev/null || true

      PYTHON3=""
      PY_FOUND_VER=""
      _post_candidates=(
        "$(command -v python3 2>/dev/null || true)"
        "$(command -v python3.13 2>/dev/null || true)"
        "$(command -v python3.12 2>/dev/null || true)"
        "$(command -v python3.11 2>/dev/null || true)"
        "$(command -v python3.10 2>/dev/null || true)"
        /opt/homebrew/bin/python3
        /opt/homebrew/bin/python3.13
        /opt/homebrew/bin/python3.12
        /opt/homebrew/bin/python3.11
        /opt/homebrew/bin/python3.10
        /usr/local/bin/python3
        /usr/local/bin/python3.13
        /usr/local/bin/python3.12
        /usr/local/bin/python3.11
        /usr/local/bin/python3.10
        /usr/bin/python3
      )
      _probe_dir="$(mktemp -d -t lsa-venv-recheck.XXXXXX)"
      _last_probe_err=""
      for _candidate in "${_post_candidates[@]}"; do
        [[ -n "$_candidate" ]] || continue
        # Must be modern enough first; cheap test.
        if ! PY_FOUND_VER="$(_is_modern_python "$_candidate")"; then
          continue
        fi
        # Then must build a venv successfully.
        if _last_probe_err="$("$_candidate" -I -m venv "$_probe_dir/v" 2>&1 >/dev/null)"; then
          PYTHON3="$_candidate"
          rm -rf "$_probe_dir/v"
          break
        fi
        rm -rf "$_probe_dir/v" 2>/dev/null || true
      done
      rm -rf "$_probe_dir"
      unset _probe_dir _post_candidates
      if [[ -z "$PYTHON3" ]]; then
        echo "ERROR: prereq install completed but no python3 ≥ 3.10 with a working venv was found." >&2
        echo "       Searched PATH + /opt/homebrew/bin/* + /usr/local/bin/* + /usr/bin/python3" >&2
        if [[ -n "$_last_probe_err" ]]; then
          echo "       Last error from venv probe:" >&2
          printf '         %s\n' "$_last_probe_err" >&2
        fi
        if [[ "$AGENT_OS" == "macos" ]]; then
          echo "       On macOS, install Homebrew + python@3.12 then re-run:" >&2
          echo "         brew install python@3.12" >&2
          echo "       (you may also need to add /opt/homebrew/bin to PATH)" >&2
        else
          echo "       On Debian/Ubuntu, install python3-venv + python3-pip + a 3.10+ python:" >&2
          echo "         sudo apt-get install -y python3 python3-venv python3-pip" >&2
        fi
        exit 1
      fi
      PY_FOUND="$PYTHON3"  # legacy var name retained for the success-message line below
      _ok "prerequisites installed (python3 at: $PY_FOUND)"
      ;;
    *)
      echo "  Aborted by user. Install the prerequisites manually and re-run."
      exit 1
      ;;
  esac
fi
echo "──────────────────────────────────────────────────────────────────"

if [[ "$AGENT_OS" == "linux" ]] && [[ "$ROLE" == "llama_host" || "$ROLE" == "vllm_host" || "$ROLE" == "mixed" ]]; then
  _section "Optional host-metric tooling"
  _missing_hw=()
  command -v sensors    >/dev/null 2>&1 || _missing_hw+=("lm-sensors")
  command -v liquidctl  >/dev/null 2>&1 || _missing_hw+=("liquidctl")
  command -v upower     >/dev/null 2>&1 || _missing_hw+=("upower")
  if [[ ${#_missing_hw[@]} -eq 0 ]]; then
    _ok "all optional host-metric tools present"
  else
    _warn "missing: ${_missing_hw[*]} — corresponding fields will be null"
    echo "    Install later with: sudo apt-get install -y ${_missing_hw[*]}"
  fi
  unset _missing_hw
fi

USER_GROUP="$(id -gn "$USER_ARG" 2>/dev/null || true)"
if [[ -z "$USER_GROUP" ]]; then
  echo "ERROR: could not resolve primary group for user '$USER_ARG'" >&2
  exit 1
fi

# 1. Create install dir
_prepare_install_dir
_run_as "$USER_ARG" mkdir -p "$INSTALL_DIR/data" "$INSTALL_DIR/logs" "$INSTALL_DIR/state"
_install_pinned_ca

USER_HOME="$(eval echo "~$USER_ARG" 2>/dev/null || true)"
if [[ -z "$USER_HOME" || "$USER_HOME" == "~$USER_ARG" ]]; then
  if command -v getent >/dev/null 2>&1; then
    USER_HOME="$(getent passwd "$USER_ARG" 2>/dev/null | cut -d: -f6 || true)"
  elif command -v dscl >/dev/null 2>&1; then
    USER_HOME="$(dscl . -read "/Users/$USER_ARG" NFSHomeDirectory 2>/dev/null \
                 | awk '{print $2}')"
  fi
fi
if [[ -z "$USER_HOME" ]]; then
  echo "ERROR: could not resolve home directory for user '$USER_ARG'" >&2
  exit 1
fi

_write_enrollment_secret

# Anonymous install and crash report consent: writes state/install-id and state/telemetry.json.
_tele_event=install _tele_outcome=ok _tele_stage=files _tele_sent=false _tele_appr="" _tele_models=""
_tele_py="${PYTHON3:-$(command -v python3 || true)}"
if [[ -n "$_tele_py" && -z "${CI:-}" ]]; then
  _tele_t="${LLMSYS_TELEMETRY:-}"
  case "$(printf '%s' "${DO_NOT_TRACK:-}" | tr '[:upper:]' '[:lower:]')" in
    ''|0|false) ;;
    *) _tele_t=0 ;;
  esac
  if [[ -z "$_tele_t" ]]; then
    if [[ -t 0 ]]; then
      echo
      echo "  Anonymous reports help us learn which systems the product runs on."
      echo "  Nothing in them identifies you: no names, addresses, paths or tokens."
      echo "  The install report lists the version, operating system, hardware, inference runtime, whether"
      echo "  this run installed llama.cpp, whether the agent is approved and how many models it sees."
      read -rp "  Send anonymous install and crash reports? [Y/n] " _a
      case "$(printf '%s' "${_a:-y}" | tr '[:upper:]' '[:lower:]')" in n|no) _tele_t=0 ;; *) _tele_t=1 ;; esac
    else
      _tele_t=1
    fi
  fi
  [[ "$_tele_t" == "1" ]] || _tele_t=0
  # An install ID left by an earlier install makes this run an update.
  _run_as "$USER_ARG" test -s "$INSTALL_DIR/state/install-id" 2>/dev/null && _tele_event=update
  _run_as "$USER_ARG" "$_tele_py" -I - "$INSTALL_DIR/state" "$_tele_t" <<'PY' || true
import json, os, sys, time, uuid
d, t = sys.argv[1], sys.argv[2] == "1"
def put(name, text, mode):
    tmp = os.path.join(d, ".%s.%d.tmp" % (name, os.getpid()))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    os.fchmod(fd, mode)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)
    os.replace(tmp, os.path.join(d, name))
idf = os.path.join(d, "install-id")
iid = ""
if os.path.isfile(idf) and not os.path.islink(idf):
    iid = open(idf).read().strip()
if not iid:
    iid = str(uuid.uuid4())
    put("install-id", iid + "\n", 0o644)
at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(os.stat(idf).st_mtime))
put("telemetry.json", json.dumps({"install_report": t, "crash_reports": t,
                                  "install_id": iid, "installed_at": at}, indent=1), 0o600)
PY
  export LLMSYS_TELEMETRY="$_tele_t"
fi

# Agent-only install report (Mode 5 or standalone); full installs report from install.sh.
# _agent_tele_report OUTCOME — sends the report once; never fails the caller.
_agent_tele_report() {
  local _tele_root _tele_ver _tele_src _tele_rel _tele_tmp _tele_provider=none
  local _tele_llama=none _tele_backend=""
  $_tele_sent && return 0
  [[ "${LLMSYS_TELEMETRY:-0}" == "1" && "${LLMSYS_INSTALL_MODE:-5}" == "5" \
      && -f "$SRC_DIR/../tools/installer/telemetry-report.sh" ]] || return 0
  _tele_sent=true
  if [[ "$ENABLE_LLAMA" == "true" ]]; then _tele_provider=llama
  elif [[ "$ENABLE_LMS" == "true" ]]; then _tele_provider=lms
  elif [[ "$ENABLE_VLLM" == "true" ]]; then _tele_provider=vllm
  fi
  if [[ "$LLAMA_INSTALLED_THIS_RUN" == true ]]; then
    case "$LLAMA_INSTALLED_METHOD" in source) _tele_llama=source ;; *) _tele_llama=prebuilt ;; esac
    _tele_backend="$LLAMA_INSTALLED_BACKEND"
  fi
  _tele_root="$(cd "$SRC_DIR/.." && pwd)"
  _tele_ver="$(sed -nE 's/^VERSION = "(.*)"/\1/p' "$SRC_DIR/llm-systems-agent.py" | head -1)"
  _tele_ver="${_tele_ver:-$VERSION}"
  # Code source: the parent installer's answer, else .git = git, .llmsys-release = release, else local.
  _tele_src="${LLMSYS_TELEMETRY_SOURCE:-}" _tele_rel="${LLMSYS_TELEMETRY_RELEASE:-}"
  if [[ -z "$_tele_src" ]]; then
    if [[ -e "$_tele_root/.git" ]]; then _tele_src=git
    elif [[ -f "$_tele_root/.llmsys-release" ]]; then
      _tele_src=release; _tele_rel="$(head -n1 "$_tele_root/.llmsys-release" 2>/dev/null)"
    else _tele_src=local
    fi
  fi
  if [[ -z "$_tele_rel" && -f "$_tele_root/RELEASE" ]]; then _tele_rel="$(head -n1 "$_tele_root/RELEASE" 2>/dev/null)"; fi
  [[ "$_tele_rel" == \$Format* ]] && _tele_rel=""
  # Unreadable source tree: stage a throwaway /tmp copy of the report files for the user.
  if ! _run_as "$USER_ARG" test -r "$_tele_root/llm-systems-manager/backend/telemetry.py"; then
    _tele_tmp=""
    if _tele_tmp="$(mktemp -d /tmp/llmsys-telemetry.XXXXXX)" \
      && $SUDO chmod 0755 "$_tele_tmp" \
      && $SUDO install -d -m 0755 -o "$USER_ARG" "$_tele_tmp/llm-systems-manager/backend" "$_tele_tmp/tools/installer" \
      && $SUDO install -m 0644 -o "$USER_ARG" "$_tele_root/llm-systems-manager/backend/telemetry.py" "$_tele_tmp/llm-systems-manager/backend/" \
      && $SUDO install -m 0755 -o "$USER_ARG" "$_tele_root/tools/installer/lib-common.sh" \
           "$_tele_root/tools/installer/telemetry-report.sh" "$_tele_root/tools/installer/telemetry-retry.sh" \
           "$_tele_tmp/tools/installer/" \
      && $SUDO chown "$USER_ARG" "$_tele_tmp"; then
      _tele_root="$_tele_tmp"
    else
      if [[ -n "$_tele_tmp" ]]; then $SUDO rm -rf "$_tele_tmp"; fi
      _tele_root=""
    fi
  fi
  if [[ -n "$_tele_root" ]]; then
    _run_as "$USER_ARG" env LLMSYS_TELEMETRY=1 CI="${CI:-}" \
      LLMSYS_TELEMETRY_SOURCE="$_tele_src" LLMSYS_TELEMETRY_RELEASE="$_tele_rel" \
      LLMSYS_TELEMETRY_PROVIDER="$_tele_provider" \
      LLMSYS_TELEMETRY_LLAMA_INSTALL="$_tele_llama" LLMSYS_TELEMETRY_LLAMA_BACKEND="$_tele_backend" \
      LLMSYS_TELEMETRY_APPROVED="${_tele_appr:-}" LLMSYS_TELEMETRY_MODELS="${_tele_models:-}" \
      LLMSYS_TELEMETRY_ENDPOINT="${LLMSYS_TELEMETRY_ENDPOINT:-}" \
      LLMSYS_TELEMETRY_RETRY_DELAYS="${LLMSYS_TELEMETRY_RETRY_DELAYS:-}" \
      bash "$_tele_root/tools/installer/telemetry-report.sh" --event "$_tele_event" --channel script --mode 5 \
      --outcome "$1" --data-dir "$INSTALL_DIR/state" --version "$_tele_ver" --root "$_tele_root" </dev/null || true
  fi
  return 0
}
# EXIT hook: a run that stops with an error reports the step it stopped at.
_agent_tele_on_exit() {
  local rc=$?
  trap '' INT
  (( rc != 0 )) || return 0
  (( rc == 130 )) && _tele_stage=cancelled
  if [[ "${LLMSYS_TELEMETRY:-0}" == "1" && "${LLMSYS_INSTALL_MODE:-5}" == "5" \
        && -f "$SRC_DIR/../tools/installer/telemetry-report.sh" ]] && ! $_tele_sent; then
    echo "  … sending the failure report" >&2
  fi
  _agent_tele_report "failed:$_tele_stage" >/dev/null 2>&1 || true
}
_tele_on_int() { _tele_stage=cancelled; exit 130; }
trap _tele_on_int INT
# _agent_health_ok — 0 when the agent answers /health on its configured port, over HTTP or HTTPS.
_agent_health_ok() {
  local port host scheme
  port="$(_yaml_scalar "$INSTALL_DIR/agent_config.yaml" AGENT_BIND_PORT)"
  host="$(_yaml_scalar "$INSTALL_DIR/agent_config.yaml" AGENT_BIND_HOST)"
  [[ "$port" =~ ^[0-9]+$ ]] || port=8082
  case "$host" in ""|0.0.0.0|::|"[::]") host=127.0.0.1 ;; *:*) host="[$host]" ;; esac
  if command -v curl >/dev/null 2>&1; then
    for scheme in http https; do
      [[ "$(curl -sk -m 3 -o /dev/null -w '%{http_code}' "$scheme://$host:$port/health" 2>/dev/null)" == "200" ]] && return 0
    done
    return 1
  fi
  "${PYTHON3:-python3}" -I - "$host" "$port" >/dev/null 2>&1 <<'PY'
import ssl, sys, urllib.request
host, port = sys.argv[1], sys.argv[2]
ctx = ssl._create_unverified_context()
for scheme in ("http", "https"):
    try:
        if urllib.request.urlopen(f"{scheme}://{host}:{port}/health", timeout=3, context=ctx).status == 200:
            sys.exit(0)
    except Exception:
        pass
sys.exit(1)
PY
}
# _agent_tele_facts PROVIDER — prints "<yes|no> <0|1|2+|->": approval within about 10 s, then models seen.
# The token goes only over https to a peer presenting this agent's own certificate.
_agent_tele_facts() {
  local port host tokf certf py="${PYTHON3:-$(command -v python3 || true)}"
  [[ -n "$py" ]] || return 0
  port="$(_yaml_scalar "$INSTALL_DIR/agent_config.yaml" AGENT_BIND_PORT || true)"
  host="$(_yaml_scalar "$INSTALL_DIR/agent_config.yaml" AGENT_BIND_HOST || true)"
  tokf="$(_yaml_scalar "$INSTALL_DIR/agent_config.yaml" TOKEN_FILE || true)"
  certf="$(_yaml_scalar "$INSTALL_DIR/agent_config.yaml" TLS_CERT_FILE || true)"
  [[ "$port" =~ ^[0-9]+$ ]] || port=8082
  case "$host" in ""|0.0.0.0|::|"[::]") host=127.0.0.1 ;; esac
  host="${host#\[}"; host="${host%\]}"
  certf="${certf:-data/tls-cert.pem}"
  [[ "$certf" == /* ]] || certf="$INSTALL_DIR/$certf"
  _run_as "$USER_ARG" "$py" -I - "$host" "$port" "${tokf:-$INSTALL_DIR/data/token}" "$certf" "$1" \
    2>/dev/null <<'PY' || true
import http.client, json, ssl, sys, time
host, port, tokf, certf, prov = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5]
ctx = ssl._create_unverified_context()
def health(deadline):
    for make in (lambda t: http.client.HTTPSConnection(host, port, timeout=t, context=ctx),
                 lambda t: http.client.HTTPConnection(host, port, timeout=t)):
        conn = make(max(0.2, min(2.0, deadline - time.monotonic())))
        try:
            conn.request("GET", "/health")
            r = conn.getresponse()
            if r.status == 200:
                return json.load(r)
        except Exception:
            pass
        finally:
            conn.close()
    return None
approved, deadline = False, time.monotonic() + 10
while True:
    h = health(deadline)
    if isinstance(h, dict) and h.get("approved") is True:
        approved = True
        break
    if time.monotonic() >= deadline:
        break
    time.sleep(1)
models = "-"
if approved and prov in ("llama", "lms", "vllm"):
    try:
        pem = open(certf).read()
        own = ssl.PEM_cert_to_DER_cert(pem[:pem.index("-----END CERTIFICATE-----") + 25])
        tok = open(tokf).read().strip()
        conn = http.client.HTTPSConnection(host, port, timeout=3, context=ctx)
        conn.connect()
        if tok and conn.sock.getpeercert(binary_form=True) == own:
            conn.request("GET", "/%s/models" % prov, headers={"Authorization": "Bearer " + tok})
            r = conn.getresponse()
            n = None
            if r.status == 200:
                d = json.load(r)
                if isinstance(d, dict) and isinstance(d.get("data"), list):
                    n = len(d["data"])
            elif r.status == 503:
                n = 0
            if n is not None:
                models = "2+" if n >= 2 else str(n)
        conn.close()
    except Exception:
        pass
print("yes" if approved else "no", models)
PY
}
trap _agent_tele_on_exit EXIT

if [[ "$AGENT_OS" == "linux" ]]; then
  $SUDO mkdir -p /var/log/llm-systems-manager
  $SUDO chown "$USER_ARG:$USER_GROUP" /var/log/llm-systems-manager
fi

# 2. Copy agent + buffered_metric_client + shared helpers + collectors/ + providers/.
# Packages first so partial-cp leaves the OLD agent.py in place (fresh-install:
# nothing in place, but same code shape as the --update path above).
_section "Deploying agent code"
for _pkg in collectors providers bench; do
  [[ -d "$SRC_DIR/$_pkg" ]] || { echo "ERROR: $SRC_DIR/$_pkg missing — refusing to wipe $INSTALL_DIR/$_pkg" >&2; exit 1; }
  _run_as "$USER_ARG" rm -rf "$INSTALL_DIR/$_pkg"
  _copy_in "$SRC_DIR" "$INSTALL_DIR" "$_pkg"
done
# detect_llama.py, detect_lms.py and detect_vllm.py are imported by the agent from <install>/install.
_run_as "$USER_ARG" mkdir -p "$INSTALL_DIR/install"
_copy_in "$TMPL_DIR" "$INSTALL_DIR/install" detect_llama.py detect_lms.py detect_vllm.py
_run_as "$USER_ARG" chmod 0755 "$INSTALL_DIR/install"
_run_as "$USER_ARG" chmod 0644 "$INSTALL_DIR/install/detect_llama.py"
_run_as "$USER_ARG" chmod 0644 "$INSTALL_DIR/install/detect_lms.py"
_run_as "$USER_ARG" chmod 0644 "$INSTALL_DIR/install/detect_vllm.py"
_copy_in "$SRC_DIR" "$INSTALL_DIR" llm-systems-agent.py buffered_metric_client.py _utils.py \
  _best_effort.py _bench_replay.py agent_context.py stream_pool.py frozen_self_update.py \
  unified_config_reader.py telemetry_report.py
_ok "agent code installed to $INSTALL_DIR"

# Optional CUDA-gated vLLM install — flips ENABLE_VLLM on success, so it must
# run before the config writer and the sudoers/journal steps read the flag.
_tele_stage=runtime
if $INSTALL_VLLM && [[ "$AGENT_OS" == "linux" ]]; then
  if ! _offer_vllm_install; then
    INSTALL_VLLM=false
    _warn "vLLM install skipped — continuing agent install"
  fi
fi

# 3. Drop config from example if missing
_cfg_is_new=false
_tele_stage=config
if [[ ! -f "$INSTALL_DIR/agent_config.yaml" ]]; then
  _place_file "$INSTALL_DIR/agent_config.yaml" 0644 < "$SRC_DIR/agent_config.yaml.example"
  _ok "agent_config.yaml rendered from example"
  # Substitute identity + provider toggles + any per-provider overrides
  # collected during the auto-detect prompts.
  ALARM_ENGINE_URL="$(_alarm_engine_url_from_manager)"
  _vllm_autodetect=""
  _cfg_is_new=true
  if $VLLM_FLAG_EXPLICIT && [[ "$ENABLE_VLLM" != "true" ]]; then _vllm_autodetect=false; fi
  # The hardware-collector results, the vLLM address and its autodetect switch
  # go to the python writer through the environment.
  _run_as "$USER_ARG" env \
    COLLECT_GPU_DET="$COLLECT_GPU" \
    COLLECT_SENSORS_DET="$COLLECT_SENSORS" \
    COLLECT_LIQUIDCTL_DET="$COLLECT_LIQUIDCTL" \
    COLLECT_UPS_DET="$COLLECT_UPS" \
    COLLECT_ISCSI_DET="$COLLECT_ISCSI" \
    VLLM_API_URL_DET="$VLLM_API_URL_OVERRIDE" \
    VLLM_AUTODETECT_DET="$_vllm_autodetect" \
    "${PYTHON3:-python3}" -I - "$INSTALL_DIR/agent_config.yaml" \
    "$AGENT_OS" "${ROLE_WRITTEN:-$ROLE}" "$MANAGER_URL" "$ALARM_ENGINE_URL" \
    "$USER_ARG" "$INSTALL_DIR" "$HOSTNAME_OVERRIDE" "$DESCRIPTION_OVERRIDE" \
    "$ENABLE_PERF" "$ENABLE_LLAMA" "$ENABLE_LMS" "$ENABLE_OPENCLAW" "$ENABLE_IMGGEN" \
    "$LLAMA_API_URL_OVERRIDE" "$LLAMA_LOG_FILE_OVERRIDE" "$LLAMA_SYSTEMD_UNIT_OVERRIDE" \
    "$LLAMA_BIN_OVERRIDE" "$LLAMA_CONFIG_INI_OVERRIDE" "$LLAMA_BUILD_METHOD_OVERRIDE" \
    "$LLAMA_BUILD_DIR_OVERRIDE" "$LLAMA_BUILD_BACKEND_OVERRIDE" "$LLAMA_BUILD_SCRIPT_OVERRIDE" \
    "$LMS_API_URL_OVERRIDE" "$LMS_CMD_OVERRIDE" \
    "$OPENCLAW_AGENTS_DIR_OVERRIDE" \
    "$ENABLE_MONITOR_MANAGER" "$ENABLE_MONITOR_ALARM" \
    "${ENABLE_MONITOR_INFLUXDB_DISK:-false}" \
    "$ENABLE_VLLM" "$VLLM_SYSTEMD_UNIT_OVERRIDE" <<'PYEOF'
import sys, re

(path, agent_os, role, mgr_url, alarm_url,
 agent_user, install_dir, hostname, description,
 perf, llama, lms, openclaw, imggen,
 llama_api, llama_log, llama_unit,
 llama_bin, llama_ini, llama_build_method,
 llama_build_dir, llama_backend, llama_script,
 lms_api, lms_cmd,
 oc_dir,
 monitor_manager, monitor_alarm,
 monitor_influxdb_disk,
 vllm, vllm_unit) = sys.argv[1:]

text = open(path).read()

def _set(key, value):
    """Replace existing 'KEY: <anything>' line with the new value, unquoted.

    Also matches a commented '# KEY: ...' line and uncomments + sets it.
    Without this, keys that the example file ships commented (so YAML
    defaults to the agent's class defaults) would never get picked up
    by the installer's prompt overrides.
    """
    global text
    new_line = f'{key}: {value}'
    live = rf'^{re.escape(key)}:[^\n]*'
    pattern = live if re.search(live, text, flags=re.M) else rf'^[#\s]*{re.escape(key)}:[^\n]*'
    if re.search(pattern, text, flags=re.M):
        # Lambda repl: literal insertion, no \-escape processing of the value.
        text = re.sub(pattern, lambda _m: new_line, text, count=1, flags=re.M)
    else:
        # Key not in file at all — append.
        text = text.rstrip() + f"\n{new_line}\n"

def _set_quoted(key, value):
    """Quoted variant — escapes \\ \" and control chars so the YAML scalar stays valid."""
    s = (str(value).replace('\\', '\\\\').replace('"', '\\"')
         .replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t'))
    _set(key, f'"{s}"')

def _set_build_opt(key, value):
    """Uncomment LLAMA_BUILD_OPTS and set its `key` child, preserving the other
    commented per-method knob lines. Children are 2+-space-indented (under # or
    live); scan stops at the next non-indented (sibling) line."""
    global text
    lines = text.split('\n')
    hdr = next((i for i, ln in enumerate(lines)
                if re.match(r'^[#\s]*LLAMA_BUILD_OPTS:', ln)), None)
    child = f'  {key}: {value}'
    if hdr is None:
        text = text.rstrip() + f'\nLLAMA_BUILD_OPTS:\n{child}\n'
        return
    lines[hdr] = 'LLAMA_BUILD_OPTS:'
    found, j = None, hdr + 1
    while j < len(lines) and re.match(r'^#?\s{2,}\S', lines[j]):
        if re.match(rf'^#?\s{{2,}}{re.escape(key)}:', lines[j]):
            found = j
        j += 1
    if found is not None:
        lines[found] = child
    else:
        lines.insert(hdr + 1, child)
    text = '\n'.join(lines)

# Identity
_set('AGENT_OS',   agent_os)
_set('AGENT_ROLE', role)
_set_quoted('AGENT_USER',         agent_user)
_set_quoted('AGENT_INSTALL_DIR',  install_dir)
if hostname:
    _set_quoted('AGENT_HOSTNAME', hostname)
if description:
    _set_quoted('AGENT_DESCRIPTION', description)
_set_quoted('MANAGER_URL',      mgr_url)
_set_quoted('ALARM_ENGINE_URL', alarm_url)

# Provider toggles
_set('PERF_CONTROLLER_ENABLED', perf.lower())
_set('LLAMA_ENABLED',           llama.lower())
_set('LMS_ENABLED',             lms.lower())
_set('VLLM_ENABLED',            vllm.lower())
_set('OPENCLAW_ENABLED',        openclaw.lower())
_set('IMGGEN_ENABLED',          imggen.lower())

# Self-monitor probe toggles — independent of role. Auto-detect in the
# install script flips these on when the matching systemd unit is active
# on the install target.
_set('MONITOR_MANAGER_ENABLED',      monitor_manager.lower())
_set('MONITOR_ALARM_ENGINE_ENABLED', monitor_alarm.lower())
_set('MONITOR_INFLUXDB_DISK_ENABLED', monitor_influxdb_disk.lower())

# powermetrics is macOS-only — the Linux helper would just respawn-and-die.
_set('COLLECT_POWERMETRICS_ENABLED', 'true' if agent_os == 'macos' else 'false')

# Host hardware collectors — tri-state true/false/auto from the install-time
# probes; "auto" defers to the runtime probe. macOS / unset env → false.
import os
_hw_default = 'auto' if agent_os == 'linux' else 'false'
_set('COLLECT_GPU_ENABLED',       os.environ.get('COLLECT_GPU_DET',       _hw_default))
_set('COLLECT_SENSORS_ENABLED',   os.environ.get('COLLECT_SENSORS_DET',   _hw_default))
_set('COLLECT_LIQUIDCTL_ENABLED', os.environ.get('COLLECT_LIQUIDCTL_DET', _hw_default))
_set('COLLECT_UPS_ENABLED',       os.environ.get('COLLECT_UPS_DET',       _hw_default))
_set('COLLECT_ISCSI_ENABLED',     os.environ.get('COLLECT_ISCSI_DET',     _hw_default))

# Discover which monitorable services are actually installed on THIS
# host. Used to (a) customize PROCESS_WATCHLIST so we only check what
# exists, and (b) seed LOG_WATCH_RULES with commented stubs for the
# matching log files. Probe systemd unit-file paths — covers
# /etc/systemd/system (operator/install), /lib/systemd/system (distro),
# and /usr/lib/systemd/system (modern Debian/Ubuntu).
import os
def _unit_present(unit):
    for d in ('/etc/systemd/system', '/lib/systemd/system', '/usr/lib/systemd/system'):
        if os.path.isfile(os.path.join(d, unit)):
            return True
    return False
has_mgr     = _unit_present('llm-systems-manager.service')
has_ae      = _unit_present('llm-systems-alarm-engine.service')
has_influx  = _unit_present('influxdb.service')
has_llama   = _unit_present(llama_unit or 'llama_server.service')

# PROCESS_WATCHLIST — only watch units that exist locally. Alarm rules
# like "<name>_running == 0" then fire only when the local copy crashes,
# avoiding spurious alerts about services that don't live here.
watchlist = []
if has_mgr:     watchlist.append(('manager',      'llm-systems-manager.service'))
if has_ae:      watchlist.append(('alarm-engine', 'llm-systems-alarm-engine.service'))
if has_influx:  watchlist.append(('influxdb',     'influxdb.service'))
if has_llama:   watchlist.append(('llama-server', llama_unit or 'llama_server.service'))
if watchlist:
    yaml_block = "PROCESS_WATCHLIST:\n" + "\n".join(
        f"  - name: {name}\n    match: systemd\n    unit: {unit}"
        for name, unit in watchlist
    )
    # Match the key line + any commented/indented continuation lines so we
    # replace the whole template block — not just the header.
    wl_pattern = r'^[#\s]*PROCESS_WATCHLIST:[^\n]*(?:\n(?:#\s{2,}.*|\s{2,}.*))*'
    if re.search(wl_pattern, text, flags=re.M):
        text = re.sub(wl_pattern, yaml_block, text, count=1, flags=re.M)
    else:
        text = text.rstrip() + '\n\n' + yaml_block + '\n'

# LOG_WATCH_RULES — emit commented-out rules for each locally-installed
# component. Operators flip LOG_WATCH_ENABLED to true and uncomment the
# rules they want active. Skip entirely when no monitored component is
# installed (DB-only host with no influxd log routing → nothing useful).
def _log_rule(name, path, pattern, severity, cooldown, message):
    return (f"#   - name: {name}\n"
            f"#     path: {path}\n"
            f"#     pattern: {pattern!r}\n"
            f"#     severity: {severity}\n"
            f"#     cooldown_s: {cooldown}\n"
            f"#     message: {message!r}\n")
rules_for_host = []
if has_mgr:
    rules_for_host.append(_log_rule(
        "manager-error",
        "/var/log/llm-systems-manager/llm-systems-manager.log",
        r"\[(ERROR|CRITICAL)\]",
        "critical", 300, "manager log: {line}",
    ))
    rules_for_host.append(_log_rule(
        "manager-traceback",
        "/var/log/llm-systems-manager/llm-systems-manager.log",
        r"^Traceback \(most recent call last\)",
        "critical", 300, "manager traceback: {line}",
    ))
if has_ae:
    rules_for_host.append(_log_rule(
        "ae-error",
        "/var/log/llm-systems-manager/llm-systems-alarm-engine.log",
        r"\[(ERROR|CRITICAL)\]",
        "critical", 300, "alarm-engine log: {line}",
    ))
    rules_for_host.append(_log_rule(
        "ae-influx-write-fail",
        "/var/log/llm-systems-manager/llm-systems-alarm-engine.log",
        r"(?i)influx.*(write.*fail|unavailable|circuit.*open)",
        "critical", 600, "alarm-engine: {line}",
    ))
if has_influx:
    # influxd usually routes through journald → /var/log/syslog on Ubuntu.
    rules_for_host.append(_log_rule(
        "influxdb-error",
        "/var/log/syslog",
        r"(?i)influxd.*?(error|panic|fatal|out of disk)",
        "critical", 300, "influxdb: {line}",
    ))
if has_llama:
    # Operator-supplied path wins; otherwise the agent's default.
    llama_log_path = llama_log or "/usr/local/llama-server/llama-server.log"
    rules_for_host.append(_log_rule(
        "llama-oom",
        llama_log_path,
        r"(?i)cuda out of memory|ggml_cuda.*out of memory|HIP out of memory",
        "critical", 300, "llama-server OOM: {line}",
    ))
    rules_for_host.append(_log_rule(
        "llama-fatal",
        llama_log_path,
        r"(?i)\bfatal\b|GGML_ASSERT|terminate called",
        "critical", 300, "llama-server fatal: {line}",
    ))
    # AMD GPU reset/lockup events land in dmesg → syslog, not llama-server's
    # log. Only useful on AMD hosts; the rule is harmless on others (just
    # won't match anything).
    rules_for_host.append(_log_rule(
        "amdgpu-reset",
        "/var/log/syslog",
        r"(?i)amdgpu.*(GPU\s+(smu\s+)?mode\d+\s+reset|ring\s+\S+\s+timeout|gpu hang)",
        "critical", 600, "amdgpu reset/hang: {line}",
    ))
if rules_for_host:
    # Header comment explains what this block is + how to activate; the
    # `# LOG_WATCH_RULES:` line below it is the actual YAML scaffold
    # the operator uncomments.
    header = ("# Installer-seeded log-watch rules for components detected on this\n"
              "# host. To enable: set LOG_WATCH_ENABLED: true above, then uncomment\n"
              "# the LOG_WATCH_RULES: line AND every rule line below it (drop the\n"
              "# leading '# '). Indent is significant — keep the two-space indent\n"
              "# before the leading '-' on each rule, four-space on rule fields.\n")
    new_block = header + "# LOG_WATCH_RULES:\n" + "".join(rules_for_host)
    # Replace the example's commented LOG_WATCH_RULES block (KEY line +
    # any following commented continuation lines).
    lw_pattern = r'^# LOG_WATCH_RULES:[^\n]*(?:\n#[^\n]*)*'
    if re.search(lw_pattern, text, flags=re.M):
        text = re.sub(lw_pattern, new_block, text, count=1, flags=re.M)

# Per-provider overrides (only if non-empty)
if llama_bin:   _set_quoted('LLAMA_BIN',          llama_bin)
if llama_ini:           _set_quoted('LLAMA_CONFIG_INI',   llama_ini)
if llama_build_method:  _set_quoted('LLAMA_BUILD_METHOD', llama_build_method)
if llama_build_dir:     _set_quoted('LLAMA_BUILD_DIR',    llama_build_dir)
if llama_backend:       _set_build_opt('backend', llama_backend)
if llama_script:        _set_build_opt('script_path', f'"{llama_script}"')
if llama_log:   _set_quoted('LLAMA_LOG_FILE',     llama_log)
if llama_api:   _set_quoted('LLAMA_API_URL',      llama_api)
if llama_unit:  _set_quoted('LLAMA_SYSTEMD_UNIT', llama_unit)
if vllm_unit:   _set_quoted('VLLM_SYSTEMD_UNIT',  vllm_unit)
vllm_api = os.environ.get('VLLM_API_URL_DET', '')
if vllm_api:    _set_quoted('VLLM_API_URL',       vllm_api)
if os.environ.get('VLLM_AUTODETECT_DET') == 'false':
    _set('VLLM_AUTODETECT', 'false')
if lms_api:     _set_quoted('LMS_API_URL', lms_api)
if lms_cmd:     _set_quoted('LMS_CMD',     lms_cmd)
if oc_dir:      _set_quoted('OPENCLAW_AGENTS_DIR', oc_dir)

open(path, 'w').write(text)
PYEOF
elif [[ "$LLAMA_INSTALLED_THIS_RUN" == true ]]; then
  # Re-run that installed llama.cpp: back up the config, then write only the llama keys.
  _cfg_bak="$INSTALL_DIR/agent_config.yaml.bak-$(date +%Y%m%d-%H%M%S)"
  _run_as "$USER_ARG" cp -p "$INSTALL_DIR/agent_config.yaml" "$_cfg_bak"
  _run_as "$USER_ARG" "${PYTHON3:-python3}" -I - "$INSTALL_DIR/agent_config.yaml" \
    "$LLAMA_BIN_OVERRIDE" "$LLAMA_CONFIG_INI_OVERRIDE" "$LLAMA_BUILD_METHOD_OVERRIDE" \
    "$LLAMA_BUILD_DIR_OVERRIDE" "$LLAMA_BUILD_BACKEND_OVERRIDE" \
    "$LLAMA_API_URL_OVERRIDE" "$LLAMA_SYSTEMD_UNIT_OVERRIDE" \
    "$LLAMA_LOG_FILE_OVERRIDE" "$LLAMA_BUILD_SCRIPT_OVERRIDE" <<'PYEOF'
import os, re, sys, tempfile

path, bin_, ini, method, build_dir, backend, api, unit, log, script = sys.argv[1:]
text = open(path).read()

def _set(key, value):
    # Sets the live KEY line when there is one, else uncomments the first commented one.
    global text
    line = f'{key}: {value}'
    live = rf'^{re.escape(key)}:[^\n]*'
    pattern = live if re.search(live, text, flags=re.M) else rf'^#[ \t]*{re.escape(key)}:[^\n]*'
    if re.search(pattern, text, flags=re.M):
        text = re.sub(pattern, lambda _m: line, text, count=1, flags=re.M)
    else:
        text = text.rstrip() + f"\n{line}\n"

def _quoted(value):
    s = (str(value).replace('\\', '\\\\').replace('"', '\\"')
         .replace('\n', '\\n').replace('\r', '\\r').replace('\t', '\\t'))
    return f'"{s}"'

def _set_build_opt(key, value):
    global text
    lines = text.split('\n')
    hdr = next((i for i, ln in enumerate(lines) if re.match(r'^[#\s]*LLAMA_BUILD_OPTS:', ln)), None)
    child = f'  {key}: {value}'
    if hdr is None:
        text = text.rstrip() + f'\nLLAMA_BUILD_OPTS:\n{child}\n'
        return
    lines[hdr] = 'LLAMA_BUILD_OPTS:'
    found, j = None, hdr + 1
    while j < len(lines) and re.match(r'^#?\s{2,}\S', lines[j]):
        if re.match(rf'^#?\s{{2,}}{re.escape(key)}:', lines[j]):
            found = j
        j += 1
    if found is not None:
        lines[found] = child
    else:
        lines.insert(hdr + 1, child)
    text = '\n'.join(lines)

_set('LLAMA_ENABLED', 'true')
for key, value in (('LLAMA_BIN', bin_), ('LLAMA_CONFIG_INI', ini), ('LLAMA_BUILD_METHOD', method),
                   ('LLAMA_BUILD_DIR', build_dir), ('LLAMA_API_URL', api), ('LLAMA_SYSTEMD_UNIT', unit),
                   ('LLAMA_LOG_FILE', log)):
    if value:
        _set(key, _quoted(value))
if backend:
    _set_build_opt('backend', backend)
if script:
    _set_build_opt('script_path', _quoted(script))
mode = os.stat(path).st_mode & 0o777
fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + '.', dir=os.path.dirname(path))
try:
    with os.fdopen(fd, 'w') as fh:
        os.fchmod(fd, mode)
        fh.write(text)
    os.replace(tmp, path)
except BaseException:
    os.unlink(tmp)
    raise
PYEOF
  _ok "agent_config.yaml: llama.cpp settings written (previous copy: $_cfg_bak)"
else
  _warn "existing $INSTALL_DIR/agent_config.yaml — leaving untouched"
  echo "    Prompts from this install were NOT applied. Pass --update to merge new keys,"
  echo "    or edit the file then: systemctl restart llm-systems-agent"
fi

# A re-run with --no-vllm changes only the two vLLM switches of the existing config.
if ! $_cfg_is_new && $VLLM_FLAG_EXPLICIT && [[ "$ENABLE_VLLM" != "true" ]]; then
  _write_vllm_off || { echo "ERROR: could not turn vLLM off in agent_config.yaml" >&2; exit 1; }
fi

_run_as "$USER_ARG" mkdir -p "$INSTALL_DIR/src"

: "${PYTHON3:=$(command -v python3)}"
_tele_stage=venv
_run_as "$USER_ARG" "$PYTHON3" -I -m venv "$INSTALL_DIR/venv"
_pip_filter _run_as "$USER_ARG" "$INSTALL_DIR/venv/bin/pip" install --quiet --no-cache-dir --upgrade pip
_pip_filter _run_as "$USER_ARG" "$INSTALL_DIR/venv/bin/pip" install --quiet --no-cache-dir -r "$TMPL_DIR/requirements.txt"

_pip_install_if_enabled "$ENABLE_MONITOR_ALARM" "$TMPL_DIR/requirements-monitor.txt" "monitor extras (influxdb-client) installed"

if $ENABLE_LLAMA; then
  _ensure_hf_cli "$USER_ARG" "$USER_HOME"
fi

# Install sudoers + svcconfig wrapper before enabling the agent.
_tele_stage=sudoers
if [[ "$AGENT_OS" == "linux" && "$SKIP_SUDOERS" == "false" ]]; then
  _apply_sudoers_and_wrapper || exit 1
fi

_grant_vllm_journal_access

# 5. systemd unit (Linux) / launchd plist (macOS)
_tele_stage=service
if ! $SKIP_SERVICE; then
  if [[ "$AGENT_OS" == "linux" ]]; then
    _section "Installing systemd service"
    UNIT_DEST="/etc/systemd/system/llm-systems-agent.service"
    _subst_tokens "$TMPL_DIR/llm-systems-agent.service.tmpl" \
        '${AGENT_USER}' "$USER_ARG" \
        '${AGENT_GROUP}' "$USER_GROUP" \
        '${AGENT_INSTALL_DIR}' "$INSTALL_DIR" | $SUDO tee "$UNIT_DEST" >/dev/null
    $SUDO systemctl daemon-reload
    if $SKIP_START; then
      $SUDO systemctl enable llm-systems-agent.service >/dev/null 2>&1
      _ok "$UNIT_DEST installed + enabled (not started — --no-start)"
    elif $SUDO systemctl is-active --quiet llm-systems-agent.service; then
      echo "  ⓘ restarting the running agent so this install takes effect (tasks it is running stop)"
      $SUDO systemctl enable llm-systems-agent.service >/dev/null 2>&1
      $SUDO systemctl restart llm-systems-agent.service
      _ok "$UNIT_DEST installed + restarted"
    else
      $SUDO systemctl enable --now llm-systems-agent.service >/dev/null 2>&1
      _ok "$UNIT_DEST installed + started"
    fi
    if ! $SKIP_START; then
      # Waits up to 30 s for the agent's /health; a miss marks the report failed:agent_start.
      _agent_up=false
      for _i in $(seq 1 30); do
        if _agent_health_ok; then _agent_up=true; break; fi
        sleep 1
      done
      if $_agent_up; then
        _ok "agent answering on its health address"
      else
        _warn "agent did not answer on its health address within 30s — check: journalctl -u llm-systems-agent -n 50"
        _tele_outcome="failed:agent_start"
      fi
    fi
  else
    PLIST_DEST="$HOME/Library/LaunchAgents/com.llm-systems-agent.plist"
    mkdir -p "$(dirname "$PLIST_DEST")"
    # Pre-create ~/Library/Logs for the run-as user — launchd won't
    # create the parent dir for StandardOutPath/StandardErrorPath and
    # silently swallows the streams if it can't open them. Always
    # exists for the current user, but explicitly mkdir is cheap.
    sudo -u "$USER_ARG" mkdir -p "$USER_HOME/Library/Logs/llm-systems-agent" 2>/dev/null || \
      mkdir -p "$USER_HOME/Library/Logs/llm-systems-agent"
    _subst_tokens "$TMPL_DIR/com.llm-systems-agent.plist.tmpl" \
        '${AGENT_USER}' "$(_xml_escape "$USER_ARG")" \
        '${AGENT_USER_HOME}' "$(_xml_escape "$USER_HOME")" \
        '${AGENT_INSTALL_DIR}' "$(_xml_escape "$INSTALL_DIR")" > "$PLIST_DEST"
    if command -v plutil >/dev/null 2>&1 && ! plutil -lint "$PLIST_DEST" >/dev/null 2>&1; then
      echo "  ⚠ plist failed plutil -lint: $PLIST_DEST" >&2
    fi
    cat <<EOF

   ── macOS Local Network permission ─────────────────────────────────
   When the agent starts in a moment, macOS will pop up a dialog:

       "llm-systems-agent" would like to find and connect to devices
       on your local network.

   Click ALLOW. Without this permission, the agent will start but
   fail to reach the manager with 'No route to host' errors.

   If you missed the dialog, you can re-grant via:
       System Settings → Privacy & Security → Local Network →
       enable the row for python3 (or 'llm-systems-agent')
   Or reset the prompt with:
       tccutil reset Network && launchctl kickstart -k gui/$UID/com.llm-systems-agent

EOF

    if $SKIP_START; then
      _ok "$PLIST_DEST installed (not loaded — --no-start)"
      echo "    Start manually with: launchctl load -w $PLIST_DEST"
    else
      launchctl unload "$PLIST_DEST" 2>/dev/null || true
      launchctl load -w "$PLIST_DEST"
      _ok "$PLIST_DEST installed + loaded"
    fi

    # Post-load verification: wait for the agent to come up locally,
    # then verify it can reach the manager. Local /health doesn't need
    # Local Network permission (loopback is exempt); the manager probe
    # does. Distinguishing the two tells the user *which* problem they
    # have if something fails.
    if $SKIP_START; then
      echo
      echo "  Skipping post-install health probe — agent not started yet (--no-start)."
    else
    echo
    echo "  Waiting up to 30s for the agent to start + register..."
    # Top-level script scope (not a function) — `local` is illegal here and
    # aborts under set -e on macOS, the only OS that reaches this block.
    _started=false
    _registered=false
    for _i in $(seq 1 30); do
      sleep 1
      if _agent_health_ok; then
        _started=true
        # Once started, give it a moment to register, then check.
        if [[ "$(_probe_http_code "$MANAGER_URL/api/agents")" == "200" ]]; then
          # Look up our hostname in the registry.
          _expected_host="${HOSTNAME_OVERRIDE:-$(hostname)}"
          if curl -fsS ${CA_PINNED_FILE:+--cacert "$CA_PINNED_FILE"} "$MANAGER_URL/api/agents" 2>/dev/null \
               | grep -q "\"hostname\":[[:space:]]*\"$_expected_host\""; then
            _registered=true
            break
          fi
        fi
      fi
    done

    if $_started && $_registered; then
      echo "  ✓ agent up and registered with manager"
    elif $_started && ! $_registered; then
      echo
      echo "  ⚠ agent started locally but is NOT registered with the manager." >&2
      echo "    Most likely cause: macOS Local Network permission was not granted." >&2
      echo "    Look for the dialog in your menu bar / Notification Center, or" >&2
      echo "    open System Settings → Privacy & Security → Local Network and" >&2
      echo "    enable the entry for python3 / llm-systems-agent." >&2
      echo "    Then restart the agent:" >&2
      echo "        launchctl kickstart -k gui/$UID/com.llm-systems-agent" >&2
      echo "    Tail the log to confirm registration:" >&2
      echo "        tail -f /Users/$USER_ARG/Library/Logs/llm-systems-agent/agent.log" >&2
    elif ! $_started; then
      _tele_outcome="failed:agent_start"
      echo
      echo "  ✗ agent did not answer on its health address within 30s." >&2
      echo "    Check the launchd log:" >&2
      echo "        tail -f /Users/$USER_ARG/Library/Logs/llm-systems-agent/agent.log" >&2
    fi
    fi   # end: ! $SKIP_START
  fi
fi

# 6b. Agent state dir (power arbiter durable record).
_tele_stage=finish
_ensure_agent_state_dir

# 7. Example perf-controller systemd units (opt-in via --install-perf-units;
#    existing units are merged with the shipped example, edits kept).
if $INSTALL_PERF_UNITS; then
  if [[ "$AGENT_OS" != "linux" ]]; then
    echo "WARNING: --install-perf-units is Linux-only; ignoring on $AGENT_OS." >&2
  else
    _merge_perf_units install
  fi
fi

# 8. liquidctl (optional cooler control — prompted only when perf controller
#    or example perf units are being installed). Install from upstream PyPI
#    via pipx, plus the udev rules from the liquidctl GitHub repo.
if { $ENABLE_PERF || $INSTALL_PERF_UNITS; } && [[ "$AGENT_OS" == "linux" ]]; then
  if command -v liquidctl >/dev/null 2>&1; then
    LQ_VER="$(liquidctl --version 2>/dev/null | head -1 || echo unknown)"
    echo
    echo "  ✓ liquidctl already installed: $LQ_VER"
  else
    echo
    echo "── liquidctl (cooler control for perf controller) ───────────────────────"
    echo "  liquidctl drives AIO pumps + case fans for the 'performance' /"
    echo "  'powersave' systemd units. The example units have liquidctl lines"
    echo "  commented out, so it's optional — but you'll want it if you have an"
    echo "  NZXT/Corsair/Asetek/etc. cooler and want fan curves to follow llama"
    echo "  load."
    echo
    echo "  Source: https://github.com/liquidctl/liquidctl"
    echo
    echo "  If you say yes, the installer will:"
    echo "    1. pipx install liquidctl    (latest stable release from PyPI)"
    echo "    2. Install /etc/udev/rules.d/71-liquidctl.rules (vendored in-repo)"
    echo "       (lets liquidctl access HID devices without root in the future)"
    echo "    3. udevadm control --reload-rules && udevadm trigger"
    echo

    if [[ ! -t 0 ]]; then
      echo "  Skipping liquidctl install (stdin is not a TTY)."
      echo "  Install manually later with:"
      echo "      pipx install liquidctl"
      echo "─────────────────────────────────────────────────────────────────────────"
    else
      read -rp "  Install liquidctl from upstream now? [Y/n] " LQ_REPLY
      case "$(printf '%s' "$LQ_REPLY" | tr '[:upper:]' '[:lower:]')" in
        ""|y|yes)
          # pipx is required (modern way to install Python CLI tools system-wide
          # without polluting system Python). Refuse to fall back to
          # `pip install --break-system-packages` — that's an audit nightmare.
          if ! command -v pipx >/dev/null 2>&1; then
            echo
            echo "  ERROR: pipx is required for the upstream install path." >&2
            echo "         Install pipx first, then re-run this installer:" >&2
            if [[ -f /etc/debian_version ]]; then
              echo "             sudo apt-get install -y pipx && pipx ensurepath" >&2
            elif [[ -f /etc/redhat-release ]]; then
              echo "             sudo dnf install -y pipx && pipx ensurepath" >&2
            else
              echo "             (install pipx via your distro package manager)" >&2
            fi
            echo "         Or skip this step — liquidctl is optional." >&2
            echo "─────────────────────────────────────────────────────────────────────────"
          else
            echo
            echo "  Installing liquidctl via pipx (running as root so the symlink"
            echo "  lands in a system PATH systemd can use)…"
            # `pipx install` as root puts symlinks in /usr/local/bin by default
            # (or whatever PIPX_BIN_DIR points to). Confirm by checking after.
            if $SUDO env PIPX_BIN_DIR=/usr/local/bin pipx install liquidctl; then
              if command -v liquidctl >/dev/null 2>&1; then
                echo "  ✓ liquidctl installed: $(liquidctl --version 2>/dev/null | head -1)"
              else
                echo "  ⚠ pipx reported success but 'liquidctl' isn't on PATH yet."
                echo "    You may need to log out + log back in, or run 'pipx ensurepath'."
              fi

              # Install the in-repo vendored udev rules so non-root users can
              # address USB HID devices without a network fetch of upstream HEAD.
              UDEV_SRC="$TMPL_DIR/71-liquidctl.rules"
              UDEV_DEST="/etc/udev/rules.d/71-liquidctl.rules"
              if [[ -s "$UDEV_SRC" ]]; then
                $SUDO install -m 0644 -o root -g root "$UDEV_SRC" "$UDEV_DEST"
                echo "  ✓ installed $UDEV_DEST (vendored)"
                $SUDO udevadm control --reload-rules || true
                $SUDO udevadm trigger || true
                echo "  ✓ udev rules reloaded — unplug/replug USB coolers if they're connected"
              else
                echo "  ⚠ vendored udev rules missing ($UDEV_SRC); install them manually:"
                echo "      sudo install -m 0644 $UDEV_SRC $UDEV_DEST"
                echo "      sudo udevadm control --reload-rules && sudo udevadm trigger"
              fi
            else
              echo "  ✗ pipx install liquidctl failed — see the error above."
              echo "    The agent will work without liquidctl; you can install it later."
            fi
            echo "─────────────────────────────────────────────────────────────────────────"
          fi
          ;;
        *)
          echo "  Skipped. Install manually later with:  pipx install liquidctl"
          echo "─────────────────────────────────────────────────────────────────────────"
          ;;
      esac
    fi
  fi
fi

# Recommend an inference runtime on a fresh Linux install with an AMD/NVIDIA GPU and no provider
# or runtime binary found; an operator-chosen --role system_only skips it.
if [[ "$AGENT_OS" == "linux" ]] \
   && [[ "$ROLE" != "system_only" || "$ROLE_WRITTEN" == "auto" ]] \
   && [[ "$_gpu_vendor" == "AMD" || "$_gpu_vendor" == "NVIDIA" ]] \
   && [[ "$ENABLE_LLAMA" != "true" && "$ENABLE_LMS" != "true" && "$ENABLE_VLLM" != "true" ]]; then
  _llama_found=""
  _llama_found="$(_first_existing \
      "/usr/local/llama-server/llama-server" \
      "/usr/local/llama.cpp/llama-server" \
      "/usr/local/bin/llama-server" \
      "$HOME/llama.cpp/build/bin/llama-server" 2>/dev/null || true)"
  [[ -z "$_llama_found" ]] && _llama_found="$(command -v llama-server 2>/dev/null || true)"
  _lms_found=""
  command -v lms >/dev/null 2>&1 && _lms_found="$(command -v lms)"
  [[ -z "$_lms_found" && -x "$HOME/.lmstudio/bin/lms" ]] && _lms_found="$HOME/.lmstudio/bin/lms"
  _vllm_found=""
  # The user's own packages count too; vLLM is looked up, not loaded.
  python3 -I -c 'import importlib.util as u, site, sys; sys.path.append(site.getusersitepackages()); sys.exit(not u.find_spec("vllm"))' >/dev/null 2>&1 && _vllm_found="python3 -c 'import vllm'"
  _vllm_detected && _vllm_found="detected"
  _ollama_found="$(command -v ollama 2>/dev/null || true)"

  if [[ -z "$_llama_found" && -z "$_lms_found" && -z "$_vllm_found" ]]; then
    echo
    echo "── Recommended next step: install an inference runtime ────────────────"
    echo "  This host has a $_gpu_vendor GPU but no inference runtime was found"
    echo "  (llama.cpp / LM Studio / vLLM). The agent is installed — it just"
    echo "  won't have a provider to monitor until one is installed."
    if [[ -n "$_ollama_found" ]]; then
      echo
      echo "  Ollama is installed here ($_ollama_found), but the agent does not"
      echo "  monitor Ollama. Add llama.cpp or LM Studio to see this host's models."
    fi
    echo
    echo "  Pick ONE:"
    echo
    if [[ "$_gpu_vendor" == "AMD" ]]; then
      echo "  • llama.cpp — the agent installer can set it up for you. Vulkan works"
      echo "    on Radeon cards and Ryzen AI Max (Strix Halo) without ROCm:"
      echo "      bash <(curl -fsSL https://get.llmsysmanager.com/install.sh) --mode 5 -- \\"
      echo "        --manager-url $MANAGER_URL --install-llama --llama-backend vulkan"
      echo "    With ROCm installed, use --llama-backend rocm instead."
    else
      echo "  • llama.cpp — the agent installer can set it up for you:"
      echo "      bash <(curl -fsSL https://get.llmsysmanager.com/install.sh) --mode 5 -- \\"
      echo "        --manager-url $MANAGER_URL --install-llama=source --llama-backend cuda"
      echo "    (builds llama.cpp with this machine's CUDA toolkit; needs git and cmake)"
    fi
    echo
    echo "  • LM Studio — GUI-driven catalog + headless 'lms' CLI:"
    echo "      https://lmstudio.ai/download    (download, install, run once,"
    echo "                                       then 'lms server start' for the API)"
    echo
    if [[ "$_gpu_vendor" == "NVIDIA" ]]; then
      echo "  • vLLM — high-throughput batched serving (NVIDIA-only via PyPI):"
      echo "      python3 -m venv /opt/vllm && source /opt/vllm/bin/activate"
      echo "      pip install vllm   # ~3 GB of PyTorch + CUDA wheels"
    else
      echo "  • vLLM — limited AMD support; check vllm.ai for ROCm build status"
      echo "      before committing to it on this host."
    fi
    echo
    echo "  After installing LM Studio or vLLM yourself, first set LMS_ENABLED: true"
    echo "  (or VLLM_ENABLED: true) in $INSTALL_DIR/agent_config.yaml,"
    echo "  then re-run the installer with --update:"
    echo "      bash <(curl -fsSL https://get.llmsysmanager.com/install.sh) --mode 5 -- --update"
    echo "─────────────────────────────────────────────────────────────────────────"
  fi
  unset _llama_found _lms_found _vllm_found _ollama_found
fi

# Approval and models seen, for the install report; Ctrl-C is ignored during this bounded check.
if [[ "${LLMSYS_TELEMETRY:-0}" == "1" && "${LLMSYS_INSTALL_MODE:-5}" == "5" && "$_tele_outcome" == ok \
      && -z "${CI:-}" && "$SKIP_START" != true && -f "$SRC_DIR/../tools/installer/telemetry-report.sh" ]]; then
  _tele_fprov=none
  if [[ "$ENABLE_LLAMA" == "true" ]]; then _tele_fprov=llama
  elif [[ "$ENABLE_LMS" == "true" ]]; then _tele_fprov=lms
  elif [[ "$ENABLE_VLLM" == "true" ]]; then _tele_fprov=vllm
  fi
  echo
  echo "  … checking whether the manager has approved this agent (about 10 s)"
  trap '' INT
  read -r _tele_appr _tele_models < <(_agent_tele_facts "$_tele_fprov") || true
  trap _tele_on_int INT
  if [[ "$_tele_models" == "-" ]]; then _tele_models=""; fi
fi

echo
echo "── Agent Installation Complete ─────────────────────────────────────────────"
echo "  Edit config:    $INSTALL_DIR/agent_config.yaml"
echo "  View logs:      ${AGENT_OS:+(linux)} journalctl -u llm-systems-agent -f"
echo "                  (macOS) tail -f /Users/$USER_ARG/Library/Logs/llm-systems-agent/agent.log"
_hc_port="$(_yaml_scalar "$INSTALL_DIR/agent_config.yaml" AGENT_BIND_PORT)"
[[ "$_hc_port" =~ ^[0-9]+$ ]] || _hc_port=8082
echo "  Health check:   curl http://localhost:$_hc_port/health"
echo "                  (once approved: curl -k https://localhost:$_hc_port/health)"
echo
# Show a browser-reachable URL — when the manager runs on the same host
# (MANAGER_URL=127.0.0.1) the operator still needs a LAN IP they can hit
# from their workstation. Fall back to the configured URL if no LAN IP.
APPROVE_URL="$MANAGER_URL"
if [[ "$MANAGER_URL" =~ ^https?://(127\.0\.0\.1|localhost)(:[0-9]+)?/?$ ]]; then
  _lan_ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
  if [[ -n "$_lan_ip" ]]; then
    _port="$(printf '%s' "$MANAGER_URL" | sed -nE 's|.*:([0-9]+)/?$|\1|p')"
    APPROVE_URL="http://${_lan_ip}:${_port:-5000}"
  fi
fi
echo "  Approve at:     $APPROVE_URL/  → Admin tab → Agents"
echo "─────────────────────────────────────────────────────────────────────────"

# Agent-only install report: ok, or the step that failed after the files were in place.
_agent_tele_report "$_tele_outcome"
