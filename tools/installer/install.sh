#!/usr/bin/env bash
# =============================================================================
# install.sh — universal LLM Systems Manager installer
#
# This is the curl-target entry point for setting up any of the six
# deployment shapes from a fresh box, plus update / uninstall / quit. Source
# comes from the latest GitHub Release tarball, SHA-256-verified before any
# file is installed (pin a version with --ref vX.Y.Z); --source git installs
# from a public HTTPS git clone of main instead — no authentication needed.
# --source local installs the already-extracted tree this script lives in
# (offline / air-gapped path — no GitHub access needed).
#
# Quick start:
#   bash <(curl -fsSL https://get.llmsysmanager.com/install.sh)
#   # or non-interactively:
#   curl -fsSL https://get.llmsysmanager.com/install.sh \
#     | bash -s -- --mode 1
#
# Modes:
#   1) Full system        — manager + alarm engine + agent + InfluxDB
#   2) Manager + alarm    — assumes InfluxDB already runs somewhere
#   3) Manager only
#   4) Alarm engine only
#   5) Agent only         — delegates to agent/install/install.sh
#   6) InfluxDB only      — provisions InfluxDB + scoped tokens, nothing else
#   7) Update             — maps to --update (detect + diff + sync + restart)
#   8) Uninstall          — maps to --uninstall
#   9) Quit               — exit with no changes
#
# Uninstall:
#   sudo bash install.sh --uninstall
#     Stops services, removes unit files, deletes the install tree,
#     prompts before deleting the runtime user and InfluxDB itself.
# =============================================================================
set -euo pipefail

# Capture the original argv before any parsing — the self-update
# trampoline re-execs the upstream copy with these exact args, so a
# manual rebuild of --mode/--update/--uninstall/-- ... isn't needed
# (and can't silently drop newly-added flags).
_ORIG_ARGV=("$@")

# Re-exec'd self-update child: unlink the /tmp upstream copy before anything
# else runs (the open fd keeps the script readable).
_upstream_re='^/tmp/llm-systems-install\.upstream\.[A-Za-z0-9]{6}$'
if [[ "${LLMSYS_SELF_UPDATE_DONE:-0}" == "1" && "${LLMSYS_UPSTREAM_TMP:-}" =~ $_upstream_re ]]; then
  rm -f "$LLMSYS_UPSTREAM_TMP" 2>/dev/null || true
fi
unset LLMSYS_UPSTREAM_TMP _upstream_re

# Revision integer. Format: YYYYMMDDNNN (date + same-day counter), matching
# the agent VERSION convention in CLAUDE.md operating rule #1. Bump on any
# substantive change to this file. The self-update trampoline only re-execs
# when the upstream copy carries a STRICTLY GREATER number, so locally-
# modified scripts (or unpushed commits) are never silently downgraded.
_INSTALL_SH_REVISION=20270101001

# Fallback bootstrap helpers — used until we source lib-common.sh.
# TTY-aware colors so OK/WARN/ERR markers stand out in interactive runs and
# stay plain in pipes / journalctl.
if [[ -t 1 ]]; then
  _B_GRN=$'\033[32m'; _B_YLW=$'\033[33m'; _B_RED=$'\033[31m'
  _B_BLU=$'\033[34m'; _B_RST=$'\033[0m'
else
  _B_GRN=""; _B_YLW=""; _B_RED=""; _B_BLU=""; _B_RST=""
fi
_b_ok()   { printf '%s[ OK ]%s  %s\n' "$_B_GRN" "$_B_RST" "$*"; }
_b_log()  { printf '%s[INFO]%s  %s\n' "$_B_BLU" "$_B_RST" "$*"; }
_b_warn() { LLMSYS_WARN_COUNT=$((${LLMSYS_WARN_COUNT:-0}+1)); printf '%s[WARN]%s  %s\n' "$_B_YLW" "$_B_RST" "$*" >&2; }
_b_err()  { printf '%s[ERR ]%s  %s\n' "$_B_RED" "$_B_RST" "$*" >&2; }
_b_die()  { _b_err "$*"; exit 1; }

# Fetch a repo-relative file from GitHub into $2 over public HTTPS with curl.
# The repo is public, so no authentication is needed. Returns 0 only when the
# resulting file is non-empty.
_b_fetch_from_github() {
  local repo_path="$1" dest="$2"
  local slug="${LLMSYS_REPO_SLUG:-llmsyscore/llm-systems-manager}"
  local base="${LLMSYS_RAW_BASE_URL:-https://raw.githubusercontent.com/$slug/main}"
  if command -v curl >/dev/null 2>&1; then
    if curl -fsSL "$base/$repo_path" \
         -o "$dest" 2>/dev/null \
       && [[ -s "$dest" ]]; then
      return 0
    fi
  fi
  rm -f "$dest" 2>/dev/null
  return 1
}

# Dies unless $1 is a real directory (not a symlink) owned by the current
# uid — refuses staging dirs someone else pre-created in world-writable /tmp.
_b_assert_clone_owner() {
  local dir="$1" owner
  [[ -L "$dir" ]] && _b_die "$dir is a symlink — refusing to use it as a staging dir; remove it and re-run"
  owner="$(stat -c %u "$dir" 2>/dev/null || stat -f %u "$dir" 2>/dev/null || echo '?')"
  [[ "$owner" == "$(id -u)" ]] \
    || _b_die "$dir is owned by uid $owner, not uid $(id -u) — someone else created it; remove it and re-run"
}

# ── Bootstrap source staging (release tarball default, git optional) ───────
# Pre-lib-common mirror of lib-common.sh's acquire_source_tree family.
# Keep the two implementations in sync.

# Echo the newest release tag (e.g. v1.0.0) by following the releases/latest
# redirect. Non-zero (and no output) when the repo has no releases.
_b_resolve_latest_release_tag() {
  local slug="${LLMSYS_REPO_SLUG:-llmsyscore/llm-systems-manager}" final=""
  final="$(curl -fsSL --connect-timeout 10 --max-time 20 -o /dev/null -w '%{url_effective}' \
    "https://github.com/$slug/releases/latest" 2>/dev/null)" || return 1
  case "$final" in
    */releases/tag/*) printf '%s\n' "${final##*/releases/tag/}" ;;
    *) return 1 ;;
  esac
}

