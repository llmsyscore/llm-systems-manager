#!/usr/bin/env bash
# =============================================================================
# tools/installer/uninstall.sh — self-contained, auto-detecting uninstaller.
#
# Safe to drop onto any host (manager, agent, mixed; Linux or macOS) and run
# standalone with no repo checkout. Scans systemd, launchd, and the file
# system for traces left by the installer, presents what it found, and
# removes only what the operator confirms.
#
# Invocation:
#   sudo bash uninstall.sh
#   (or via the bootstrap: sudo bash install.sh --uninstall)
# =============================================================================
set -euo pipefail

# When fetched into /tmp by the bootstrap, self-delete on exit so the
# host is left exactly as the operator confirmed — no stray helper file.
# A repo-resident copy (e.g. /opt/.../tools/installer/uninstall.sh) is
# preserved.
_SELF="${BASH_SOURCE[0]:-$0}"
case "$_SELF" in
  /tmp/llm-systems-uninstall.*.sh) trap 'rm -f "$_SELF"' EXIT ;;
esac

# ── Colored markers (no lib-common dependency — this script stands alone) ──
if [[ -t 1 ]]; then
  _GRN=$'\033[32m'; _YLW=$'\033[33m'; _RED=$'\033[31m'; _BLU=$'\033[34m'; _RST=$'\033[0m'
else
  _GRN=""; _YLW=""; _RED=""; _BLU=""; _RST=""
fi
ok()     { printf '%s[ OK ]%s  %s\n' "$_GRN" "$_RST" "$*"; }
log()    { printf '%s[INFO]%s  %s\n' "$_BLU" "$_RST" "$*"; }
warn()   { printf '%s[WARN]%s  %s\n' "$_YLW" "$_RST" "$*" >&2; }
err()    { printf '%s[ERR ]%s  %s\n' "$_RED" "$_RST" "$*" >&2; }
die()    { err "$*"; exit 1; }
banner() { printf '\n%s── %s ───────────────────────────────────────────────%s\n' "$_BLU" "$1" "$_RST"; }

confirm() {
  if [[ ! -t 0 ]]; then return 1; fi
  local prompt="$1" ans
  read -rp "  $prompt [y/N] " ans
  case "$(printf '%s' "$ans" | tr '[:upper:]' '[:lower:]')" in
    y|yes) return 0 ;;
    *)     return 1 ;;
  esac
}

# Inline copy of lib-common.sh's native-package guard (#416) — this script
# stands alone; keep the two in sync.
_native_package_installed() {
  if command -v dpkg-query >/dev/null 2>&1; then
    dpkg-query -W -f='${db:Status-Status}' "$1" 2>/dev/null \
      | grep -qE '^(installed|unpacked|half-configured|half-installed)$' && return 0
  fi
  if command -v rpm >/dev/null 2>&1; then
    rpm -q "$1" >/dev/null 2>&1 && return 0
  fi
  return 1
}