# _b_tag_older A B — rc 0 when release tag A (vX.Y.Z) is older than B.
# Tags that aren't plain dotted numbers never count as older.
_b_tag_older() {
  local a="${1#v}" b="${2#v}" i
  local -a x y
  [[ "$a" =~ ^[0-9]+(\.[0-9]+)*$ && "$b" =~ ^[0-9]+(\.[0-9]+)*$ ]] || return 1
  IFS=. read -r -a x <<< "$a"
  IFS=. read -r -a y <<< "$b"
  for i in 0 1 2 3; do
    if (( 10#${x[i]:-0} < 10#${y[i]:-0} )); then return 0; fi
    if (( 10#${x[i]:-0} > 10#${y[i]:-0} )); then return 1; fi
  done
  return 1
}

# _b_verify_sha256 SUMS_FILE — check the file(s) it lists, resolved relative
# to its own directory. Non-zero on mismatch or missing file.
_b_verify_sha256() {
  local dir base
  dir="$(cd "$(dirname "$1")" && pwd)" || return 1
  base="$(basename "$1")"
  if command -v sha256sum >/dev/null 2>&1; then
    (cd "$dir" && sha256sum -c --quiet "$base")
  else
    (cd "$dir" && shasum -a 256 -c "$base" >/dev/null)
  fi
}

# _b_fetch_release_tree DEST TAG — download the TAG release tarball + .sha256,
# verify the checksum (die on ANY failure), and unpack the tree into DEST.
_b_fetch_release_tree() {
  local dest="$1" tag="$2"
  local slug="${LLMSYS_REPO_SLUG:-llmsyscore/llm-systems-manager}"
  local base_url="${LLMSYS_RELEASE_BASE_URL:-https://github.com/$slug/releases/download}"
  local asset="llm-systems-manager-$tag.tar.gz" work
  command -v curl >/dev/null 2>&1 || _b_die "curl is required to download the release tarball"
  command -v tar  >/dev/null 2>&1 || _b_die "tar is required to unpack the release tarball"
  command -v sha256sum >/dev/null 2>&1 || command -v shasum >/dev/null 2>&1 \
    || _b_die "need sha256sum or shasum to verify the release tarball — install coreutils, or pass --source git"
  work="$(mktemp -d /tmp/llmsys-release.XXXXXX)"
  _b_log "downloading release $tag ($asset)"
  curl -fsSL "$base_url/$tag/$asset" -o "$work/$asset" \
    || { rm -rf "$work"; _b_die "download failed: $base_url/$tag/$asset — check the tag name (releases: https://github.com/$slug/releases)"; }
  curl -fsSL "$base_url/$tag/$asset.sha256" -o "$work/$asset.sha256" \
    || { rm -rf "$work"; _b_die "checksum download failed: $base_url/$tag/$asset.sha256 — refusing to install an unverified tarball"; }
  _b_verify_sha256 "$work/$asset.sha256" \
    || { rm -rf "$work"; _b_die "SHA-256 MISMATCH for $asset — refusing to install (corrupted or tampered download)"; }
  _b_ok "checksum verified: $asset"
  tar -xzf "$work/$asset" -C "$work" \
    || { rm -rf "$work"; _b_die "failed to extract $asset"; }
  [[ -f "$work/llm-systems-manager-$tag/tools/installer/lib-common.sh" ]] \
    || { rm -rf "$work"; _b_die "unexpected tarball layout — llm-systems-manager-$tag/tools/installer/ missing from $asset"; }
  mv "$work/llm-systems-manager-$tag" "$dest" \
    || { rm -rf "$work"; _b_die "failed to move the unpacked release into $dest"; }
  printf '%s\n' "$tag" > "$dest/.llmsys-release"
  rm -rf "$work"
  _b_ok "staged release $tag → $dest"
}

# _b_clone_main DEST — git clone of main (pull-refresh when already cloned).
_b_clone_main() {
  local dest="$1" slug="${LLMSYS_REPO_SLUG:-llmsyscore/llm-systems-manager}"
  command -v git >/dev/null 2>&1 \
    || _b_die "git is required to fetch the repo. Install git and re-run."
  if [[ -d "$dest/.git" ]]; then
    _b_assert_clone_owner "$dest"
    git -C "$dest" pull --ff-only -q \
      || _b_die "git pull in $dest failed — remove the directory and re-run to get a fresh clone"
    _b_ok "refreshed cached clone at $dest"
    return 0
  fi
  if [[ -f "$dest/.llmsys-release" ]]; then
    # Leftover release-staged tree from an earlier run — safe to replace.
    _b_assert_clone_owner "$dest"
    rm -rf "$dest"
  elif [[ -e "$dest" ]]; then
    _b_die "$dest exists and isn't a git repo — remove or rename it first"
  fi
  git clone -q "https://github.com/$slug.git" "$dest" \
    || _b_die "git clone https://github.com/$slug.git failed"
  _b_assert_clone_owner "$dest"
  _b_ok "cloned $slug → $dest"
}

# _b_stage_source_tree DEST — stage the source tree at DEST: release tarball
# by default (LLMSYS_RELEASE_TAG pin or latest), git clone when --source git.
_b_stage_source_tree() {
  local dest="$1" tag="${LLMSYS_RELEASE_TAG:-}"
  # 'local' never stages — callers must branch to the operator's tree first.
  [[ "${LLMSYS_SOURCE:-release}" == "local" ]] \
    && _b_die "internal error: _b_stage_source_tree called with --source local (the local tree should be used directly)"
  if [[ "${LLMSYS_SOURCE:-release}" == "git" ]]; then
    _b_clone_main "$dest"
    return 0
  fi
  if [[ -z "$tag" ]]; then
    tag="$(_b_resolve_latest_release_tag)" || tag=""
    if [[ -z "$tag" ]]; then
      _b_warn "no GitHub release found for ${LLMSYS_REPO_SLUG:-llmsyscore/llm-systems-manager} — falling back to a git clone of main"
      _b_clone_main "$dest"
      return 0
    fi
  fi
  if [[ -f "$dest/.llmsys-release" ]] \
     && [[ "$(cat "$dest/.llmsys-release" 2>/dev/null)" == "$tag" ]]; then
    # Marker is written last, so its presence means a complete staged tree.
    _b_assert_clone_owner "$dest"
    _b_ok "release $tag already staged at $dest — reusing"
    return 0
  fi
  if [[ -e "$dest" ]]; then
    # Only replace trees this installer staged (git clone or release unpack).
    [[ -e "$dest/.git" || -f "$dest/.llmsys-release" ]] \
      || _b_die "$dest exists and isn't a staging tree this installer created — remove or rename it first"
    _b_assert_clone_owner "$dest"
    rm -rf "$dest"
  fi
  _b_fetch_release_tree "$dest" "$tag"
}

# Locate one of the tools/installer/*.sh helpers — looks in the running
# checkout first, then the deployed tree. Echoes the path on stdout; non-zero
# return when neither exists.
_b_find_helper() {
  # install.sh always lives in tools/installer/ alongside its siblings
  # (uninstall.sh, update.sh, lib-common.sh, etc.), so THIS_DIR *is* the
  # helper directory — look for siblings, not for a nested tools/installer.
  # Fallback hits the canonical deployed tree for curl-piped invocations
  # where THIS_DIR is empty.
  local name="$1" cand
  for cand in \
      "${THIS_DIR:-}/$name" \
      /opt/llm-systems-manager/tools/installer/$name; do
    [[ -n "$cand" && -f "$cand" ]] && { echo "$cand"; return 0; }
  done
  return 1
}

MODE=""
_MODE_FROM_MENU=0
UNINSTALL=0
UPDATE=0
NO_SELF_UPDATE=0
RUN_USER_OVERRIDE=""
FORWARD_ARGS=()
_REF_FROM_FLAG=0
_SOURCE_FROM_FLAG=0
# Per-run apt-update stamp: never inherited from the environment.
LLMSYS_APT_STAMP=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode) [[ $# -ge 2 ]] || _b_die "--mode requires a value"; MODE="$2"; shift 2 ;;
    --mode=*) MODE="${1#*=}"; shift ;;
    --user) [[ $# -ge 2 ]] || _b_die "--user requires a value"; RUN_USER_OVERRIDE="$2"; shift 2 ;;
    --user=*) RUN_USER_OVERRIDE="${1#*=}"; shift ;;
    --ref) [[ $# -ge 2 ]] || _b_die "--ref requires a value"; LLMSYS_RELEASE_TAG="$2"; _REF_FROM_FLAG=1; shift 2 ;;
    --ref=*) LLMSYS_RELEASE_TAG="${1#*=}"; _REF_FROM_FLAG=1; shift ;;
    --source) [[ $# -ge 2 ]] || _b_die "--source requires a value"; LLMSYS_SOURCE="$2"; _SOURCE_FROM_FLAG=1; shift 2 ;;
    --source=*) LLMSYS_SOURCE="${1#*=}"; _SOURCE_FROM_FLAG=1; shift ;;
    --primary-ip) [[ $# -ge 2 ]] || _b_die "--primary-ip requires a value"; LLMSYS_PRIMARY_IP="$2"; shift 2 ;;
    --primary-ip=*) LLMSYS_PRIMARY_IP="${1#*=}"; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    --update)    UPDATE=1; shift ;;
    --no-self-update) NO_SELF_UPDATE=1; shift ;;
    -h|--help)
      cat <<'HELP'
LLM Systems Manager — universal installer

Usage:
  install.sh [--mode N | --update | --uninstall] [-- <agent-install-args>...]

Options:
  --mode N        Skip the interactive menu and install mode N directly.
  --user USER     Run-as user for the manager + alarm-engine systemd units
                  (default: llmsys). Created as a password-locked system user
                  if it doesn't already exist. Agent mode 5 has its own --user
                  forwarded via '-- --user USER'.
  --ref TAG       Install a specific GitHub Release tag (e.g. --ref v1.0.0).
                  Default: the latest release. The tarball's SHA-256 checksum
                  is verified before anything is installed; a mismatch aborts.
                  If TAG is older than the latest release, the installer
                  asks whether to install the latest instead; without a
                  terminal it prints a warning and installs TAG.
  --source SRC    Where the code comes from: 'release' (default — checksum-
                  verified GitHub Release tarball), 'git' (clone of the
                  main branch; the bleeding-edge / development path), or
                  'local' (install the already-extracted tree this script
                  lives in — the offline / air-gapped path; no GitHub
                  access, no checksum fetch, implies --no-self-update).
  --update        Detect installed components and update them in place.
                  Forwards remaining args to tools/installer/update.sh.
                  Examples:
                    sudo bash install.sh --update -- --dry-run
                    sudo bash install.sh --update -- --only manager --skip-restart
  --uninstall     Remove services, unit files, install tree, sudoers fragment,
                  cached clone, runtime user, and (optionally) InfluxDB itself.
                  Asks before each destructive step.
  --primary-ip ADDR
                  This host's LAN IPv4 for the local agent's advertised address,
                  the dashboard URL, and the config-bootstrap subnet default.
                  Default: the default-route source address, else the first
                  global IPv4 on a non-virtual NIC (docker0/br-*/virbr*/veth*
                  are skipped). Env: LLMSYS_PRIMARY_IP.
  --no-self-update
                  Skip the upstream-install.sh check that normally fetches a
                  newer installer revision and re-execs it. Useful for offline
                  hosts, pinned testing, or while iterating on a local edit.
  -h, --help      Show this message and exit.
  --              End installer args; everything after is forwarded to the
                  agent installer (only relevant in mode 5 and the agent step
                  of mode 1).

Install modes:
  1   Full system        — manager + alarm engine + agent + InfluxDB
  2   Manager + alarm    — assumes InfluxDB already exists
  3   Manager only
  4   Alarm engine only
  5   Agent only         — Linux + macOS; delegates to agent/install/install.sh
  6   InfluxDB only      — provisions InfluxDB + scoped tokens, nothing else
  7   Update             — detect + diff + backup + sync only-changed files,
                           restart affected services, run smoke tests
  8   Uninstall          — remove services, unit files, install tree, sudoers fragment,
                           cached clone, runtime user, and (optionally) InfluxDB itself.
                           Asks before each destructive step
  9   Quit               — exit with no changes

Uninstall:
  sudo bash /opt/llm-systems-manager/tools/installer/install.sh --uninstall
HELP
      exit 0
      ;;
    --) shift; FORWARD_ARGS=("$@"); break ;;
    -*)
      _b_err "Unknown flag: $1"
      _b_err "  Run '$0 --help' to see accepted flags."
      _b_err "  To forward args to the agent installer, put them after a literal '--'."
      exit 2
      ;;
    *)
      _b_err "Unexpected positional argument: $1"
      _b_err "  Run '$0 --help' for usage."
      exit 2
      ;;
  esac
done

# Export the primary-IP override so install-config-bootstrap.sh sees it too.
if [[ -n "${LLMSYS_PRIMARY_IP:-}" ]]; then
  [[ "$LLMSYS_PRIMARY_IP" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] \
    || _b_die "--primary-ip / LLMSYS_PRIMARY_IP must be an IPv4 address (got: '$LLMSYS_PRIMARY_IP')"
  export LLMSYS_PRIMARY_IP
fi

# Validate the source selection and export it (plus any --ref pin) so the
# exec'd update.sh and every sub-installer inherit the same source choice.
# Values that arrived via the environment (not a flag) are called out so a
# stale export from an earlier run is visible in the log and in any error.
_SOURCE_ORIGIN="--source"
_REF_ORIGIN="--ref"
if [[ -n "${LLMSYS_SOURCE:-}" && "$_SOURCE_FROM_FLAG" != "1" ]]; then
  _SOURCE_ORIGIN="LLMSYS_SOURCE (environment)"
  [[ "$LLMSYS_SOURCE" != "release" ]] \
    && _b_warn "using LLMSYS_SOURCE=${LLMSYS_SOURCE} from the environment (no --source flag given)"
fi
if [[ -n "${LLMSYS_RELEASE_TAG:-}" && "$_REF_FROM_FLAG" != "1" ]]; then
  _REF_ORIGIN="LLMSYS_RELEASE_TAG (environment)"
  _b_warn "using LLMSYS_RELEASE_TAG=${LLMSYS_RELEASE_TAG} from the environment (no --ref flag given)"
fi
case "${LLMSYS_SOURCE:-release}" in
  release|git|local) ;;
  *) _b_die "${_SOURCE_ORIGIN} must be 'release', 'git', or 'local' (got: '${LLMSYS_SOURCE:-}')" ;;
esac
if [[ -n "${LLMSYS_RELEASE_TAG:-}" && "${LLMSYS_SOURCE:-release}" != "release" ]]; then
  _b_die "${_REF_ORIGIN}=${LLMSYS_RELEASE_TAG} pins a release tag to download and conflicts with ${_SOURCE_ORIGIN}=${LLMSYS_SOURCE}"
fi
unset _SOURCE_ORIGIN _REF_ORIGIN
export LLMSYS_SOURCE="${LLMSYS_SOURCE:-release}"
if [[ -n "${LLMSYS_RELEASE_TAG:-}" ]]; then
  export LLMSYS_RELEASE_TAG
fi

# ── Bootstrap: locate or fetch the lib-common.sh + sub-installers ──────────
# When run from a curl pipe, $0 is bash and we have no repo on disk yet.
# We need to clone first to get tools/installer/*.sh, then source lib-common
# from the clone. When run from a repo checkout, we can source directly.

THIS_DIR=""
if [[ -f "${BASH_SOURCE[0]:-}" ]]; then
  THIS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

# THIS_DIR == <root>/tools/installer, so the repo root is two levels up.
# Shared by --source local validation and the local-checkout auto-detect.
_REPO_ROOT_FROM_THIS=""
if [[ -n "$THIS_DIR" ]]; then
  _REPO_ROOT_FROM_THIS="$(cd "$THIS_DIR/../.." 2>/dev/null && pwd || true)"
fi

# --source local: install the tree THIS script lives in (extracted release
# tarball or any full checkout) — no network fetch, no .git required.
if [[ "$LLMSYS_SOURCE" == "local" ]]; then
  [[ -n "$THIS_DIR" ]] \
    || _b_die "--source local requires running install.sh from a file inside an extracted source tree (not a curl pipe)"
  [[ -n "$_REPO_ROOT_FROM_THIS" && -f "$_REPO_ROOT_FROM_THIS/tools/installer/lib-common.sh" ]] \
    || _b_die "--source local: $THIS_DIR/../.. is not a complete source tree (tools/installer/lib-common.sh missing) — extract the full release tarball and run its tools/installer/install.sh"
  _install_dir_norm="${LLMSYS_INSTALL_DIR:-/opt/llm-systems-manager}"
  if [[ "$_REPO_ROOT_FROM_THIS" == "${_install_dir_norm%/}" ]]; then
    _b_die "--source local: this IS the deployed tree at $_REPO_ROOT_FROM_THIS — installing it onto itself does nothing; run install.sh from a freshly extracted release tarball instead"
  fi
fi

cat <<'BANNER'


  ╭───────────────────────────────────────────────────────────────────╮
  │                                                                   │
  │              L L M   S Y S T E M S   M A N A G E R                │
  │                                                                   │
  │                       Universal installer                         │
  │                                                                   │
  ╰───────────────────────────────────────────────────────────────────╯

         Repo  ·  github.com/llmsyscore/llm-systems-manager


BANNER

printf '\n──────────────────────────  Preflight  ──────────────────────────\n\n'

# ── OS check ────────────────────────────────────────────────────────────────
OS_KERNEL="$(uname -s)"
case "$OS_KERNEL" in
  Linux)  OS=linux ;;
  Darwin) OS=macos ;;
  *) _b_die "Unsupported OS: $OS_KERNEL (Linux / macOS only)" ;;
esac
_b_ok "OS detected: $OS"

# ── Prereq check ────────────────────────────────────────────────────────────
NEEDED=()
have() { command -v "$1" >/dev/null 2>&1; }

if ! have python3; then NEEDED+=(python3 python3-venv); fi
if have python3 && ! python3 -I -m venv --help >/dev/null 2>&1; then NEEDED+=(python3-venv); fi
# The offline path (--source local) never clones or falls back to git.
if ! have git && [[ "$LLMSYS_SOURCE" != "local" ]]; then NEEDED+=(git); fi
if ! have jq;   then NEEDED+=(jq);   fi
if ! have curl; then NEEDED+=(curl); fi
if ! have rsync; then NEEDED+=(rsync); fi

if (( ${#NEEDED[@]} > 0 )); then
  _b_err "Missing prerequisites: ${NEEDED[*]}"
  if [[ "$OS" == "linux" ]] && have apt-get; then
    if [[ -t 0 ]]; then
      read -rp "  Install with apt-get now? [Y/n] " ans
      case "$(printf '%s' "$ans" | tr '[:upper:]' '[:lower:]')" in
        ""|y|yes)
          SUDO=""; [[ $EUID -ne 0 ]] && SUDO="sudo"
          # Wait for another apt/dpkg process (first-boot updates) instead of failing at once.
          _B_APT_LOCK=(-o "DPkg::Lock::Timeout=${LLMSYS_APT_LOCK_TIMEOUT:-300}")
          if have fuser && $SUDO fuser /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/lib/apt/lists/lock >/dev/null 2>&1; then
            printf '  waiting for another package manager to finish (up to %ss)…\n' "${LLMSYS_APT_LOCK_TIMEOUT:-300}"
          fi
          $SUDO apt-get update -qq "${_B_APT_LOCK[@]}"
          # Record the update in the per-run stamp so sub-installers skip theirs.
          LLMSYS_APT_STAMP="$(mktemp -t llmsys-apt-updated.XXXXXX)"
          trap 'rm -f "${LLMSYS_APT_STAMP:-}"' EXIT
          printf 'updated\n' > "$LLMSYS_APT_STAMP"
          export LLMSYS_APT_STAMP
          $SUDO apt-get install -y --no-install-recommends "${_B_APT_LOCK[@]}" "${NEEDED[@]}"
          ;;
        *) _b_die "Refused — install manually and re-run." ;;
      esac
    else
      _b_die "Run: sudo apt-get install -y ${NEEDED[*]}"
    fi
  elif [[ "$OS" == "linux" ]] && have dnf; then
    DNF_NEEDED=()
    for _p in "${NEEDED[@]}"; do [[ "$_p" == "python3-venv" ]] || DNF_NEEDED+=("$_p"); done
    [[ -t 0 ]] || _b_die "Run: sudo dnf install -y ${DNF_NEEDED[*]}"
    read -rp "  Install with dnf now? [Y/n] " ans
    case "$(printf '%s' "$ans" | tr '[:upper:]' '[:lower:]')" in
      ""|y|yes)
        SUDO=""; [[ $EUID -ne 0 ]] && SUDO="sudo"
        $SUDO dnf install -y "${DNF_NEEDED[@]}"
        ;;
      *) _b_die "Refused — install manually and re-run." ;;
    esac
  elif [[ "$OS" == "macos" ]]; then
    MAC_NEEDED=()
    for _p in "${NEEDED[@]}"; do [[ "$_p" == "python3-venv" ]] && _p=python3; MAC_NEEDED+=("$_p"); done
    _b_die "Install these first, then run this again. With Homebrew: brew install $(printf '%s\n' "${MAC_NEEDED[@]}" | sort -u | tr '\n' ' ')"
  else
    # Unsupported package manager: print the install command for this distro.
    _b_err ""
    _b_err "  This installer's package step needs an apt- or dnf-based host."
    _b_err "  Install the missing packages manually for your distro, then re-run."
    _b_err ""
    if have pacman; then
      _b_err "  Detected pacman — try:"
      _b_err "    sudo pacman -S --needed ${NEEDED[*]/python3-venv/python}"
    elif have zypper; then
      _b_err "  Detected zypper — try:"
      _b_err "    sudo zypper install -y ${NEEDED[*]/python3-venv/python3}"
    elif have apk; then
      _b_err "  Detected apk — try:"
      _b_err "    sudo apk add ${NEEDED[*]/python3-venv/python3}"
    else
      _b_err "  Required: python3 (>= 3.11), python3-venv, git, jq, curl, rsync."
    fi
    _b_err ""
    _b_err "  Then re-run this installer. Modes 1-4/6 need an apt- or dnf-based"
    _b_err "  host. Mode 5 (agent) works on any Linux."
    _b_die "missing prerequisites — install them and re-run"
  fi
fi
_b_ok "prerequisites present"

# Python version check
if ! python3 -I - <<'PY' >/dev/null 2>&1
import sys
sys.exit(0 if sys.version_info >= (3, 11) else 1)
PY
then
  [[ "$OS" != "macos" ]] || _b_die "python3 >= 3.11 is required (have $(python3 --version 2>&1)). With Homebrew: brew install python3"
  _b_die "python3 >= 3.11 is required (have $(python3 --version 2>&1)) — on EL9 (python3 is 3.9) use the .rpm package, which installs python3.11 itself"
fi
_b_ok "python3 >= 3.11 ($(python3 --version 2>&1))"

# ── Mode selection ─────────────────────────────────────────────────────────
# Resolve MODE (flag or interactive menu) BEFORE the update/uninstall
# short-circuits so menu modes 7/8/9 can map onto the same code paths:
#   7 → --update     (re-uses the update short-circuit below)
#   8 → --uninstall  (re-uses the uninstall short-circuit below)
#   9 → quit, no changes
# This keeps ONE code path per operation and stops 8/9 from cloning,
# provisioning the run-as user, and deploying the tree before bailing.
# The --update / --uninstall flags skip the menu entirely (MODE stays "").
if [[ "$UPDATE" != "1" && "$UNINSTALL" != "1" ]]; then
  case "$MODE" in
    "")
      if [[ ! -t 0 ]]; then
        _b_die "No --mode N given and stdin is not a TTY for interactive prompt."
      fi
      cat <<'MENU'


──────────────────────────  Deployment mode  ────────────────────────────

  Select the deployment option:

    1)  Full system          manager + alarm engine + agent + InfluxDB
    2)  Manager + alarm      manager + alarm engine (existing InfluxDB)
    3)  Manager only         Flask manager + dashboard
    4)  Alarm engine only    standalone FastAPI alarm engine
    5)  Agent only           Linux + macOS host agent
    6)  InfluxDB only        InfluxDB v2 + scoped tokens (DB host)
    7)  Update installed     detect, diff, backup, sync-only-changed, restart
    8)  Uninstall            remove all services and files, with confirmation prompts
    9)  Quit                 exit with no changes

─────────────────────────────────────────────────────────────────────────

MENU
      read -rp "  Mode [1-9]: " MODE
      _MODE_FROM_MENU=1
      echo
      ;;
  esac

  case "$MODE" in
    1|2|3|4|5|6) _b_ok "Selected mode $MODE" ;;
    7) _b_ok "Selected mode 7 — update installed system"; UPDATE=1 ;;
    8) _b_ok "Selected mode 8 — uninstall"; UNINSTALL=1 ;;
    9) _b_log "Quit selected — exiting with no changes."; exit 0 ;;
    *) _b_die "Invalid mode '$MODE' — must be 1-9." ;;
  esac
fi