_guard_native_packages() {
  [[ "${LLMSYS_IGNORE_NATIVE_PACKAGE:-0}" == "1" ]] && return 0
  local pkg found=()
  for pkg in llm-systems-manager llm-systems-agent; do
    _native_package_installed "$pkg" && found+=("$pkg")
  done
  (( ${#found[@]} )) || return 0
  err "refusing: ${found[*]} installed as native package(s) on this host."
  err "This uninstaller would delete package-owned files behind the package"
  err "manager's back (#416). Remove with:  apt purge ${found[*]}"
  err "                             or:  dnf remove ${found[*]}"
  err "(set LLMSYS_IGNORE_NATIVE_PACKAGE=1 to override)"
  exit 2
}

# True only for system-range UIDs (never 0): Linux uses UID_MIN from
# /etc/login.defs (default 1000); macOS human accounts start at 501.
_service_account_uid_ok() {
  local user="$1" uid uid_min
  uid="$(id -u "$user" 2>/dev/null)" || return 1
  [[ "$uid" =~ ^[0-9]+$ ]] || return 1
  if [[ "$OS" == "linux" ]]; then
    uid_min="$(awk '$1=="UID_MIN"{print $2; exit}' /etc/login.defs 2>/dev/null)"
    [[ "$uid_min" =~ ^[0-9]+$ ]] || uid_min=1000
  else
    uid_min=501
  fi
  (( uid > 0 && uid < uid_min ))
}

# Single guarded path for deleting the runtime account — refuses anything
# that isn't a system-range UID, and names the account in the prompt.
_offer_delete_run_user() {
  local user="$1" uid
  uid="$(id -u "$user" 2>/dev/null || echo '?')"
  banner "Runtime user $user"
  if ! _service_account_uid_ok "$user"; then
    warn "detected runtime user '$user' (uid $uid) is NOT in the system-account UID range."
    warn "It may be a real login account (detection follows the unit file's User= and"
    warn "install-dir ownership). Refusing to delete it — remove it manually if intended."
    return 0
  fi
  warn "If '$user' owns files outside the install dirs, they are left behind without an owner."
  warn "Programs still running as '$user' are stopped first."
  if confirm "Delete user '$user' (uid $uid) and its home directory?"; then
    if [[ "$OS" == "linux" ]]; then
      local try out=""
      # Second try only after stopping the programs still running as the user.
      for try in 1 2; do
        out="$($SUDO userdel -r "$user" 2>&1)" || true
        id "$user" >/dev/null 2>&1 || break
        if (( try == 2 )) || ! $SUDO pkill -u "$user" 2>/dev/null; then break; fi
        sleep 2
        $SUDO pkill -KILL -u "$user" 2>/dev/null || true
        sleep 1
        log "stopped the programs still running as '$user'"
      done
      if id "$user" >/dev/null 2>&1; then
        if [[ -n "$out" ]]; then printf '%s\n' "$out" >&2; fi
        warn "userdel failed; remove the user by hand: sudo userdel --remove $user"
      else
        ok "user '$user' removed"
      fi
    else
      if $SUDO dscl . -delete "/Users/$user" 2>/dev/null; then ok "user '$user' removed"; else warn "dscl delete failed"; fi
    fi
  fi
  return 0
}

# ── OS + privilege detection ───────────────────────────────────────────────
case "$(uname -s)" in
  Linux)  OS=linux ;;
  Darwin) OS=macos ;;
  *) die "Unsupported OS: $(uname -s)" ;;
esac
SUDO=""; [[ $EUID -ne 0 ]] && SUDO="sudo"
ok "OS detected: $OS"
_guard_native_packages

# ── Detect the deployed run-as user ────────────────────────────────────────
# Honor `install.sh --user foo` deployments — without this, uninstall would
# only prompt to remove the literal `llmsys` account and silently leave a
# custom service account behind. Detect from the manager unit first, AE unit
# second, install dir ownership third; fall back to `llmsys` so legacy hosts
# still work.
RUN_USER="llmsys"
for _unit in /etc/systemd/system/llm-systems-manager.service \
             /etc/systemd/system/llm-systems-alarm-engine.service \
             /etc/systemd/system/llm-systems-agent.service; do
  if [[ -f "$_unit" ]]; then
    _u="$(awk -F= '/^User=/{print $2; exit}' "$_unit" 2>/dev/null || true)"
    if [[ -n "$_u" ]]; then RUN_USER="$_u"; break; fi
  fi
done
if [[ "$RUN_USER" == "llmsys" && -d /opt/llm-systems-manager ]]; then
  _u="$(stat -c %U /opt/llm-systems-manager 2>/dev/null || stat -f %Su /opt/llm-systems-manager 2>/dev/null || true)"
  [[ -n "$_u" ]] && RUN_USER="$_u"
fi
unset _unit _u