# ── Self-update trampoline ─────────────────────────────────────────────────
# Compare _INSTALL_SH_REVISION (local vs upstream). When upstream is STRICTLY
# GREATER, fetch a fresh copy into /tmp and re-exec with the EXACT original
# argv (plus --mode N when the mode came from the menu). Skips when:
#   - --no-self-update was passed
#   - LLMSYS_SELF_UPDATE_DONE is set (we already re-exec'd)
#   - the operator invoked --update or --uninstall (flag or menu 7/8): both
#     already fetch fresh code from GitHub later in the script
#   - a --ref pin was given (pinned runs keep the entry script they started with)
#   - --source local (offline path — the operator's tree is authoritative)
#   - the upstream copy can't be fetched (warn + continue with local)
#
# A revision integer is used instead of byte equality so a locally-modified
# install.sh (or a copy carrying unpushed fixes) is never silently
# downgraded to whatever's on origin/main.
if [[ "${LLMSYS_SELF_UPDATE_DONE:-0}" != "1" \
   && "$NO_SELF_UPDATE" != "1" \
   && "$UPDATE" != "1" \
   && "$UNINSTALL" != "1" \
   && "$LLMSYS_SOURCE" != "local" \
   && -z "${LLMSYS_RELEASE_TAG:-}" ]]; then
  _self="${BASH_SOURCE[0]:-$0}"
  if [[ "$_self" != /* ]]; then
    _self="$(cd "$(dirname "$_self")" 2>/dev/null && pwd || echo "")/$(basename "$_self")"
  fi
  if [[ -f "$_self" ]]; then
    _upstream_tmp="$(mktemp /tmp/llm-systems-install.upstream.XXXXXX)"
    if _b_fetch_from_github "tools/installer/install.sh" "$_upstream_tmp"; then
      # Missing revision marker parses as 0 — old copies still get updated.
      # `|| true` so a missing marker doesn't fail the pipeline (pipefail +
      # set -e would otherwise abort the whole assignment).
      _local_rev="$(grep -E '^_INSTALL_SH_REVISION=[0-9]+' "$_self"          2>/dev/null | head -1 | sed 's/.*=//' || true)"
      _upstream_rev="$(grep -E '^_INSTALL_SH_REVISION=[0-9]+' "$_upstream_tmp" 2>/dev/null | head -1 | sed 's/.*=//' || true)"
      _local_rev="${_local_rev:-0}"
      _upstream_rev="${_upstream_rev:-0}"
      if (( _upstream_rev > _local_rev )); then
        _b_log "newer install.sh upstream (rev $_local_rev → $_upstream_rev) — re-executing (pass --no-self-update to skip)"
        chmod +x "$_upstream_tmp"
        export LLMSYS_SELF_UPDATE_DONE=1
        export LLMSYS_ORIGINAL_SELF="$_self"
        # The child unlinks its own /tmp copy first thing (see top of file).
        export LLMSYS_UPSTREAM_TMP="$_upstream_tmp"
        # A menu-chosen mode isn't in argv; pass it so the child skips the menu.
        _reexec_args=("${_ORIG_ARGV[@]+"${_ORIG_ARGV[@]}"}")
        [[ "$_MODE_FROM_MENU" == "1" ]] && _reexec_args=(--mode "$MODE" "${_reexec_args[@]+"${_reexec_args[@]}"}")
        [[ -n "$LLMSYS_APT_STAMP" ]] && rm -f "$LLMSYS_APT_STAMP"
        exec bash "$_upstream_tmp" "${_reexec_args[@]+"${_reexec_args[@]}"}"
      fi
      rm -f "$_upstream_tmp"
    else
      _b_warn "self-update check skipped — couldn't reach GitHub (curl failed; running local rev $(grep -E '^_INSTALL_SH_REVISION=[0-9]+' "$_self" 2>/dev/null | head -1 | sed 's/.*=//' || echo "?"))"
    fi
    unset _upstream_tmp _local_rev _upstream_rev
  fi
  unset _self
fi

# ── Older --ref pin: name the latest release and offer it (install modes only) ─
# Skipped when a local git checkout will be installed instead of a release.
if [[ -n "${LLMSYS_RELEASE_TAG:-}" && "$UPDATE" != "1" && "$UNINSTALL" != "1" ]] \
   && ! [[ -n "${_REPO_ROOT_FROM_THIS:-}" && -e "$_REPO_ROOT_FROM_THIS/.git" \
           && -f "$_REPO_ROOT_FROM_THIS/tools/installer/lib-common.sh" ]]; then
  _latest_tag="$(_b_resolve_latest_release_tag)" || _latest_tag=""
  if [[ -n "$_latest_tag" ]] && _b_tag_older "$LLMSYS_RELEASE_TAG" "$_latest_tag"; then
    _b_warn "release $LLMSYS_RELEASE_TAG is older than the latest release, $_latest_tag"
    if [[ -t 0 ]]; then
      read -rp "  Install the latest ($_latest_tag) instead? [Y/n] " _ans || _ans=n
      case "$(printf '%s' "${_ans:-y}" | tr '[:upper:]' '[:lower:]')" in
        y|yes) export LLMSYS_RELEASE_TAG="$_latest_tag"; _b_ok "installing the latest release, $_latest_tag" ;;
        *) _b_log "installing $LLMSYS_RELEASE_TAG as asked" ;;
      esac
    else
      _b_warn "installing $LLMSYS_RELEASE_TAG as asked (no terminal to ask on)"
    fi
  fi
  unset _latest_tag _ans
fi

# ── Update short-circuit ───────────────────────────────────────────────────
# --update always runs the LATEST update.sh from a fresh clone, not the
# deployed copy. Reason: an update operation is precisely "use the new
# code", and the deployed helper on this host may be older than what
# we're updating to. Bootstrapping from /opt/.../update.sh has bitten
# us with stale bugs that were already fixed upstream.
#
# Sequence:
#   1. Stage /tmp/llm-systems-manager-install with a self-contained fetch —
#      checksum-verified release tarball by default, git clone/pull with
#      --source git. We deliberately do NOT source the on-disk lib-common:
#      a self-updated install.sh can be newer than the deployed lib-common, so
#      calling its helpers risks a renamed/missing function. update.sh (exec'd
#      below) sources the FRESH lib-common from the staged tree itself.
#   2. exec the staged update.sh, passing REPO_SRC so update.sh skips
#      its own re-fetch step.
if [[ "$UPDATE" == "1" ]]; then
  # Containerized installs update via image pull; refuse before staging.
  if [[ "$(uname -s)" == "Linux" && "${LLMSYS_ALLOW_CONTAINER:-0}" != "1" ]]; then
    if [[ -f /.dockerenv || -f /run/.containerenv ]] \
       || grep -qsE '(docker|containerd|kubepods)' /proc/1/cgroup \
       || [[ ! -d /run/systemd/system ]]; then
      _b_err "containerized (or systemd-less) host — update the Docker control plane with: docker compose pull && docker compose up -d (bump LSM_IMAGE_TAG if pinned; LLMSYS_ALLOW_CONTAINER=1 overrides)"
      exit 2
    fi
  fi
  if [[ "$LLMSYS_SOURCE" == "local" ]]; then
    # Offline update: run the local tree's update.sh against itself.
    _UPDATE_SRC="$_REPO_ROOT_FROM_THIS"
  else
    LLMSYS_CLONE_TMP="${LLMSYS_CLONE_TMP:-/tmp/llm-systems-manager-install}"
    _b_stage_source_tree "$LLMSYS_CLONE_TMP"
    _UPDATE_SRC="$LLMSYS_CLONE_TMP"
  fi
  UPDATE_HELPER="$_UPDATE_SRC/tools/installer/update.sh"
  [[ -f "$UPDATE_HELPER" ]] \
    || _b_die "update.sh missing in staged tree at $UPDATE_HELPER — repo HEAD too old?"
  _b_ok "running update helper: $UPDATE_HELPER"
  REPO_SRC="$_UPDATE_SRC" exec bash "$UPDATE_HELPER" \
    "${FORWARD_ARGS[@]:+${FORWARD_ARGS[@]}}"
fi

# ── Uninstall short-circuit ────────────────────────────────────────────────
# Uninstall is purely local: no clone, no auth. If a sibling helper isn't
# on disk (operator dropped install.sh standalone on an agent box), fetch the
# latest uninstall.sh from GitHub into /tmp and exec it. The helper is fully
# self-contained — auto-detects what's installed and removes only what the
# operator confirms.
if [[ "$UNINSTALL" == "1" ]]; then
  UNINSTALL_HELPER="$(_b_find_helper uninstall.sh || true)"
  if [[ -z "$UNINSTALL_HELPER" ]]; then
    _b_log "no local uninstall.sh — fetching from GitHub"
    UNINSTALL_HELPER="$(mktemp /tmp/llm-systems-uninstall.XXXXXX)"
    if ! _b_fetch_from_github "tools/installer/uninstall.sh" "$UNINSTALL_HELPER"; then
      _b_die "failed to fetch uninstall.sh from GitHub — check network/curl, or drop uninstall.sh next to install.sh"
    fi
    chmod +x "$UNINSTALL_HELPER"
    _b_ok "fetched $UNINSTALL_HELPER"
    _UNINSTALL_FETCHED=true
  else
    _UNINSTALL_FETCHED=false
  fi
  # Don't exec — we want to clean up our own trace files afterwards.
  set +e
  bash "$UNINSTALL_HELPER"
  _rc=$?
  set -e
  $_UNINSTALL_FETCHED && rm -f "$UNINSTALL_HELPER" 2>/dev/null
  # Remove this install.sh too. Linux+macOS keep the open file handle
  # valid until the script finishes, so unlinking the running file is
  # safe. We only delete copies the operator clearly dropped for
  # bootstrap — anything under /tmp/ or inside the cached clone — and
  # leave a checked-out repo (e.g. ~/code/llm-systems-manager/...) alone.
  _self="${BASH_SOURCE[0]:-$0}"
  # Resolve to an absolute path so the /tmp/* glob actually matches when
  # the operator invoked us with a relative path like ./install.sh.
  if [[ "$_self" != /* ]]; then
    _self="$(cd "$(dirname "$_self")" 2>/dev/null && pwd || echo "")/$(basename "$_self")"
  fi
  case "$_self" in
    */../*|*/..) ;;
    /tmp/*|*/llm-systems-manager-install/*)
      rm -f "$_self" 2>/dev/null || true
      ;;
  esac
  # If the self-update trampoline re-exec'd us, the operator's ORIGINAL
  # install.sh is at a different path — remove that too so no trace is
  # left. Same temp-only guard so a repo copy is preserved.
  if [[ -n "${LLMSYS_ORIGINAL_SELF:-}" && "$LLMSYS_ORIGINAL_SELF" != "$_self" ]]; then
    case "$LLMSYS_ORIGINAL_SELF" in
      */../*|*/..) ;;
      /tmp/*|*/llm-systems-manager-install/*)
        rm -f "$LLMSYS_ORIGINAL_SELF" 2>/dev/null || true
        ;;
    esac
  fi
  exit "$_rc"
fi

# ── Source acquisition: verified release tarball (default) or git clone ────
# The repo is public — no authentication either way. The release path
# downloads the tagged tarball + .sha256 and refuses to install on mismatch.

# Modes 1-4 + 6 need Linux. Mode 5 supports macOS too.
case "$MODE" in
  5) ;;
  *) [[ "$OS" == "linux" ]] || _b_die "Mode $MODE is Linux-only (manager/alarm engine/InfluxDB don't run on $OS). Use mode 5 for the agent." ;;
esac

printf '\n%s── Source ─────────────────────────────────────────────────────────────%s\n' "$_B_BLU" "$_B_RST"

# ── Stage source (or use the local checkout if available) ───────────────────
LLMSYS_CLONE_TMP="${LLMSYS_CLONE_TMP:-/tmp/llm-systems-manager-install}"

# Only treat $_REPO_ROOT_FROM_THIS (resolved at startup) as a valid checkout
# if it's a real git working tree. Running install.sh from the deployed
# snapshot (/opt/llm-systems-manager, which has no .git after
# deploy_into_install_dir's rsync excludes it) would otherwise reuse stale
# installer scripts from the previous run. Require .git AND a sibling helper
# (lib-common.sh) — guards against stray "tools/installer" trees.
# _REPO_IS_STAGING flags whether REPO_SRC is a temp clone we created (safe
# to remove after the install completes) or the operator's own working tree
# (must be preserved).
if [[ "$LLMSYS_SOURCE" == "local" ]]; then
  # Validated at startup — an extracted release tarball qualifies (no .git).
  REPO_SRC="$_REPO_ROOT_FROM_THIS"
  _REPO_IS_STAGING=false
  _b_ok "using local source tree (offline): $REPO_SRC"
elif [[ -n "$_REPO_ROOT_FROM_THIS" \
      && -e "$_REPO_ROOT_FROM_THIS/.git" \
      && -f "$_REPO_ROOT_FROM_THIS/tools/installer/lib-common.sh" ]]; then
  REPO_SRC="$_REPO_ROOT_FROM_THIS"
  _REPO_IS_STAGING=false
  _b_ok "using local checkout: $REPO_SRC"
else
  _b_stage_source_tree "$LLMSYS_CLONE_TMP"
  REPO_SRC="$LLMSYS_CLONE_TMP"
  _REPO_IS_STAGING=true
fi

# Source the real helpers now
# shellcheck source=tools/installer/lib-common.sh
. "$REPO_SRC/tools/installer/lib-common.sh"

# ── Anonymous install report consent (install modes only; update/uninstall never ask) ─
# Compat no-op helpers when an older release tarball's lib-common lacks them.
_TELEMETRY_DONE=0
if ! declare -F telemetry_report >/dev/null; then
  telemetry_consent() { export LLMSYS_TELEMETRY=0 LLMSYS_HEARTBEAT=0 LLMSYS_TELEMETRY_REASON=unsupported; }
  telemetry_payload() { return 1; }
  telemetry_report() { return 0; }
  telemetry_endpoint() { :; }
fi
if ! declare -F telemetry_report_as_user >/dev/null; then
  telemetry_pick_root() { return 1; }
  telemetry_report_as_user() { return 0; }
fi
if ! declare -F telemetry_export_source >/dev/null; then
  telemetry_export_source() { return 0; }
fi
# Replaces the library's telemetry_do_not_track; the two copies stay identical.
telemetry_do_not_track() {
  local v
  v="$(printf '%s' "${DO_NOT_TRACK:-}" | tr '[:upper:]' '[:lower:]')"
  [[ -n "$v" && "$v" != "0" && "$v" != "false" ]]
}
telemetry_export_source "$REPO_SRC"
_TELEMETRY_VERSION="$(grep -E '^__version__ = ' "$REPO_SRC/llm-systems-manager/backend/llm-systems-manager.py" 2>/dev/null | head -1 | sed -E 's/.*"(.*)".*/\1/' || true)"
if [[ "$UPDATE" != "1" && "$UNINSTALL" != "1" ]]; then
  _tele_preview_dir="$(mktemp -d)"
  # Agent-only (Mode 5) preview shows the agent fields with example values.
  LLMSYS_TELEMETRY_PREVIEW="$( if [[ "$MODE" == "5" ]]; then export LLMSYS_TELEMETRY_PROVIDER=llama \
      LLMSYS_TELEMETRY_LLAMA_INSTALL=prebuilt LLMSYS_TELEMETRY_LLAMA_BACKEND=vulkan \
      LLMSYS_TELEMETRY_APPROVED=yes LLMSYS_TELEMETRY_MODELS=1; fi
    telemetry_payload install script "$MODE" ok "$_tele_preview_dir" "$_TELEMETRY_VERSION" "$REPO_SRC" 2>/dev/null \
    | python3 -I -c 'import json,sys; p=json.load(sys.stdin); p.pop("install_id", None); print(json.dumps(p, indent=1))' 2>/dev/null || true)"
  rm -rf "$_tele_preview_dir"
  export LLMSYS_TELEMETRY_PREVIEW
  telemetry_consent
fi

# EXIT-trap hook: on a non-zero exit, report the failed stage unless a final report already ran.
_telemetry_on_exit() {
  local rc=$?
  trap '' INT
  (( rc != 0 )) || return 0
  (( _TELEMETRY_DONE )) && return 0
  [[ "${LLMSYS_TELEMETRY:-0}" == "1" ]] || return 0
  local d="${LLMSYS_INSTALL_DIR:-/opt/llm-systems-manager}/data"
  [[ -d "$d" && ! -L "$d" ]] || return 0
  local stage; stage="$(printf '%s' "${LLMSYS_STAGE:-unknown}" | tr -c 'A-Za-z0-9._-' '_' | cut -c1-100)"
  local root; root="$(telemetry_pick_root "${LLMSYS_INSTALL_DIR:-/opt/llm-systems-manager}" "$REPO_SRC")" || return 0
  telemetry_report_as_user "$LLMSYS_RUN_USER" install script "$MODE" "failed:$stage" "$d" \
    "$_TELEMETRY_VERSION" "$root" >/dev/null 2>&1 || true
}

# Compat shims: a main install.sh may pair with an older release tarball's
# lib-common.sh (default --source release), so newer helpers get fallbacks.
if ! declare -F detect_primary_ip >/dev/null; then
  detect_primary_ip() {
    local ip
    if [[ -n "${LLMSYS_PRIMARY_IP:-}" ]]; then
      printf '%s\n' "$LLMSYS_PRIMARY_IP"
      return 0
    fi
    ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
    printf '%s\n' "${ip:-127.0.0.1}"
  }
fi

# Reject an install dir (env-overridable) whose chars would word-split or
# corrupt the rendered systemd unit ExecStart / EnvironmentFile lines.
if ! validate_install_dir "$LLMSYS_INSTALL_DIR"; then
  die "LLMSYS_INSTALL_DIR must be absolute with no whitespace, quotes, or & < > \\ (got: '$LLMSYS_INSTALL_DIR')"
fi

# Apply --user override now that LLMSYS_RUN_USER has its lib-common default.
# Export so every sub-installer (install-manager.sh, install-alarm-engine.sh,
# install-config-bootstrap.sh) and ensure_runas_user pick it up.
if [[ -n "$RUN_USER_OVERRIDE" ]]; then
  if [[ ! "$RUN_USER_OVERRIDE" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]]; then
    die "--user '$RUN_USER_OVERRIDE' is not a valid POSIX username"
  fi
  LLMSYS_RUN_USER="$RUN_USER_OVERRIDE"
  # If the user already exists, honor its real primary group; otherwise
  # default to a same-named group (useradd --system --create-home creates
  # one when no -g is passed).
  if id "$LLMSYS_RUN_USER" >/dev/null 2>&1; then
    LLMSYS_RUN_GROUP="$(id -gn "$LLMSYS_RUN_USER" 2>/dev/null || echo "$LLMSYS_RUN_USER")"
  else
    LLMSYS_RUN_GROUP="$LLMSYS_RUN_USER"
  fi
  export LLMSYS_RUN_USER LLMSYS_RUN_GROUP
  ok "run-as user override: $LLMSYS_RUN_USER (group: $LLMSYS_RUN_GROUP)"
fi

# ── Mode 5 (agent only) short-circuits before user/deploy steps ─────────────
case "$MODE" in
5)
  banner "Mode 5 — Agent installer"
  AGENT_INSTALL="$REPO_SRC/agent/install/install.sh"
  [[ -f "$AGENT_INSTALL" ]] || die "Agent installer missing: $AGENT_INSTALL"
  chmod +x "$AGENT_INSTALL" || true
  # Run as a child (not exec) so we can clean up the staging tree after
  # the agent installer returns. Without this, exec would replace this
  # process and /tmp/llm-systems-manager-install would be left behind on
  # every agent install.
  if (( ${#FORWARD_ARGS[@]} > 0 )); then
    bash "$AGENT_INSTALL" "${FORWARD_ARGS[@]}"
  else
    bash "$AGENT_INSTALL"
  fi
  _rc=$?
  # $SUDO isn't set up yet (detect_sudo is in the Modes 1-4 branch),
  # so fall back to literal `sudo` if a non-root rm leaves files behind.
  if $_REPO_IS_STAGING && [[ -d "$LLMSYS_CLONE_TMP" ]]; then
    if rm -rf "$LLMSYS_CLONE_TMP" 2>/dev/null && [[ ! -e "$LLMSYS_CLONE_TMP" ]]; then
      :
    elif command -v sudo >/dev/null 2>&1; then
      sudo rm -rf "$LLMSYS_CLONE_TMP" 2>/dev/null || true
    fi
    if (( _rc == 0 )) && [[ ! -e "$LLMSYS_CLONE_TMP" ]]; then
      ok "removed staging tree $LLMSYS_CLONE_TMP"
    fi
  fi
  _TELEMETRY_DONE=1
  exit "$_rc"
  ;;
esac

# ── Modes 1-4: ensure llmsys user, then deploy ──────────────────────────────
detect_os
require_linux
detect_sudo

# Control-plane modes must not overwrite a native package install (#416).
case "$MODE" in
  1|2|3|4) guard_not_native_package llm-systems-manager "the control plane" ;;
esac

banner "Provisioning $LLMSYS_RUN_USER user"
ensure_runas_user "$LLMSYS_RUN_USER"
# useradd's primary-group choice varies by distro (USERGROUPS_ENAB); read the real one.
resolve_run_group "$LLMSYS_RUN_USER"
ok "run-as user: $LLMSYS_RUN_USER (group: $LLMSYS_RUN_GROUP)"

case "$MODE" in
  6)
    # Mode 6 (InfluxDB only) doesn't need any of the app code on disk —
    # InfluxDB runs from the system package and install-influxdb.sh prints
    # the tokens / admin password to stdout for the operator to record.
    # Nothing lands under $LLMSYS_INSTALL_DIR.
    ok "Mode 6 — no app code deployed; install-influxdb.sh will print credentials to stdout"
    ;;
  *)
    banner "Deploying repo → $LLMSYS_INSTALL_DIR"
    # Trim the other service's tree on solo installs — manager-only
    # doesn't need the alarm engine's code on disk, and vice versa.
    DEPLOY_EXCLUDES=()
    case "$MODE" in
      3) DEPLOY_EXCLUDES=("llm-systems-alarm-engine/") ;;
      4) DEPLOY_EXCLUDES=("llm-systems-manager/") ;;
    esac
    deploy_into_install_dir "$REPO_SRC" "$LLMSYS_INSTALL_DIR" "${DEPLOY_EXCLUDES[@]+"${DEPLOY_EXCLUDES[@]}"}"
    # Reinstalls over an existing tree keep upstream-deleted files and live
    # TOML keys around (rsync never deletes) — prune them from the manifest.
    load_removed_paths_manifest "$REPO_SRC/tools/installer/removed-paths.manifest"
    prune_removed_files "$LLMSYS_INSTALL_DIR"
    prune_removed_toml_keys "$LLMSYS_INSTALL_DIR/config/llm-systems.toml" \
      "$REPO_SRC/tools/installer/toml_reconcile.py"
    ;;
esac

# Make all installer scripts executable in the deployed tree
$SUDO chmod +x \
  "$LLMSYS_INSTALL_DIR/tools/installer/"*.sh \
  "$LLMSYS_INSTALL_DIR/agent/install/install.sh" 2>/dev/null || true

# ── Run mode-specific sub-installers ────────────────────────────────────────
HEALTH_TARGETS=()

# LLMSYS_INSTALL_MODE is read by install-config-bootstrap.sh so it knows
# which prompts and substitutions apply for this deployment shape (e.g.
# Mode 3 must ask for a remote alarm-engine URL; Mode 4 for a remote
# manager URL; Modes 1-2 default both to localhost).
export LLMSYS_INSTALL_MODE="$MODE"

# Token file (transient /tmp, consumed by install-config-bootstrap.sh, unlinked
# on exit so secrets never persist) and per-run apt-update sentinel. Arm the
# cleanup trap before either mktemp so a mid-sequence failure still cleans up.
LLMSYS_INFLUXDB_TOKEN_FILE=""
export LLMSYS_INFLUXDB_TOKEN_FILE LLMSYS_APT_STAMP
_AGENT_SRC_COPY=""   # set by stage_agent_installer
trap '_telemetry_on_exit; rm -f "${LLMSYS_INFLUXDB_TOKEN_FILE:-}" "${LLMSYS_APT_STAMP:-}"; [[ "${_AGENT_SRC_COPY:-}" != /tmp/llmsys-agent-src.* ]] || rm -rf "$_AGENT_SRC_COPY"' EXIT
trap 'LLMSYS_STAGE=cancelled; exit 130' INT
LLMSYS_INFLUXDB_TOKEN_FILE="$(mktemp -t llmsys-influxdb-tokens.XXXXXX.env)"
chmod 0600 "$LLMSYS_INFLUXDB_TOKEN_FILE"
# Keep the preflight stamp when it exists; otherwise start an empty one.
if [[ -z "$LLMSYS_APT_STAMP" || ! -f "$LLMSYS_APT_STAMP" ]]; then
  LLMSYS_APT_STAMP="$(mktemp -t llmsys-apt-updated.XXXXXX)"
fi