# ── Detection: walk every place the installer touches and record what's here.
# Each list is filled with absolute paths or unit names; the removal phase
# below iterates these. An empty host produces empty lists and bails early.
# ----------------------------------------------------------------------------
FOUND_UNITS=()       # systemd unit names (Linux)
FOUND_LAUNCHD=()     # launchd plist paths (macOS)
FOUND_DIRS=()        # install dirs to remove
FOUND_FILES=()       # sudoers fragments + similar single files
FOUND_CACHES=()      # /tmp clones, /var/log dirs, ~/Library/Logs dirs
INFLUX_INSTALLED=false

if [[ "$OS" == "linux" ]]; then
  if command -v systemctl >/dev/null 2>&1; then
    while IFS= read -r unit; do
      [[ -n "$unit" ]] && FOUND_UNITS+=("$unit")
    done < <(systemctl list-unit-files --no-legend 2>/dev/null \
             | awk '{print $1}' \
             | grep -E '^llm-systems-(manager|alarm-engine|agent)\.service$' || true)
  fi
  # InfluxDB detection also keys on the data dir and the installed package.
  if { command -v systemctl >/dev/null 2>&1 \
       && systemctl list-unit-files --no-legend 2>/dev/null \
          | awk '{print $1}' | grep -qx "influxdb.service"; } \
     || [[ -e /var/lib/influxdb ]] \
     || { command -v dpkg-query >/dev/null 2>&1 && dpkg-query -W -f='${db:Status-Status}\n' influxdb2 2>/dev/null | grep -qx installed; } \
     || rpm -q influxdb2 >/dev/null 2>&1; then
    INFLUX_INSTALLED=true
  fi
  # The rules folder can be readable by root only.
  for f in /etc/sudoers.d/llm-systems-{agent,manager}; do
    if [[ -f "$f" ]] || { [[ -d "${f%/*}" && ! -x "${f%/*}" ]] && $SUDO test -f "$f"; }; then FOUND_FILES+=("$f"); fi
  done
  # The agent's root helpers, only when they carry the installer's marker line.
  for f in /usr/local/sbin/llm-{,vllm-}svcconfig-apply{,.llmsys-old}; do
    [[ -f "$f" && ! -L "$f" ]] && grep -q '^# Managed by llm-systems-agent installer' "$f" 2>/dev/null \
      && FOUND_FILES+=("$f")
  done
  [[ -d /var/log/llm-systems-manager ]]       && FOUND_CACHES+=("/var/log/llm-systems-manager")
fi

if [[ "$OS" == "macos" ]]; then
  # System-wide LaunchDaemon (rare for this project; agent installs as user agent)
  [[ -f /Library/LaunchDaemons/com.llm-systems-agent.plist ]] \
    && FOUND_LAUNCHD+=("/Library/LaunchDaemons/com.llm-systems-agent.plist")
  # Per-user LaunchAgent — scan every human-owned home directory. UniqueIDs
  # under 500 are system accounts on macOS; humans start at 501.
  while IFS= read -r user; do
    [[ -z "$user" ]] && continue
    home="$(dscl . -read "/Users/$user" NFSHomeDirectory 2>/dev/null | awk '{print $2}')"
    [[ -z "$home" ]] && continue
    plist="$home/Library/LaunchAgents/com.llm-systems-agent.plist"
    [[ -f "$plist" ]] && FOUND_LAUNCHD+=("$plist")
    [[ -d "$home/Library/Logs/llm-systems-agent" ]] \
      && FOUND_CACHES+=("$home/Library/Logs/llm-systems-agent")
  done < <(dscl . -list /Users UniqueID 2>/dev/null | awk '$2>=500{print $1}')
fi

# Install dirs — both the manager and the agent locations the installer uses.
for d in /opt/llm-systems-manager /opt/llm-systems-agent; do
  [[ -d "$d" ]] && FOUND_DIRS+=("$d")
done