case "$MODE" in
  1)
    banner "Mode 1 — Full system"
    bash "$LLMSYS_INSTALL_DIR/tools/installer/install-influxdb.sh"
    if [[ ! -s "$LLMSYS_INFLUXDB_TOKEN_FILE" ]]; then
      die "install-influxdb.sh completed but did not write tokens to \$LLMSYS_INFLUXDB_TOKEN_FILE — scroll up for the [ERR] line and fix before continuing"
    fi
    bash "$LLMSYS_INSTALL_DIR/tools/installer/install-alarm-engine.sh"
    bash "$LLMSYS_INSTALL_DIR/tools/installer/install-manager.sh"
    bash "$LLMSYS_INSTALL_DIR/tools/installer/install-config-bootstrap.sh"
    HEALTH_TARGETS=(
      "Manager       http://127.0.0.1:5000/"
      "Alarm-engine  http://127.0.0.1:8081/"
      "InfluxDB      http://127.0.0.1:8086/health"
    )
    ;;
  2)
    banner "Mode 2 — Manager + alarm engine"
    bash "$LLMSYS_INSTALL_DIR/tools/installer/install-alarm-engine.sh"
    bash "$LLMSYS_INSTALL_DIR/tools/installer/install-manager.sh"
    bash "$LLMSYS_INSTALL_DIR/tools/installer/resolve-influxdb.sh"
    bash "$LLMSYS_INSTALL_DIR/tools/installer/install-config-bootstrap.sh"
    HEALTH_TARGETS=(
      "Manager       http://127.0.0.1:5000/"
      "Alarm-engine  http://127.0.0.1:8081/"
    )
    ;;
  3)
    banner "Mode 3 — Manager only"
    bash "$LLMSYS_INSTALL_DIR/tools/installer/install-manager.sh"
    bash "$LLMSYS_INSTALL_DIR/tools/installer/install-config-bootstrap.sh"
    HEALTH_TARGETS=(
      "Manager       http://127.0.0.1:5000/"
    )
    ;;
  4)
    banner "Mode 4 — Alarm engine only"
    bash "$LLMSYS_INSTALL_DIR/tools/installer/install-alarm-engine.sh"
    bash "$LLMSYS_INSTALL_DIR/tools/installer/resolve-influxdb.sh"
    bash "$LLMSYS_INSTALL_DIR/tools/installer/install-config-bootstrap.sh"
    HEALTH_TARGETS=(
      "Alarm-engine  http://127.0.0.1:8081/"
    )
    ;;
  6)
    # InfluxDB-only host: no manager toml is needed locally — the operator
    # copies the generated tokens to the alarm-engine host's config. We
    # deliberately do NOT call install-config-bootstrap.sh here, and we
    # run install-influxdb.sh straight from the staging tree since
    # there's no deployed copy under $LLMSYS_INSTALL_DIR/tools/.
    banner "Mode 6 — InfluxDB only"
    bash "$REPO_SRC/tools/installer/install-influxdb.sh"
    HEALTH_TARGETS=(
      "InfluxDB      http://127.0.0.1:8086/health"
    )
    ;;
  *)  _b_die "Invalid mode '$MODE' reached" ;;
esac

# ── Optional service start ──────────────────────────────────────────────────
# Mode 1's agent install runs AFTER these services are up — the agent's
# installer probes the manager URL during registration and bails if the
# manager isn't reachable yet.
case "$MODE" in
  1) SERVICES_TO_START=(llm-systems-alarm-engine llm-systems-manager) ;;
  2) SERVICES_TO_START=(llm-systems-alarm-engine llm-systems-manager) ;;
  3) SERVICES_TO_START=(llm-systems-manager) ;;
  4) SERVICES_TO_START=(llm-systems-alarm-engine) ;;
  *) SERVICES_TO_START=() ;;   # Modes 5 and 6 don't manage app units here
esac

STARTED_SERVICES=0

# InfluxDB is started by its own package postinst — verify rather than start.
case "$MODE" in
  1|6)
    banner "Verifying InfluxDB"
    if $SUDO systemctl is-active --quiet influxdb; then
      ok "influxdb active"
    else
      err "influxdb is not running — starting it"
      $SUDO systemctl start influxdb || true
      sleep 2
      if $SUDO systemctl is-active --quiet influxdb; then
        ok "influxdb started"
      else
        err "influxdb failed to start — recent log:"
        $SUDO journalctl -u influxdb -n 30 --no-pager 2>&1 | sed 's/^/    /'
      fi
    fi
    ;;
esac

banner "Start services now?"
if (( ${#SERVICES_TO_START[@]} > 0 )); then
  echo "  The following systemd units were installed and enabled but not started:"
  echo "    ${SERVICES_TO_START[*]}"
  echo
  START_NOW=""
  if [[ -t 0 ]]; then
    read -rp "  Start them now? [Y/n] " START_NOW
  else
    log "non-interactive — starting services by default (no prompt)."
  fi
  case "$(printf '%s' "${START_NOW:-y}" | tr '[:upper:]' '[:lower:]')" in
    n|no)
      log "leaving services stopped per operator choice"
      ;;
    *)
      for svc in "${SERVICES_TO_START[@]}"; do
        log "starting $svc"
        $SUDO systemctl start "$svc" || true
        # systemctl start can return 0 even when the unit crashed during
        # startup (the start command succeeded; the process died moments
        # later). Wait a beat, then verify the unit is actually active.
        sleep 2
        if $SUDO systemctl is-active --quiet "$svc"; then
          ok "$svc active"
        else
          err "$svc is not running — recent log:"
          $SUDO journalctl -u "$svc" -n 30 --no-pager 2>&1 | sed 's/^/    /'
          err "(full log: journalctl -u $svc -n 200 --no-pager)"
        fi
      done
      STARTED_SERVICES=1
      ;;
  esac
fi

# ── Local-agent MANAGER_URL ─────────────────────────────────────────────────
# The agent's --manager-url governs TWO things that look unrelated but aren't:
#   1. What address it dials the manager on.
#   2. What address it advertises back as its own (_advertise_host opens a UDP
#      socket "toward" MANAGER_URL and returns the kernel-chosen source IP).
# When --manager-url is loopback, the agent registers as 127.0.0.1 — which is
# correct for its outbound but breaks every browser-served URL pointing at
# the agent (SSE log tail, PTY, direct-to-agent calls) when the browser isn't
# on this host. Detect this host's primary LAN IP and prefer that; fall back
# to 127.0.0.1 only when no LAN address is configured.
PRIMARY_IP="$(detect_primary_ip)"
if [[ -n "${LLMSYS_PRIMARY_IP:-}" ]]; then
  ok "primary IP: $PRIMARY_IP (operator override)"
else
  log "primary IP: $PRIMARY_IP (override with --primary-ip ADDR if this is the wrong NIC)"
fi
_AGENT_DETECTED_IP="$PRIMARY_IP"
_LOCAL_MGR_URL="http://${_AGENT_DETECTED_IP}:5000"

# Sets AGENT_ENROLL_SECRET (passed as env, never argv) and adds the CA fingerprint to AGENT_CMD.
agent_enrollment_handoff() {
  local _cafp _ca="$LLMSYS_INSTALL_DIR/data/internal-ca.crt"
  AGENT_ENROLL_SECRET="$(read_toml_key enrollment_secret "$LLMSYS_INSTALL_DIR/config/llm-systems.toml")"
  [[ "$AGENT_ENROLL_SECRET" == '""' ]] && AGENT_ENROLL_SECRET=""
  AGENT_ENROLL_SECRET="${AGENT_ENROLL_SECRET:-${LLMSYS_ENROLLMENT_SECRET:-}}"
  if $SUDO test -f "$_ca" 2>/dev/null; then
    _cafp="$($SUDO openssl x509 -noout -fingerprint -sha256 -in "$_ca" 2>/dev/null | sed -E 's/.*=//' | tr -d ':' || true)"
    [[ -n "$_cafp" ]] && AGENT_CMD+=(--ca-fingerprint "$_cafp")
  fi
  return 0
}

# Copies agent/ from the source tree to a folder that only this run can change and the
# agent's user can read, and points AGENT_INSTALL_BIN at the installer in it.
AGENT_INSTALL_BIN=""
stage_agent_installer() {
  _AGENT_SRC_COPY="$(mktemp -d /tmp/llmsys-agent-src.XXXXXX)"
  tar -C "$REPO_SRC" --exclude=agent/venv --exclude=agent/data --exclude=agent/logs --exclude=agent/state \
      --exclude=agent/agent_config.yaml --exclude=__pycache__ -cf - agent \
    | tar -C "$_AGENT_SRC_COPY" --no-same-owner -xf -
  chmod -R a+rX,go-w "$_AGENT_SRC_COPY"
  AGENT_INSTALL_BIN="$_AGENT_SRC_COPY/agent/install/install.sh"
}

# offline_agent_hint MANAGER_URL — with --source local, names the agent installer that needs no internet.
offline_agent_hint() {
  [[ "${LLMSYS_SOURCE:-}" == local ]] || return 0
  warn "Without internet, run instead: sudo bash $REPO_SRC/agent/install/install.sh --manager-url $1"
}

# ── Mode 1: install the local agent now that the manager is up ─────────────
case "$MODE" in
1)
  banner "Mode 1 — Local agent"
  if [[ "$STARTED_SERVICES" != "1" ]]; then
    warn "Skipping agent install — manager wasn't started, agent registration would fail."
    warn "After you start the manager, run: bash <(curl -fsSL https://get.llmsysmanager.com/install.sh) --mode 5 -- --manager-url $_LOCAL_MGR_URL"
    offline_agent_hint "$_LOCAL_MGR_URL"
  else
    log "waiting for the manager to accept connections on http://127.0.0.1:5000"
    MANAGER_UP=0
    for _ in {1..30}; do
      if [[ "$(probe_url http://127.0.0.1:5000/api/agents)" =~ ^(200|401|403)$ ]]; then
        MANAGER_UP=1
        break
      fi
      sleep 1
    done
    if [[ "$MANAGER_UP" != "1" ]]; then
      warn "manager never came up on http://127.0.0.1:5000 — skipping agent install"
      warn "Diagnose with: sudo journalctl -u llm-systems-manager -n 100 --no-pager"
      warn "After fixing, run: bash <(curl -fsSL https://get.llmsysmanager.com/install.sh) --mode 5 -- --manager-url $_LOCAL_MGR_URL"
      offline_agent_hint "$_LOCAL_MGR_URL"
      MANAGER_UP_AGENT_INSTALL=0
    else
      MANAGER_UP_AGENT_INSTALL=1
    fi
    # --no-start so the agent installer enables the unit but does NOT
    # call `systemctl ... --now`. install.sh's own "Start the agent now?"
    # prompt below is the authoritative start gate; otherwise the
    # service was racing the prompt and starting before the operator
    # answered.
    stage_agent_installer
    AGENT_CMD=(bash "$AGENT_INSTALL_BIN"
               --manager-url "$_LOCAL_MGR_URL"
               --no-start)
    # Mode 1 installs everything on this host; if --user was passed to the
    # outer installer, the local agent runs as the same user. Operators
    # wanting a different agent user can still override via FORWARD_ARGS.
    [[ -n "$RUN_USER_OVERRIDE" ]] && AGENT_CMD+=(--user "$RUN_USER_OVERRIDE")
    agent_enrollment_handoff
    if (( ${#FORWARD_ARGS[@]} > 0 )); then
      AGENT_CMD+=("${FORWARD_ARGS[@]}")
    fi
    if [[ "$MANAGER_UP_AGENT_INSTALL" == "1" ]] && LLMSYS_ENROLLMENT_SECRET="$AGENT_ENROLL_SECRET" "${AGENT_CMD[@]}"; then
      ok "agent installed"
      if [[ -t 0 ]]; then
        read -rp "  Start the agent now? [Y/n] " START_AGENT
      else
        START_AGENT="y"
      fi
      case "$(printf '%s' "${START_AGENT:-y}" | tr '[:upper:]' '[:lower:]')" in
        n|no) log "leaving llm-systems-agent stopped" ;;
        *)
          if $SUDO systemctl start llm-systems-agent 2>/dev/null; then
            ok "llm-systems-agent started — approve it from the Admin tab in the dashboard"
          else
            warn "agent unit not yet present or failed to start — check 'journalctl -u llm-systems-agent -n 50'"
          fi
          ;;
      esac
    elif [[ "$MANAGER_UP_AGENT_INSTALL" == "1" ]]; then
      warn "Agent install failed — re-run manually with: bash <(curl -fsSL https://get.llmsysmanager.com/install.sh) --mode 5 -- --manager-url $_LOCAL_MGR_URL"
      offline_agent_hint "$_LOCAL_MGR_URL"
    fi
  fi
  ;;
esac

# ── Mode 3 only: tell the operator what to do with the AE TLS cert ────────
# On a manager-only (split) install the manager auto-issues ae-tls.{crt,key}
# at its first startup into its own data dir ($INSTALL_DIR/data — the runtime
# DATA_DIR), since the AE data dir doesn't exist on this host. Those files
# then need to land on the AE host. Until that copy happens, the AE fails to
# serve HTTPS and falls back to plain HTTP, which breaks the manager's https
# probe of the AE and forces agents to push metrics over plain HTTP (no TLS
# protection on the ingest token they're carrying).
case "$MODE" in
3)
  _MGR_AE_SRC="$LLMSYS_INSTALL_DIR/data"
  _AE_DEST="$LLMSYS_INSTALL_DIR/llm-systems-alarm-engine/data"
  _AE_HOST=""
  _live_toml="$LLMSYS_INSTALL_DIR/config/llm-systems.toml"
  if $SUDO test -f "$_live_toml"; then
    _AE_URL_RAW="$(read_toml_key alarm_engine_url "$_live_toml")"
    if [[ -n "$_AE_URL_RAW" ]]; then
      _AE_HOST="$(printf '%s' "$_AE_URL_RAW" | sed -E 's|^https?://([^:/]+).*|\1|')"
    fi
  fi
  _AE_HOST_FOR_HINT="${_AE_HOST:-<ae-host>}"
  banner "AE TLS cert — copy to the alarm-engine host"
  echo "  The manager issues the alarm-engine's TLS cert on its first startup."
  echo "  Once started, both files live on THIS (manager) host at:"
  echo "    $_MGR_AE_SRC/ae-tls.crt"
  echo "    $_MGR_AE_SRC/ae-tls.key"
  echo
  echo "  Copy them to the alarm-engine host ($_AE_HOST_FOR_HINT) at:"
  echo "    $_AE_DEST/"
  echo "  before the alarm engine can serve HTTPS. Until they do:"
  echo "    - AE falls back to plain HTTP on port 8081"
  echo "    - manager's https probe of the AE fails (admin tab → red dot)"
  echo "    - agents push metrics + their ingest_token over plain HTTP"
  echo
  echo "  Copy the files using whatever channel you have to that host"
  echo "  (scp from your workstation, ansible, manual paste — the files are"
  echo "  short PEM blobs, key is 0600 / cert is 0644). Then on $_AE_HOST_FOR_HINT:"
  echo "    sudo chown $LLMSYS_RUN_USER:$LLMSYS_RUN_GROUP $_AE_DEST/ae-tls.{crt,key}"
  echo "    sudo systemctl restart llm-systems-alarm-engine"
  echo
  ;;
esac

# ── Agent install offer (Modes 2/3/4/6 — Mode 1 already handled it) ───────
# Installing a local agent lets this host be monitored by the dashboard:
# CPU/RAM/disk/network metrics in real time, llama-server / LM Studio
# probes when those run here, log-watch + process watchlist alerts, and
# system-health cards visible to anyone with admin access. Without an
# agent the manager has no data for this host's row on the dashboard.
# Offer a local agent only for modes that don't already place one (Mode 1
# installs its own above; Mode 5 IS the agent installer) AND only when no
# agent is installed on this host yet.
_OFFER_AGENT=0
case "$MODE" in
  1|5) ;;
  *) [[ ! -f /etc/systemd/system/llm-systems-agent.service \
        && ! -d /opt/llm-systems-agent ]] && _OFFER_AGENT=1 ;;
esac
if (( _OFFER_AGENT )); then
  banner "Install a local agent on this host?"
  echo "  An agent reports this host's CPU/RAM/disk/network/GPU + any"
  echo "  llama-server / LM Studio activity back to the manager so it"
  echo "  shows up on the dashboard, in alarm rules, and in alerts."
  echo "  Without one, this host has no data on the dashboard."
  echo
  # Resolve the manager URL we'd point the agent at.
  AGENT_MGR_URL=""
  case "$MODE" in
    2|3) AGENT_MGR_URL="$_LOCAL_MGR_URL" ;;
    4|6)
      # No local manager — try to read manager_url from the live config
      # (Mode 4 sets [alarm_engine].manager_url; Mode 6 ships no TOML).
      # The TOML is mode 0600 owned by llmsys, so read it via $SUDO.
      _live_toml="$LLMSYS_INSTALL_DIR/config/llm-systems.toml"
      if $SUDO test -f "$_live_toml"; then
        AGENT_MGR_URL="$(read_toml_key manager_url "$_live_toml")"
      fi
      ;;
  esac
  PROCEED_AGENT=0
  if [[ -t 0 ]]; then
    # Default Yes — agents are how the host gets onto the dashboard. Skipping
    # is the unusual choice, so the empty-Enter reply now matches the common case.
    read -rp "  Install agent now? [Y/n] " _ans
    case "$(printf '%s' "${_ans:-y}" | tr '[:upper:]' '[:lower:]')" in
      n|no) PROCEED_AGENT=0 ;;
      *)    PROCEED_AGENT=1 ;;
    esac
  else
    log "non-TTY — skipping agent install offer"
  fi
  if (( PROCEED_AGENT )); then
    while :; do
      if [[ -z "$AGENT_MGR_URL" ]]; then
        read -rp "  Manager URL (e.g. http://192.0.2.10:5000): " _raw
      else
        read -rp "  Manager URL [$AGENT_MGR_URL]: " _raw
        _raw="${_raw:-$AGENT_MGR_URL}"
      fi
      _candidate="$(sanitize_url "$_raw" 5000)"
      _host="$(url_host "$_candidate")"
      _bad=0
      [[ -z "$_candidate" || -z "$_host" ]] && _bad=1
      [[ "$_host" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[xX]$ ]] && _bad=1
      if (( _bad )); then
        warn "  Manager URL is required (e.g. http://192.0.2.10:5000) — try again."
        AGENT_MGR_URL=""
        continue
      fi
      AGENT_MGR_URL="$_candidate"
      break
    done
    # Resolve the AE URL the same way: if [manager].alarm_engine_url is
    # in the live config (split install where Mode 3 wrote a remote URL
    # there), pass it explicitly so the agent doesn't fall back to
    # <manager-host>:8081 — which would point at this host's missing
    # AE on a split install.
    AGENT_AE_URL=""
    _live_toml="$LLMSYS_INSTALL_DIR/config/llm-systems.toml"
    if $SUDO test -f "$_live_toml" 2>/dev/null; then
      AGENT_AE_URL="$(read_toml_key alarm_engine_url "$_live_toml")"
    fi
    stage_agent_installer
    AGENT_CMD=(bash "$AGENT_INSTALL_BIN" --manager-url "$AGENT_MGR_URL")
    [[ -n "$AGENT_AE_URL" ]] && AGENT_CMD+=(--alarm-engine-url "$AGENT_AE_URL")
    # Same as Mode 1: when --user was given to the outer installer, the local
    # agent (if installed) runs under it too.
    [[ -n "$RUN_USER_OVERRIDE" ]] && AGENT_CMD+=(--user "$RUN_USER_OVERRIDE")
    # Mode 6 is a DB-only host — no inference runtime, no GPU/sensors
    # probing. Force system_only so the agent installer skips provider
    # auto-detect AND the Host hardware collectors prompts. Also enable the
    # InfluxDB disk probe: this host runs InfluxDB without a co-located AE,
    # so the agent is the only thing that can report InfluxDB disk usage
    # (system_only skips the auto-detect that would otherwise enable it).
    case "$MODE" in
      6) AGENT_CMD+=(--role system_only --enable-monitor-influxdb-disk) ;;
    esac
    agent_enrollment_handoff
    if [[ -f "$AGENT_INSTALL_BIN" ]]; then
      chmod +x "$AGENT_INSTALL_BIN" 2>/dev/null || true
      log "running agent installer — manager=$AGENT_MGR_URL${AGENT_AE_URL:+ alarm-engine=$AGENT_AE_URL}"
      LLMSYS_ENROLLMENT_SECRET="$AGENT_ENROLL_SECRET" "${AGENT_CMD[@]}" || warn "agent installer returned non-zero — review its output above"
    else
      err "agent installer missing at $AGENT_INSTALL_BIN — rerun mode 5 or"
      err "  ${AGENT_CMD[*]}"
    fi
  else
    log "skipped agent install — to install later:"
    log "  bash <(curl -fsSL https://get.llmsysmanager.com/install.sh) --mode 5 -- --manager-url ${AGENT_MGR_URL:-http://<manager-host>:5000}"
    offline_agent_hint "${AGENT_MGR_URL:-http://<manager-host>:5000}"
  fi
fi

# ── Final summary ───────────────────────────────────────────────────────────
banner "Install complete — health checks"
echo "  Probing now (services may still be warming up):"
PASS=0; FAIL=0
# Map "Manager" / "Alarm engine" / "InfluxDB" labels back to systemd unit
# names so we can inline a journal dump on probe failure — operators were
# seeing 'HTTP 000' with no context for what to do next.
_unit_for_label() {
  case "$1" in
    Manager*)   printf 'llm-systems-manager' ;;
    Alarm*)     printf 'llm-systems-alarm-engine' ;;
    InfluxDB*)  printf 'influxdb' ;;
    *) printf '' ;;
  esac
}
for entry in "${HEALTH_TARGETS[@]}"; do
  # shellcheck disable=SC2086
  read -r label url <<<"$entry"
  unit="$(_unit_for_label "$label")"
  # Empty 3rd arg: a release-tarball lib-common may still take a status column there.
  if report_service_health "$label" "$url" "" "$unit"; then
    PASS=$((PASS+1))
  else
    FAIL=$((FAIL+1))
    if [[ -n "$unit" ]]; then
      err "  $unit recent log:"
      $SUDO journalctl -u "$unit" -n 20 --no-pager 2>&1 | sed 's/^/      /'
    fi
  fi
done
echo

# ── Cleanup: remove staging tree + the launcher script in /tmp ─────────────
# Only purge when the install completed cleanly (every probed service
# passed its port + unit probe). On any failure, keep the staging tree
# around so the operator can poke at it without re-cloning.
if (( FAIL == 0 )); then
  banner "Cleanup"
  # Never delete an operator-supplied tree (--source local / local checkout).
  if [[ -d "$LLMSYS_CLONE_TMP" ]] \
     && { $_REPO_IS_STAGING || [[ "$LLMSYS_CLONE_TMP" != "$REPO_SRC" ]]; }; then
    $SUDO rm -rf "$LLMSYS_CLONE_TMP"
    ok "removed staging tree $LLMSYS_CLONE_TMP"
  fi
  # The install.sh launcher itself may have been curled into /tmp by the
  # one-liner — wipe it too so /tmp ends up free of repo artifacts.
  for stray in /tmp/install.sh /tmp/llm-systems-manager-install.sh; do
    if [[ -f "$stray" ]]; then
      $SUDO rm -f "$stray"
      ok "removed $stray"
    fi
  done
  # Belt-and-suspenders: scrub any dev artifacts that might still be under
  # the deployed tree (rsync excludes should already have stripped these,
  # but a stale earlier install could have leaked them). Includes the agent
  # install dir for Mode 1 / Mode 5 paths, cleaned as the user who owns it.
  for tree in "$LLMSYS_INSTALL_DIR" /opt/llm-systems-agent; do
    [[ -d "$tree" ]] || continue
    for art in .git .github .claude .gitignore .gitattributes; do
      $SUDO test -e "$tree/$art" || continue
      if [[ "$tree" == "$LLMSYS_INSTALL_DIR" ]]; then
        $SUDO rm -rf "$tree/$art"
      else
        LLMSYS_RUN_USER="$(stat -c %U "$tree")" as_run_user rm -rf "$tree/$art" || continue
      fi
      ok "scrubbed $tree/$art"
    done
  done