# launchd plists may point to a non-default install dir; mine the file for it.
for plist in "${FOUND_LAUNCHD[@]:-}"; do
  [[ -z "${plist:-}" ]] && continue
  wd="$(awk '/<key>WorkingDirectory<\/key>/{getline; gsub(/.*<string>|<\/string>.*/,""); print; exit}' \
        "$plist" 2>/dev/null || true)"
  [[ -n "$wd" && -d "$wd" ]] && FOUND_DIRS+=("$wd")
done

# Cached repo clone the bootstrap leaves at /tmp on every host.
[[ -d /tmp/llm-systems-manager-install ]] && FOUND_CACHES+=("/tmp/llm-systems-manager-install")

# Dedupe FOUND_DIRS without using mapfile (macOS bash 3.2 doesn't have it).
if (( ${#FOUND_DIRS[@]} > 0 )); then
  _seen=""; _uniq=()
  for d in "${FOUND_DIRS[@]}"; do
    case "$_seen" in *"|$d|"*) ;; *) _uniq+=("$d"); _seen="$_seen|$d|" ;; esac
  done
  FOUND_DIRS=("${_uniq[@]}")
  unset _seen _uniq
fi

# ── Nothing to do? bail clean. ─────────────────────────────────────────────
_total=$(( ${#FOUND_UNITS[@]} + ${#FOUND_LAUNCHD[@]} \
        + ${#FOUND_DIRS[@]}  + ${#FOUND_FILES[@]}  + ${#FOUND_CACHES[@]} ))
if (( _total == 0 )) && ! $INFLUX_INSTALLED; then
  if id "$RUN_USER" >/dev/null 2>&1; then
    log "no installer artifacts found, but user '$RUN_USER' still exists"
    _offer_delete_run_user "$RUN_USER"
  else
    ok "nothing to uninstall — host is clean"
  fi
  exit 0
fi

# ── Summary ────────────────────────────────────────────────────────────────
banner "Detected installation"
for x in "${FOUND_UNITS[@]:-}";   do [[ -n "$x" ]] && log "systemd unit:   $x"; done
for x in "${FOUND_LAUNCHD[@]:-}"; do [[ -n "$x" ]] && log "launchd plist:  $x"; done
for x in "${FOUND_DIRS[@]:-}";    do [[ -n "$x" ]] && log "install dir:    $x"; done
for x in "${FOUND_FILES[@]:-}";   do [[ -n "$x" ]] && log "config file:    $x"; done
for x in "${FOUND_CACHES[@]:-}";  do [[ -n "$x" ]] && log "cache / log:    $x"; done
$INFLUX_INSTALLED                                 && log "influxdb.service installed (separate confirmation)"

echo
if ! confirm "Proceed with uninstall? (each step asks individually)"; then
  ok "aborted; nothing removed"
  exit 0
fi

# ── Stop + remove services ─────────────────────────────────────────────────
if (( ${#FOUND_UNITS[@]} > 0 )); then
  banner "Stopping services"
  for unit in "${FOUND_UNITS[@]}"; do
    log "stopping $unit"
    $SUDO systemctl stop "$unit"   2>/dev/null || true
    $SUDO systemctl disable "$unit" 2>/dev/null || true
    for path in "/etc/systemd/system/$unit" "/lib/systemd/system/$unit"; do
      if $SUDO test -f "$path"; then
        $SUDO rm -f "$path"
        ok "removed $path"
      fi
    done
  done
  $SUDO systemctl daemon-reload 2>/dev/null || true
fi

# ── Unload + remove launchd plists ─────────────────────────────────────────
for plist in "${FOUND_LAUNCHD[@]:-}"; do
  [[ -z "$plist" ]] && continue
  banner "Removing launchd plist"
  # User plist → unload as user; system plist → unload via sudo.
  case "$plist" in
    /Library/*)
      $SUDO launchctl unload "$plist" 2>/dev/null || true
      $SUDO rm -f "$plist"
      ;;
    *)
      launchctl unload "$plist" 2>/dev/null || true
      rm -f "$plist" 2>/dev/null || $SUDO rm -f "$plist"
      ;;
  esac
  ok "removed $plist"
done

# ── Sudoers + other single files ───────────────────────────────────────────
for f in "${FOUND_FILES[@]:-}"; do
  [[ -z "$f" ]] && continue
  if confirm "Remove $f ?"; then
    $SUDO rm -f "$f"
    ok "removed $f"
  fi
done

# ── Install dirs ───────────────────────────────────────────────────────────
for d in "${FOUND_DIRS[@]:-}"; do
  [[ -z "$d" ]] && continue
  banner "Install tree at $d"
  warn "Contains config, venvs, data, layout, internal-CA certs."
  if confirm "Delete $d ?"; then
    $SUDO rm -rf "$d"
    ok "removed $d"
  fi
done

# ── Caches + logs ──────────────────────────────────────────────────────────
for c in "${FOUND_CACHES[@]:-}"; do
  [[ -z "$c" ]] && continue
  if confirm "Delete $c ?"; then
    rm -rf "$c" 2>/dev/null || $SUDO rm -rf "$c"
    ok "removed $c"
  fi
done

# ── Runtime user (auto-detected) ───────────────────────────────────────────
if id "$RUN_USER" >/dev/null 2>&1; then
  _offer_delete_run_user "$RUN_USER"
fi

# ── InfluxDB (Linux only — manager host) ───────────────────────────────────
_PKG=apt; command -v apt-get >/dev/null 2>&1 || _PKG=dnf
# Wait for another apt/dpkg process instead of failing at once.
_APT_LOCK=(-o "DPkg::Lock::Timeout=${LLMSYS_APT_LOCK_TIMEOUT:-300}")
if $INFLUX_INSTALLED; then
  banner "InfluxDB"
  warn "Removing InfluxDB deletes the metrics database. Backups happen via 'influx backup'."
  if confirm "Stop + remove influxdb2 + influxdb2-cli ($_PKG)?"; then
    $SUDO systemctl stop influxdb.service    2>/dev/null || true
    $SUDO systemctl disable influxdb.service 2>/dev/null || true
    if [[ "$_PKG" == "dnf" ]]; then
      $SUDO dnf remove -y influxdb2 influxdb2-cli \
        || { warn "dnf remove failed (see dnf's message above)"
             warn "remove by hand:  sudo dnf remove influxdb2 influxdb2-cli"; }
    else
      # apt's own errors stay visible so the operator sees why a purge failed.
      if command -v fuser >/dev/null 2>&1 \
          && $SUDO fuser /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/lib/apt/lists/lock >/dev/null 2>&1; then
        log "waiting for another package manager to finish (up to ${LLMSYS_APT_LOCK_TIMEOUT:-300}s)…"
      fi
      if ! _out="$($SUDO apt-get "${_APT_LOCK[@]}" purge -y influxdb2 influxdb2-cli 2>&1)"; then
        _st="$(dpkg-query -W -f='${db:Status-Status}' influxdb2 2>/dev/null || true)"
        # half-*/config-files = influxdb2's own postrm failed (exits 1 once the
        # unit is gone): neutralize it, take over its cleanup, purge again.
        if [[ "$_st" == half-* || "$_st" == "config-files" ]] \
            && $SUDO test -f /var/lib/dpkg/info/influxdb2.postrm; then
          printf '#!/bin/sh\nexit 0\n' | $SUDO tee /var/lib/dpkg/info/influxdb2.postrm >/dev/null
          $SUDO rm -f /etc/default/influxdb
          $SUDO dpkg --purge influxdb2 2>/dev/null || true
        else
          printf '%s\n' "$_out" | tail -n 8 >&2
        fi
        # The packages dpkg still lists, purged by name.
        _left=()
        for _pkg in influxdb2 influxdb2-cli; do
          _st="$(dpkg-query -W -f='${db:Status-Status}' "$_pkg" 2>/dev/null || true)"
          [[ -n "$_st" && "$_st" != "not-installed" ]] && _left+=("$_pkg")
        done
        if (( ${#_left[@]} > 0 )); then
          $SUDO apt-get "${_APT_LOCK[@]}" purge -y "${_left[@]}" \
            || { warn "apt purge failed (see apt's message above)"
                 warn "remove by hand:  sudo apt-get purge influxdb2 influxdb2-cli"; }
        fi
      fi
    fi
    _influx_resid=""
    for _pkg in influxdb2 influxdb2-cli; do
      if [[ "$_PKG" == "dnf" ]]; then
        rpm -q "$_pkg" >/dev/null 2>&1 && _influx_resid+="$_pkg=installed "
      else
        _st="$(dpkg-query -W -f='${db:Status-Status}' "$_pkg" 2>/dev/null || true)"
        [[ -n "$_st" && "$_st" != "not-installed" ]] && _influx_resid+="$_pkg=$_st "
      fi
    done
    if [[ -n "$_influx_resid" && "$_PKG" == "dnf" ]]; then
      warn "residual rpm state: ${_influx_resid% } — run: dnf remove influxdb2 influxdb2-cli"
    elif [[ -n "$_influx_resid" ]]; then
      warn "residual dpkg state: ${_influx_resid% } — run: dpkg --purge influxdb2 influxdb2-cli"
    elif [[ "$_PKG" == "dnf" ]]; then
      ok "influxdb2 + influxdb2-cli removed (rpm state clean)"
    else
      ok "influxdb2 + influxdb2-cli purged (dpkg state clean)"
    fi
    # Memory protection written by install-influxdb.sh / update.sh (#1073, #1074).
    $SUDO rm -f /etc/systemd/system/influxdb.service.d/llm-systems-manager.conf
    $SUDO rmdir /etc/systemd/system/influxdb.service.d 2>/dev/null || true
    if $SUDO test -f /etc/default/influxdb2; then
      _envtmp="$(mktemp)"
      $SUDO cat /etc/default/influxdb2 | awk '
        $0 == "# === llm-systems-manager memory (managed) ===" { skip=1; next }
        $0 == "# === END llm-systems-manager memory ===" { skip=0; next }
        !skip' > "$_envtmp"
      if grep -q '[^[:space:]]' "$_envtmp"; then
        $SUDO install -o root -g root -m 0644 "$_envtmp" /etc/default/influxdb2
      else
        $SUDO rm -f /etc/default/influxdb2
      fi
      rm -f "$_envtmp"
    fi
    $SUDO systemctl daemon-reload 2>/dev/null || true
    ok "removed influxdb memory protection (OOM drop-in, GOMEMLIMIT block)"
    if confirm "Also delete /var/lib/influxdb (all bucket data)?"; then
      $SUDO rm -rf /var/lib/influxdb /etc/influxdb
      ok "removed /var/lib/influxdb /etc/influxdb"
    fi
    if [[ "$_PKG" == "dnf" ]]; then
      if confirm "Remove InfluxData rpm repo file?"; then
        $SUDO rm -f /etc/yum.repos.d/influxdata.repo
        ok "InfluxData rpm repo file removed"
      fi
    elif confirm "Remove InfluxData apt source and GPG key?"; then
      $SUDO rm -f /etc/apt/sources.list.d/influxdata.list /etc/apt/keyrings/influxdata-archive.gpg
      $SUDO apt-get "${_APT_LOCK[@]}" update -qq 2>/dev/null || true
      ok "InfluxData apt source removed"
    fi
    if confirm "Remove cached operator/admin tokens in /root?"; then
      $SUDO rm -f /root/.influxdb-operator-token /root/.influxdb-admin-pass
      ok "removed cached tokens"
    fi
  fi
fi

banner "Done"
ok "Uninstall complete. Anything you opted to keep is still on disk."