else
  warn "skipping /tmp cleanup — $FAIL service(s) failed health checks; staging at $LLMSYS_CLONE_TMP is preserved"
fi

# ── First admin sign-in ─────────────────────────────────────────────────────
# Runs the manager's admin password tool as the run user; prints nothing when absent.
admin_pw_tool() {
  local py="$LLMSYS_INSTALL_DIR/llm-systems-manager/venv/bin/python"
  local tool="$LLMSYS_INSTALL_DIR/llm-systems-manager/backend/admin_password.py"
  $SUDO test -x "$py" && $SUDO test -f "$tool" || return 0
  as_run_user "$py" "$tool" "$@" 2>/dev/null || true
}

# TEMP_ADMIN holds "<user> <password>" lines; ADMIN_RESET_PENDING=1 means the operator still has to run the tool.
TEMP_ADMIN=""; ADMIN_RESET_PENDING=0
case "$MODE" in
  1|2|3)
    case "$(admin_pw_tool status)" in
      empty)
        TEMP_ADMIN="$(admin_pw_tool reset --yes --porcelain)"
        [[ -n "$TEMP_ADMIN" ]] || ADMIN_RESET_PENDING=1
        ;;
      reset-required)
        warn "an admin account has no password it can sign in with. The password older releases shipped is no longer accepted."
        if [[ -t 0 ]]; then
          read -rp "  Replace it with a temporary password now? It is shown below. [Y/n] " _ans
          case "${_ans:-y}" in
            y|Y|yes|YES) TEMP_ADMIN="$(admin_pw_tool reset --yes --porcelain)" ;;
          esac
        fi
        [[ -n "$TEMP_ADMIN" ]] || ADMIN_RESET_PENDING=1
        ;;
    esac
    ;;
esac

# Prints the sign-in lines for the Next steps list.
signin_step() {
  local u p
  if [[ -n "$TEMP_ADMIN" ]]; then
    while read -r u p; do
      [[ -n "$p" ]] || continue
      echo "       Sign in as:           ${u}"
      echo "       Temporary password:   ${p}"
    done <<< "$TEMP_ADMIN"
    echo "       You set your own password at first sign-in. The temporary one is shown only here."
  elif (( ADMIN_RESET_PENDING )); then
    echo "       To sign in, create a temporary admin password first:"
    echo "         sudo ${LLMSYS_INSTALL_DIR}/llm-systems-manager/venv/bin/python ${LLMSYS_INSTALL_DIR}/llm-systems-manager/backend/admin_password.py reset"
  fi
}

# ── Closing banner ──────────────────────────────────────────────────────────
DASHBOARD_URL="http://${PRIMARY_IP}:5000/"

if (( FAIL == 0 )); then
  STATUS_TITLE="Installation complete"
  STATUS_LINE="All ${PASS} service(s) passed health checks."
else
  STATUS_TITLE="Installation finished with errors"
  STATUS_LINE="${FAIL} of $((PASS + FAIL)) service(s) failed health checks — see above."
fi

cat <<BANNER


  ╭───────────────────────────────────────────────────────────────────╮
  │                                                                   │
  │              L L M   S Y S T E M S   M A N A G E R                │
  │                                                                   │
  │$(printf '%*s%s%*s' $(( (67 - ${#STATUS_TITLE}) / 2 )) '' "$STATUS_TITLE" $(( (67 - ${#STATUS_TITLE} + 1) / 2 )) '')│
  │                                                                   │
  ╰───────────────────────────────────────────────────────────────────╯

         Mode  ·  ${MODE}
         Host  ·  $(hostname)  (${PRIMARY_IP})
         Result ·  ${STATUS_LINE}

BANNER

echo "  Next steps"
echo "  ─────────────────────────────────────────────────────────────────"
case "$MODE" in
  1)
    echo "    1. Open the dashboard:       ${DASHBOARD_URL}"
    signin_step
    echo "    2. Approve this host's agent from the Admin tab → Agents"
    echo "    3. Review configuration:     ${LLMSYS_INSTALL_DIR}/config/llm-systems.toml"
    echo "       (SMTP creds, InfluxDB tokens; file is mode 0600)"
    echo "    4. Installing agents elsewhere: the enrollment secret and CA fingerprint are on"
    echo "       Admin › Agents → Manage ▾ → Enrollment (also printed above by the config step)"
    ;;
  2)
    echo "    1. Open the dashboard:       ${DASHBOARD_URL}"
    signin_step
    echo "    2. Review configuration:     ${LLMSYS_INSTALL_DIR}/config/llm-systems.toml"
    echo "       (set real IPs, SMTP creds, InfluxDB tokens; file is mode 0600)"
    echo "    3. Installing agents elsewhere: the enrollment secret and CA fingerprint are on"
    echo "       Admin › Agents → Manage ▾ → Enrollment (also printed above by the config step)"
    ;;
  3)
    echo "    1. Open the dashboard:       ${DASHBOARD_URL}"
    signin_step
    echo "    2. Copy the alarm engine certificate to the alarm engine host (${_AE_HOST_FOR_HINT})."
    echo "       The manager issues it on its first start (see the AE TLS cert section above)."
    echo "         from here:   ${LLMSYS_INSTALL_DIR}/data/ae-tls.{crt,key}"
    echo "         to there:    ${LLMSYS_INSTALL_DIR}/llm-systems-alarm-engine/data/"
    echo "         then there:  sudo chown ${LLMSYS_RUN_USER}:${LLMSYS_RUN_GROUP} ${LLMSYS_INSTALL_DIR}/llm-systems-alarm-engine/data/ae-tls.{crt,key}"
    echo "                      sudo systemctl restart llm-systems-alarm-engine"
    echo "    3. Confirm the remote alarm-engine URL set in [manager].alarm_engine_url"
    echo "    4. Review configuration:     ${LLMSYS_INSTALL_DIR}/config/llm-systems.toml"
    echo "    5. Installing agents elsewhere: the enrollment secret and CA fingerprint are on"
    echo "       Admin › Agents → Manage ▾ → Enrollment (also printed above by the config step)"
    ;;
  4)
    # Pull the manager host out of [alarm_engine].manager_url so the scp
    # example points the operator at the right machine.
    _MGR_HOST_FOR_HINT=""
    _live_toml_hint="$LLMSYS_INSTALL_DIR/config/llm-systems.toml"
    if $SUDO test -f "$_live_toml_hint" 2>/dev/null; then
      _MGR_URL_RAW="$(read_toml_key manager_url "$_live_toml_hint")"
      _MGR_HOST_FOR_HINT="$(printf '%s' "$_MGR_URL_RAW" | sed -E 's|^https?://([^:/]+).*|\1|')"
    fi
    _MGR_HOST_FOR_HINT="${_MGR_HOST_FOR_HINT:-<manager-host>}"
    echo "    1. Review configuration:     ${LLMSYS_INSTALL_DIR}/config/llm-systems.toml"
    echo "       (SMTP creds, InfluxDB host + tokens; file is mode 0600)"
    echo "    2. Uncomment [alarm_engine].ingest_token AND .management_token in"
    echo "       this file, then copy the SAME values into the matching keys on"
    echo "       the manager host. Restart BOTH services afterwards:"
    echo "         here:        sudo systemctl restart llm-systems-alarm-engine"
    echo "         on manager:  sudo systemctl restart llm-systems-manager"
    echo "    3. Copy the AE TLS cert + key FROM THE MANAGER HOST to this host."
    echo "       The manager issues them on its first startup; they live on the"
    echo "       manager at:"
    echo "         ${LLMSYS_INSTALL_DIR}/data/ae-tls.{crt,key}"
    echo "       Drop them here at (use whatever channel works for you —"
    echo "       manual paste, scp from your workstation, ansible, etc.):"
    echo "         ${LLMSYS_INSTALL_DIR}/llm-systems-alarm-engine/data/"
    echo "       Then on this host:"
    echo "         sudo chown ${LLMSYS_RUN_USER}:${LLMSYS_RUN_GROUP} ${LLMSYS_INSTALL_DIR}/llm-systems-alarm-engine/data/ae-tls.{crt,key}"
    echo "         sudo systemctl restart llm-systems-alarm-engine"
    ;;
  6)
    echo "    1. Probe InfluxDB:           curl -fsS http://${PRIMARY_IP}:8086/health"
    echo "    2. Verify you recorded the credentials printed above —"
    echo "       they are NOT saved anywhere on this host."
    echo "    3. On the alarm-engine host, set [influxdb] host/port and"
    echo "       [influxdb.tokens].metrics / .metrics_rollup / .admin from"
    echo "       the values you recorded."
    ;;
esac
echo
echo "  Operations"
echo "  ─────────────────────────────────────────────────────────────────"
if (( ${#SERVICES_TO_START[@]} > 0 )); then
  echo "    Status:     sudo systemctl status ${SERVICES_TO_START[*]}"
  echo "    Logs:       sudo journalctl -u ${SERVICES_TO_START[0]} -f"
fi
echo "    Uninstall:  sudo bash ${LLMSYS_INSTALL_DIR}/tools/installer/install.sh --uninstall"
echo
echo "  Documentation"
echo "  ─────────────────────────────────────────────────────────────────"
echo "    Repository:       github.com/llmsyscore/llm-systems-manager"
echo

_TELEMETRY_DONE=1
if [[ "$MODE" != "6" && ! -e "$LLMSYS_INSTALL_DIR/data" ]]; then
  $SUDO install -d -m 0750 -o "$LLMSYS_RUN_USER" -g "$LLMSYS_RUN_GROUP" "$LLMSYS_INSTALL_DIR/data" 2>/dev/null || true
fi
_tele_root="$(telemetry_pick_root "$LLMSYS_INSTALL_DIR" "$REPO_SRC" || true)"
if (( FAIL == 0 )); then
  [[ -n "$_tele_root" ]] && telemetry_report_as_user "$LLMSYS_RUN_USER" install script "$MODE" ok \
    "$LLMSYS_INSTALL_DIR/data" "$_TELEMETRY_VERSION" "$_tele_root"
  if (( ${LLMSYS_WARN_COUNT:-0} > 0 )); then
    ok "Installation succeeded; ${LLMSYS_WARN_COUNT} [WARN] line(s) above worth a look."
  else
    ok "Installation succeeded."
  fi
else
  [[ -n "$_tele_root" ]] && telemetry_report_as_user "$LLMSYS_RUN_USER" install script "$MODE" "failed:health_checks" \
    "$LLMSYS_INSTALL_DIR/data" "$_TELEMETRY_VERSION" "$_tele_root"
  err "Installation completed with ${FAIL} failed health check(s)."
  exit 1
fi
