#!/usr/bin/env bash
# shellcheck disable=SC2317,SC2119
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
_INSTALL_SH_REVISION=20270101002

# >>> llmsys ui block — same text in lib-common.sh and install.sh; bash 3.2 safe
# shellcheck disable=SC2034
LLMSYS_UI_API=1
: "${LLMSYS_WARN_COUNT:=0}"
: "${_UI_N:=0}"
# File descriptors 8 and 7 hold the run's own stdout and stderr while a step is captured.

# _ui_dir_ok — true when LLMSYS_UI_DIR is this run's private folder.
_ui_dir_ok() {
  [[ -n "${LLMSYS_UI_DIR:-}" && -d "$LLMSYS_UI_DIR" && ! -L "$LLMSYS_UI_DIR" && -O "$LLMSYS_UI_DIR" \
     && -f "$LLMSYS_UI_DIR/log" ]] && { : >&8; } 2>/dev/null
}
if ! _ui_dir_ok; then
  export LLMSYS_UI_MODE=verbose LLMSYS_UI_DIR="" LLMSYS_UI_CAPTURE=""
fi

# _ui_style FD — sets the colors (_C*) and symbols (_S*) that suit FD.
_ui_style() {
  _CR=""; _CG=""; _CY=""; _CB=""; _CD=""; _CH=""; _C0=""
  _SO="+"; _SE="x"; _SD="-"; _SL="|"; _SR="-"
  if [[ -t "$1" && -z "${NO_COLOR:-}" && "${TERM:-dumb}" != "dumb" ]]; then
    _CR=$'\033[31m'; _CG=$'\033[32m'; _CY=$'\033[33m'; _CB=$'\033[34m'
    _CD=$'\033[2m'; _CH=$'\033[1m'; _C0=$'\033[0m'
  fi
  case "${LC_ALL:-${LC_CTYPE:-${LANG:-}}}" in
    *[Uu][Tt][Ff]-8*|*[Uu][Tt][Ff]8*) _SO="✓"; _SE="✗"; _SD="·"; _SL="│"; _SR="─" ;;
  esac
}

# _ui_line FD KIND TEXT — one message line: a symbol on a terminal, a word elsewhere.
_ui_line() {
  local fd="$1" kind="$2"
  shift 2
  if [[ -t "$fd" ]]; then
    _ui_style "$fd"
    case "$kind" in
      ok)   printf '  %s%s%s %s\n' "$_CG" "$_SO" "$_C0" "$*" ;;
      warn) printf '  %s!%s %s\n' "$_CY" "$_C0" "$*" ;;
      err)  printf '  %s%s%s %s\n' "$_CR" "$_SE" "$_C0" "$*" ;;
      *)    printf '  %s%s %s%s\n' "$_CD" "$_SD" "$*" "$_C0" ;;
    esac >&"$fd"
  else
    case "$kind" in
      ok) kind="OK   " ;; warn) kind="WARN " ;; err) kind="ERROR" ;; *) kind="INFO " ;;
    esac
    printf '%s %s\n' "$kind" "$*" >&"$fd"
  fi
}
log()  { _ui_line 1 info "$*"; }
ok()   { _ui_line 1 ok "$*"; }
err()  { _ui_line 2 err "$*"; }
die()  { err "$*"; exit 1; }
# LLMSYS_WARN_COUNT counts this script's warnings; the run's warnings file holds everyone's.
warn() {
  LLMSYS_WARN_COUNT=$((LLMSYS_WARN_COUNT+1))
  [[ -z "${LLMSYS_UI_DIR:-}" ]] || printf '%s\n' "$*" >> "$LLMSYS_UI_DIR/warns"
  _ui_line 2 warn "$*"
}

# ui_heading TITLE — a section heading on stdout.
ui_heading() {
  local title="$1" rule="" i
  _ui_style 1
  for ((i=${#title}; i<68; i++)); do rule+="$_SR"; done
  if [[ -t 1 ]]; then
    printf '\n  %s%s%s %s%s%s\n' "$_CB" "$title" "$_C0" "$_CD" "$rule" "$_C0"
  else
    printf '\n%s%s %s\n' "$_SR" "$_SR" "$title"
  fi
}

# banner TITLE — names the stage for failure reports; inside a captured step it labels the live line.
banner() {
  # shellcheck disable=SC2034
  LLMSYS_STAGE="$*"
  if [[ "${LLMSYS_UI_CAPTURE:-}" == "1" ]]; then
    printf '%s' "${1##*— }" > "$LLMSYS_UI_DIR/label"
    printf '\n-- %s\n' "$1"
  else
    ui_heading "$1"
  fi
}

# ui_init [--verbose] — starts the run's display: live on a terminal, plain elsewhere, verbose on request.
ui_init() {
  local f size
  LLMSYS_UI_DIR="$(mktemp -d "${TMPDIR:-/tmp}/llmsys-ui.XXXXXX")" || die "could not create a temporary folder"
  chmod 0700 "$LLMSYS_UI_DIR"
  for f in log label warns notes steps; do (umask 077; : > "$LLMSYS_UI_DIR/$f"); done
  exec 8>&1 7>&2
  if [[ "${1:-}" == "--verbose" || "${LLMSYS_VERBOSE:-0}" == "1" ]]; then LLMSYS_UI_MODE=verbose
  elif [[ -t 1 && "${TERM:-dumb}" != "dumb" ]]; then LLMSYS_UI_MODE=live
  else LLMSYS_UI_MODE=plain; fi
  LLMSYS_UI_COLS=80; LLMSYS_UI_ROWS=24
  if [[ "$LLMSYS_UI_MODE" == live ]]; then
    size="$(stty size 2>/dev/null <&8 || true)"
    if [[ "$size" =~ ^([1-9][0-9]*)\ ([1-9][0-9]*)$ ]]; then
      LLMSYS_UI_ROWS="${BASH_REMATCH[1]}"; LLMSYS_UI_COLS="${BASH_REMATCH[2]}"
    fi
  fi
  LLMSYS_UI_CAPTURE=""
  _UI_OWNER=$$
  export LLMSYS_UI_MODE LLMSYS_UI_DIR LLMSYS_UI_CAPTURE LLMSYS_UI_COLS LLMSYS_UI_ROWS
}

# ui_steps TITLE... — the steps this run will show, in order.
ui_steps() {
  _UI_N=0; _UI_TOTAL=$#
  printf '%s\n' "$@" > "$LLMSYS_UI_DIR/steps"
}

_ui_time() { if (( $1 < 60 )); then printf '%ss' "$1"; else printf '%sm %02ds' $(($1/60)) $(($1%60)); fi; }

# _ui_pending N — lists the steps after N under the live line, then returns the cursor to that line.
_ui_pending() {
  local n="$1" total=0 left=0 t
  while IFS= read -r t; do total=$((total+1)); done < "$LLMSYS_UI_DIR/steps"
  (( total - n > 0 && total - n + 4 < LLMSYS_UI_ROWS )) || return 0
  _ui_style 8
  while IFS= read -r t; do
    left=$((left+1))
    (( left > n )) || continue
    printf '\n  %s%s  %s/%s  %s%s' "$_CD" "$_SD" "$left" "$total" "$t" "$_C0"
  done < "$LLMSYS_UI_DIR/steps" >&8
  printf '\033[%sA\r' $((total-n)) >&8
}

# _ui_ticker PID N TOTAL TITLE — redraws the live line until stopped or PID is gone.
_ui_ticker() {
  local pid="$1" n="$2" total="$3" title="$4" i=0 label frames w room t0=$SECONDS was_held=1 pad
  _ui_style 8
  if [[ "$_SD" == "·" ]]; then frames=(⠋ ⠙ ⠹ ⠸ ⠼ ⠴ ⠦ ⠧ ⠇ ⠏); else frames=("-" "\\" "|" "/"); fi
  while kill -0 "$pid" 2>/dev/null && [[ -d "$LLMSYS_UI_DIR" ]]; do
    if [[ -e "$LLMSYS_UI_DIR/hold" ]]; then
      was_held=1
    else
      (( was_held )) && { printf '\033[J' >&8; _ui_pending "$n"; was_held=0; }
      label=""; IFS= read -r label < "$LLMSYS_UI_DIR/label" || true
      room=$((LLMSYS_UI_COLS - 22)); (( room > 46 )) && room=46
      w=$((room - ${#title} - 1)); (( w < 0 )) && w=0
      label="${label:0:w}"
      pad=$((room - ${#title} - ${#label})); (( pad < 1 )) && pad=1
      printf '\r\033[K  %s%s%s  %s/%s  %s%s%s  %s%s%*s%s%s' "$_CB" "${frames[i % ${#frames[@]}]}" "$_C0" \
        "$n" "$total" "$_CH" "$title" "$_C0" "$_CD" "$label" "$pad" "" "$(_ui_time $((SECONDS-t0)))" "$_C0" >&8
    fi
    i=$((i+1))
    if (( i % 300 == 0 && EUID != 0 )) && [[ -n "${SUDO:-}" ]]; then sudo -n -v 2>/dev/null || true; fi
    sleep 0.2 8>&- 7>&-
  done
}
_ui_ticker_stop() {
  [[ -n "${_UI_TICKER:-}" ]] || return 0
  kill "$_UI_TICKER" 2>/dev/null || true
  wait "$_UI_TICKER" 2>/dev/null || true
  _UI_TICKER=""
  printf '\r\033[J' >&8
}

# ui_begin TITLE — starts a step; its output goes to the log unless the run is verbose.
ui_begin() {
  _UI_N=$((_UI_N+1)); _UI_OPEN="$1"; _UI_T0=$SECONDS
  if [[ "$LLMSYS_UI_MODE" == verbose ]]; then ui_heading "[$_UI_N/$_UI_TOTAL] $1"; return 0; fi
  : > "$LLMSYS_UI_DIR/label"
  printf '\n== [%s/%s] %s\n' "$_UI_N" "$_UI_TOTAL" "$1" >> "$LLMSYS_UI_DIR/log"
  _UI_OFFSET=$(($(wc -c < "$LLMSYS_UI_DIR/log")))
  if [[ "$LLMSYS_UI_MODE" == live ]]; then
    _ui_ticker "$$" "$_UI_N" "$_UI_TOTAL" "$1" >/dev/null 2>&1 </dev/null &
    _UI_TICKER=$!
  else
    printf '[%s/%s] %s ... ' "$_UI_N" "$_UI_TOTAL" "$1" >&8
  fi
  export LLMSYS_UI_CAPTURE=1
  exec >> "$LLMSYS_UI_DIR/log" 2>&1
}

# ui_stream TITLE — starts a step that shows its output.
ui_stream() {
  _UI_N=$((_UI_N+1)); _UI_OPEN="$1"; _UI_T0=$SECONDS
  ui_heading "[$_UI_N/$_UI_TOTAL] $1"
}

# _ui_restore — ends the capture and the live line.
_ui_restore() {
  if [[ "${LLMSYS_UI_CAPTURE:-}" == "1" ]]; then exec >&8 2>&7; fi
  _UI_WAS_CAPTURED="${LLMSYS_UI_CAPTURE:-}"
  export LLMSYS_UI_CAPTURE=""
  _ui_ticker_stop
}

# _ui_step_line COLOR SYMBOL [DETAIL] — the closing line of a step.
_ui_step_line() {
  local detail="${3:-}" pad took
  took="$(_ui_time $((SECONDS-_UI_T0)))"
  pad=$((48 - ${#_UI_OPEN} - ${#detail})); (( pad < 1 )) && pad=1
  printf '  %s%s%s  %s/%s  %s%s%s%*s%s%s\n' "$1" "$2" "$_C0" "$_UI_N" "$_UI_TOTAL" "$_UI_OPEN" \
    "$_CD" "${detail:+  $detail}" "$pad" "" "$took" "$_C0"
}

# ui_end [DETAIL] — marks the open step as done.
ui_end() {
  _ui_restore
  _ui_style 1
  if [[ "$LLMSYS_UI_MODE" == live ]]; then
    _ui_step_line "$_CG" "$_SO" "${1:-}"
  elif [[ "$_UI_WAS_CAPTURED" == "1" ]]; then
    printf 'ok (%s)%s\n' "$(_ui_time $((SECONDS-_UI_T0)))" "${1:+ $1}"
  fi
  _UI_OPEN=""
}

# _ui_hold / _ui_release — pause the live line around a question; _ui_fd is where questions go.
_ui_hold() {
  _ui_fd=2
  [[ "${LLMSYS_UI_CAPTURE:-}" == "1" ]] || return 0
  _ui_fd=8
  : > "$LLMSYS_UI_DIR/hold"
  if [[ "$LLMSYS_UI_MODE" == live ]]; then sleep 0.5; printf '\r\033[J' >&8; else printf '\n' >&8; fi
}
_ui_release() {
  if [[ "${LLMSYS_UI_CAPTURE:-}" == "1" ]]; then rm -f "$LLMSYS_UI_DIR/hold"; fi
}
_ui_prompt() {
  _ui_style "$_ui_fd"
  printf '  %s?%s %s%s%s%s: ' "$_CB" "$_C0" "$1" "$_CD" "${2:+ ($2)}" "$_C0" >&"$_ui_fd"
}
_ui_no_answer() {
  printf '\n' >&"$_ui_fd"
  _ui_line "$_ui_fd" err "No answer received."
  _ui_release
  exit 1
}

# ui_ask VAR PROMPT DEFAULT [VALIDATOR] — VALIDATOR prints why a value is refused and returns non-zero.
ui_ask() {
  local _ui_a _ui_m
  if [[ ! -t 0 ]]; then printf -v "$1" '%s' "$3"; return 0; fi
  _ui_hold
  while :; do
    _ui_prompt "$2" "$3"
    read -r _ui_a || _ui_no_answer
    _ui_a="${_ui_a:-$3}"
    if [[ -z "${4:-}" ]] || _ui_m="$("$4" "$_ui_a")"; then break; fi
    _ui_line "$_ui_fd" warn "$_ui_m"
  done
  _ui_release
  printf -v "$1" '%s' "$_ui_a"
}

# ui_secret VAR PROMPT [HINT] [VALIDATOR] — like ui_ask, without showing what is typed.
ui_secret() {
  local _ui_a _ui_m
  if [[ ! -t 0 ]]; then printf -v "$1" '%s' ""; return 0; fi
  _ui_hold
  while :; do
    _ui_prompt "$2" "${3:-}"
    IFS= read -rs _ui_a || _ui_no_answer
    printf '\n' >&"$_ui_fd"
    if [[ -z "${4:-}" ]] || _ui_m="$("$4" "$_ui_a")"; then break; fi
    _ui_line "$_ui_fd" warn "$_ui_m"
  done
  _ui_release
  printf -v "$1" '%s' "$_ui_a"
}

# ui_confirm PROMPT y|n — returns 0 for yes; without a terminal it returns the default.
ui_confirm() {
  local _ui_a _ui_hint="y/N"
  [[ "$2" == "y" ]] && _ui_hint="Y/n"
  if [[ ! -t 0 ]]; then [[ "$2" == "y" ]]; return; fi
  _ui_hold
  while :; do
    _ui_prompt "$1" "$_ui_hint"
    read -r _ui_a || _ui_no_answer
    _ui_a="$(printf '%s' "${_ui_a:-$2}" | tr '[:upper:]' '[:lower:]')"
    case "$_ui_a" in y|yes|n|no) break ;; esac
    _ui_line "$_ui_fd" warn "Answer y or n."
  done
  _ui_release
  [[ "$_ui_a" == y* ]]
}

# ui_note TITLE — shows stdin to the operator at the end of the run, or now when nothing is captured; never logged.
ui_note() {
  local body
  body="$(cat)"
  if [[ "${LLMSYS_UI_MODE:-verbose}" == verbose ]]; then
    ui_heading "$1"
    printf '%s\n' "$body"
  else
    printf '\n  -- %s\n%s\n' "$1" "$body" >> "$LLMSYS_UI_DIR/notes"
  fi
}
# ui_notes — prints the notes that have not been shown yet.
ui_notes() {
  [[ -s "${LLMSYS_UI_DIR:-/nonexistent}/notes" ]] || return 0
  cat "$LLMSYS_UI_DIR/notes"
  : > "$LLMSYS_UI_DIR/notes"
}

# ui_warnings — lists every warning of the run; indented ones continue the line above.
ui_warnings() {
  local w
  [[ -s "${LLMSYS_UI_DIR:-/nonexistent}/warns" ]] || return 0
  ui_heading "Needs attention"
  _ui_style 1
  while IFS= read -r w; do
    [[ -n "${w//[[:space:]]/}" ]] || continue
    if [[ "$w" == " "* ]]; then printf '    %s\n' "${w#"${w%%[![:space:]]*}"}"
    elif [[ -t 1 ]]; then printf '  %s!%s %s\n' "$_CY" "$_C0" "$w"
    else printf 'WARN  %s\n' "$w"; fi
  done < "$LLMSYS_UI_DIR/warns"
}

# _ui_save_log — keeps the log at its usual place (root only); LLMSYS_UI_SAVED is where it ended up.
_ui_save_log() {
  local dest="${LLMSYS_INSTALL_LOG:-/var/log/llm-systems-install.log}" as=(sudo -n)
  LLMSYS_UI_SAVED=""
  [[ -s "$LLMSYS_UI_DIR/log" ]] || return 0
  (( EUID == 0 )) && as=(env)
  if [[ ! -f "$dest" ]] || "${as[@]}" mv -f "$dest" "$dest.1" 2>/dev/null; then
    if "${as[@]}" install -m 0600 "$LLMSYS_UI_DIR/log" "$dest" 2>/dev/null; then LLMSYS_UI_SAVED="$dest"; return 0; fi
  fi
  dest="$(mktemp "${TMPDIR:-/tmp}/llm-systems-install.XXXXXX")" || return 0
  cat "$LLMSYS_UI_DIR/log" > "$dest" && LLMSYS_UI_SAVED="$dest"
}

# _ui_step_output — what the open step wrote: its last lines on a live display, all of it elsewhere.
_ui_step_output() {
  [[ "$_UI_WAS_CAPTURED" == "1" ]] || return 0
  sleep 0.2
  printf '\n'
  if [[ "$LLMSYS_UI_MODE" == live ]]; then
    tail -c "+$((_UI_OFFSET+1))" "$LLMSYS_UI_DIR/log" | tail -n 15 | sed "s/^/  $_SL /"
  else
    tail -c "+$((_UI_OFFSET+1))" "$LLMSYS_UI_DIR/log"
  fi
}

# ui_fail [MESSAGE] — marks the open step as failed and shows its output; the run goes on.
# shellcheck disable=SC2120
ui_fail() {
  _ui_restore
  _ui_style 1
  if [[ "$LLMSYS_UI_MODE" == live ]]; then _ui_step_line "$_CR" "$_SE"
  elif [[ "$_UI_WAS_CAPTURED" == "1" ]]; then printf 'failed (%s)\n' "$(_ui_time $((SECONDS-_UI_T0)))"; fi
  printf '\n'
  err "${1:-$_UI_OPEN could not be finished.}"
  _ui_step_output
  _UI_OPEN=""
}

# ui_exit RC — closes the display: an unfinished step, notes not shown yet, and the log.
ui_exit() {
  local rc="$1" open="${_UI_OPEN:-}"
  [[ "${_UI_OWNER:-}" == "$$" ]] && _ui_dir_ok || return 0
  _UI_OWNER=""
  trap '' INT PIPE
  set +e
  rm -f "$LLMSYS_UI_DIR/answers"
  if [[ "$rc" == 0 || -z "$open" ]]; then
    _ui_restore
  elif [[ "$rc" == 130 ]]; then
    _UI_WAS_CAPTURED=""
    _ui_restore
    _ui_style 1
    printf '\n'
    err "Cancelled during: $open"
  else
    # shellcheck disable=SC2119
    ui_fail
    printf '\n  Fix the problem above, then run the installer again. Finished steps are safe to repeat.\n'
  fi
  ui_notes
  _ui_save_log
  if [[ -n "$LLMSYS_UI_SAVED" ]]; then printf '\n  Full log   %s\n' "$LLMSYS_UI_SAVED"; fi
  rm -rf "$LLMSYS_UI_DIR"
}

# ui_reset — drops the display before another script takes over.
ui_reset() {
  [[ -n "${_UI_OWNER:-}" ]] || return 0
  _UI_OWNER=""
  _ui_ticker_stop
  rm -rf "$LLMSYS_UI_DIR"
  exec 8>&- 7>&-
  export LLMSYS_UI_MODE=verbose LLMSYS_UI_DIR="" LLMSYS_UI_CAPTURE=""
}
# <<< llmsys ui block

# Names used before lib-common.sh is loaded.
_b_ok()   { ok "$@"; }
_b_log()  { log "$@"; }
_b_warn() { warn "$@"; }
_b_err()  { err "$@"; }
_b_die()  { die "$@"; }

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
VERBOSE=0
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
    --verbose) VERBOSE=1; shift ;;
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
  --verbose       Show the full output of every step on screen instead of one
                  line per step. Env: LLMSYS_VERBOSE=1. Without it the full
                  output is in /var/log/llm-systems-install.log.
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

# Start the display; the traps are replaced once there is more to clean up.
[[ "${LLMSYS_VERBOSE:-0}" == "1" ]] && VERBOSE=1
if (( VERBOSE )); then export LLMSYS_VERBOSE=1; fi
ui_init
trap 'ui_exit $?' EXIT
trap 'exit 130' INT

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

# ── OS check ────────────────────────────────────────────────────────────────
OS_KERNEL="$(uname -s)"
case "$OS_KERNEL" in
  Linux)  OS=linux ;;
  Darwin) OS=macos ;;
  *) _b_die "Unsupported OS: $OS_KERNEL (Linux / macOS only)" ;;
esac

AGENT_DIR="${LLMSYS_AGENT_DIR:-/opt/llm-systems-agent}"
AGENT_UNIT="${LLMSYS_AGENT_UNIT:-/etc/systemd/system/llm-systems-agent.service}"
# _menu_installed — what this machine already has, or nothing.
_menu_installed() {
  local root="${LLMSYS_INSTALL_DIR:-/opt/llm-systems-manager}" v=""
  if [[ -d "$root/llm-systems-manager" || -d "$root/llm-systems-alarm-engine" ]]; then
    [[ -r "$root/RELEASE" ]] && IFS= read -r v < "$root/RELEASE"
    if [[ "$v" =~ ^v[0-9][0-9A-Za-z.-]*$ ]]; then echo "$v is installed"; else echo "already installed here"; fi
  elif [[ -d "$AGENT_DIR" ]]; then
    echo "the agent is installed"
  fi
}
if [[ "$OS" == "macos" ]]; then _OS_NAME="macOS $(sw_vers -productVersion 2>/dev/null || true)"
else _OS_NAME="$(. /etc/os-release 2>/dev/null && printf '%s' "${PRETTY_NAME:-}" || true)"; fi
_INSTALLED="$(_menu_installed || true)"
_ui_style 1
printf '\n  %sLLM Systems Manager%s  %sinstaller%s%s\n' "$_CH" "$_C0" "$_CD" "${LLMSYS_RELEASE_TAG:+ $_SD $LLMSYS_RELEASE_TAG}" "$_C0"
printf '  %s%s %s %s %s %s%s\n\n' "$_CD" "${_OS_NAME:-Linux}" "$_SD" "$(hostname 2>/dev/null || uname -n)" "$_SD" "${_INSTALLED:-nothing installed yet}" "$_C0"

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
      _b_log "these are installed with apt-get: ${NEEDED[*]}"
      case "$(ui_confirm "Install with apt-get now?" y && echo y)" in
        y)
          SUDO=""; [[ $EUID -ne 0 ]] && SUDO="sudo"
          # Wait for another apt/dpkg process (first-boot updates) instead of failing at once.
          _B_APT_LOCK=(-o "DPkg::Lock::Timeout=${LLMSYS_APT_LOCK_TIMEOUT:-300}")
          if have fuser && $SUDO fuser /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/lib/apt/lists/lock >/dev/null 2>&1; then
            printf '  waiting for another package manager to finish (up to %ss)…\n' "${LLMSYS_APT_LOCK_TIMEOUT:-300}"
          fi
          $SUDO apt-get update -qq "${_B_APT_LOCK[@]}"
          # Record the update in the per-run stamp so sub-installers skip theirs.
          LLMSYS_APT_STAMP="$(mktemp -t llmsys-apt-updated.XXXXXX)"
          trap '_rc=$?; rm -f "${LLMSYS_APT_STAMP:-}"; ui_exit "$_rc"' EXIT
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
    case "$(ui_confirm "Install with dnf now?" y && echo y)" in
      y)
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

# Python version check
if ! python3 -I - <<'PY' >/dev/null 2>&1
import sys
sys.exit(0 if sys.version_info >= (3, 11) else 1)
PY
then
  [[ "$OS" != "macos" ]] || _b_die "python3 >= 3.11 is required (have $(python3 --version 2>&1)). With Homebrew: brew install python3"
  _b_die "python3 >= 3.11 is required (have $(python3 --version 2>&1)) — on EL9 (python3 is 3.9) use the .rpm package, which installs python3.11 itself"
fi
_b_ok "this machine has what the installer needs ($(python3 --version 2>&1))"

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
      _MENU_DEFAULT=1
      [[ "$OS" == "macos" ]] && _MENU_DEFAULT=5
      [[ -n "$_INSTALLED" ]] && _MENU_DEFAULT=7
      _menu_row() { printf '   %s%s%s  %-20s %s%s%s\n' "$_CB" "$1" "$_C0" "$2" "$_CD" "$3" "$_C0"; }
      # _menu_choice VALUE — refuses anything that isn't on the menu or doesn't run on this system.
      _menu_choice() {
        case "$1" in
          [1-9]) ;;
          *) echo "$1 isn't on the list. Enter a number from 1 to 9."; return 1 ;;
        esac
        if [[ "$OS" == "macos" && "$1" == [12346] ]]; then
          echo "$1 needs Linux. On a Mac, choose 5 for the agent, or install the dashboard with Homebrew."; return 1
        fi
      }
      ui_heading "Install"
      _ui_style 1
      _menu_row 1 "Full system"       "everything on this machine  (recommended)"
      _menu_row 2 "Manager + alarms"  "you already have InfluxDB"
      _menu_row 3 "Manager only"      "the dashboard"
      _menu_row 4 "Alarm engine only" "for a separate alarm machine"
      _menu_row 5 "Agent only"        "add this machine to an existing manager"
      _menu_row 6 "InfluxDB only"     "for a separate database machine"
      [[ "$OS" == "macos" ]] && printf '      %sOn a Mac only 5 can be installed here; the others need Linux.%s\n' "$_CD" "$_C0"
      ui_heading "Already installed"
      _ui_style 1
      _menu_row 7 "Update" ""
      _menu_row 8 "Uninstall" ""
      echo
      _menu_row 9 "Quit" ""
      echo
      ui_ask MODE "Choose 1-9" "$_MENU_DEFAULT" _menu_choice
      _MODE_FROM_MENU=1
      echo
      ;;
  esac

  case "$MODE" in
    1|2|3|4|5|6) _b_ok "Selected mode $MODE" ;;
    7) _b_ok "Selected mode 7 — update installed system"; UPDATE=1 ;;
    8) _b_ok "Selected mode 8 — uninstall"; UNINSTALL=1 ;;
    9) _b_log "Quit selected — nothing was changed."; exit 0 ;;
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
        ui_reset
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
      # Anything but yes keeps the release the operator named.
      _ans="$(_ui_no_answer() { echo >&2; exit 1; }; _a=""; ui_ask _a "Install the latest ($_latest_tag) instead?" "Y/n"; printf '%s' "$_a")" || _ans=n
      case "$(printf '%s' "$_ans" | tr '[:upper:]' '[:lower:]')" in
        y/n|y|yes) export LLMSYS_RELEASE_TAG="$_latest_tag"; _b_ok "installing the latest release, $_latest_tag" ;;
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
  ui_reset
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
  LLMSYS_UI_DIR="" bash "$UNINSTALL_HELPER"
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

ui_heading "Source"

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
unset LLMSYS_UI_API
# shellcheck source=tools/installer/lib-common.sh
. "$REPO_SRC/tools/installer/lib-common.sh"
# OLD_RELEASE=1 when the downloaded scripts print and ask the earlier way; they run uncaptured.
OLD_RELEASE=0; ANSWERED=0; CQ_START=1; CQ_AGENT=0
if [[ -z "${LLMSYS_UI_API:-}" || ! -f "$REPO_SRC/tools/installer/config-questions.sh" ]]; then
  OLD_RELEASE=1
  export LLMSYS_UI_MODE=verbose
fi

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
  if declare -F ui_exit >/dev/null; then ui_exit "$rc"; fi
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

if [[ -t 0 && -n "$SUDO" ]] && ! sudo -n true 2>/dev/null; then
  log "your password is needed to install system packages and services"
  sudo -v || die "administrator rights are needed"
  if ! sudo -n true 2>/dev/null; then
    log "sudo asks for the password each time here, so the full output is shown"
    export LLMSYS_UI_MODE=verbose
  fi
fi

# ── Questions first, then the steps ─────────────────────────────────────────
if (( ! OLD_RELEASE )) && [[ -t 0 ]]; then
  # shellcheck source=tools/installer/config-questions.sh
  . "$REPO_SRC/tools/installer/config-questions.sh"
  cq_all "$MODE"
  cq_save "$LLMSYS_UI_DIR/answers"
  ANSWERED=1
fi
_T_START="Start services"
(( CQ_START )) || _T_START="Services (left stopped)"
case "$MODE" in
  1) STEPS=("Account and files" "InfluxDB" "Alarm engine" "Manager" "Settings and certificates" "$_T_START") ;;
  2) STEPS=("Account and files" "Alarm engine" "Manager" "InfluxDB" "Settings and certificates" "$_T_START") ;;
  3) STEPS=("Account and files" "Manager" "Settings" "$_T_START") ;;
  4) STEPS=("Account and files" "Alarm engine" "InfluxDB" "Settings" "$_T_START") ;;
  6) STEPS=("Account" "InfluxDB") ;;
esac
# AGENT_STEP=1 when a step installs the local agent.
AGENT_STEP=0
if [[ "$MODE" == 1 ]]; then AGENT_STEP=$CQ_START; else AGENT_STEP=$CQ_AGENT; fi
(( AGENT_STEP )) && STEPS+=("Agent on this machine")
STEPS+=("Final check")
ui_heading "Installing"
if [[ "$LLMSYS_UI_MODE" == live ]]; then echo; fi
ui_steps "${STEPS[@]}"
_INSTALL_T0=$SECONDS
# AGENT_BEFORE=1 when this machine already had an agent, which may be approved.
AGENT_BEFORE=0
if [[ -d "$AGENT_DIR" ]]; then AGENT_BEFORE=1; fi

ui_begin "${STEPS[0]}"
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
ui_end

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

# run_step TITLE SCRIPT [STAGE] — one sub-installer as one step; STAGE names it in failure reports.
run_step() {
  ui_begin "$1"
  if [[ -n "${3:-}" ]]; then banner "$3"; fi
  bash "$LLMSYS_INSTALL_DIR/tools/installer/$2"
  if [[ "$2" == install-config-bootstrap.sh ]]; then rm -f "$LLMSYS_UI_DIR/answers"; fi
  if [[ "$MODE" == 1 && "$2" == install-influxdb.sh && ! -s "$LLMSYS_INFLUXDB_TOKEN_FILE" ]]; then
    die "install-influxdb.sh completed but did not write tokens to \$LLMSYS_INFLUXDB_TOKEN_FILE — fix the error above before continuing"
  fi
  ui_end
}
_T_MANAGER="Manager       http://127.0.0.1:5000/"
_T_ENGINE="Alarm-engine  http://127.0.0.1:8081/"
_T_INFLUX="InfluxDB      http://127.0.0.1:8086/health"
case "$MODE" in
  1)
    run_step "InfluxDB" install-influxdb.sh "Mode 1 — Full system"
    run_step "Alarm engine" install-alarm-engine.sh
    run_step "Manager" install-manager.sh
    run_step "Settings and certificates" install-config-bootstrap.sh
    HEALTH_TARGETS=("$_T_MANAGER" "$_T_ENGINE" "$_T_INFLUX")
    ;;
  2)
    run_step "Alarm engine" install-alarm-engine.sh "Mode 2 — Manager + alarm engine"
    run_step "Manager" install-manager.sh
    run_step "InfluxDB" resolve-influxdb.sh
    run_step "Settings and certificates" install-config-bootstrap.sh
    HEALTH_TARGETS=("$_T_MANAGER" "$_T_ENGINE")
    ;;
  3)
    run_step "Manager" install-manager.sh "Mode 3 — Manager only"
    run_step "Settings" install-config-bootstrap.sh
    HEALTH_TARGETS=("$_T_MANAGER")
    ;;
  4)
    run_step "Alarm engine" install-alarm-engine.sh "Mode 4 — Alarm engine only"
    run_step "InfluxDB" resolve-influxdb.sh
    run_step "Settings" install-config-bootstrap.sh
    HEALTH_TARGETS=("$_T_ENGINE")
    ;;
  6)
    # Runs from the staging tree; nothing is deployed in this mode.
    ui_begin "InfluxDB"
    banner "Mode 6 — InfluxDB only"
    bash "$REPO_SRC/tools/installer/install-influxdb.sh"
    HEALTH_TARGETS=("$_T_INFLUX")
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
[[ "$MODE" == 6 ]] || ui_begin "$_T_START"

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
if [[ "${LLMSYS_UI_CAPTURE:-}" == 1 ]]; then : > "$LLMSYS_UI_DIR/label"; fi
if (( ${#SERVICES_TO_START[@]} > 0 )); then
  echo "  The following systemd units were installed and enabled but not started:"
  echo "    ${SERVICES_TO_START[*]}"
  if (( ! ANSWERED )); then
    if [[ -t 0 ]]; then
      ui_confirm "Start them now?" y || CQ_START=0
    else
      log "non-interactive — starting services by default (no prompt)."
    fi
  fi
  case "$CQ_START" in
    0)
      log "leaving services stopped per operator choice"
      ;;
    *)
      for svc in "${SERVICES_TO_START[@]}"; do
        log "starting $svc"
        if [[ "${LLMSYS_UI_CAPTURE:-}" == 1 ]]; then printf '%s' "$svc" > "$LLMSYS_UI_DIR/label"; fi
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
ui_end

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
  if (( AGENT_STEP )); then ui_stream "Agent on this machine"; fi
  LLMSYS_STAGE="Mode 1 — Local agent"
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
      AGENT_INSTALLED=1
      if (( ! ANSWERED )) && [[ -t 0 ]]; then
        ui_confirm "Start the agent now?" y || START_AGENT=n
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

# _agent_step_end — closes the agent step as done or failed.
_agent_step_end() {
  (( AGENT_STEP )) || return 0
  if (( ${AGENT_INSTALLED:-0} )) || [[ "$STARTED_SERVICES" != 1 && "$MODE" == 1 ]]; then ui_end; else ui_fail "The agent was not installed. Its output is above."; fi
}
if [[ "$MODE" == 1 ]]; then _agent_step_end; fi

# ── Mode 3: where the alarm engine runs, for the certificate step of the summary ──
_AE_HOST_FOR_HINT="<ae-host>"
if [[ "$MODE" == 3 ]]; then
  _live_toml="$LLMSYS_INSTALL_DIR/config/llm-systems.toml"
  if $SUDO test -f "$_live_toml"; then
    _AE_HOST="$(url_host "$(read_toml_key alarm_engine_url "$_live_toml")")"
    _AE_HOST_FOR_HINT="${_AE_HOST:-<ae-host>}"
  fi
fi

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
  *) [[ ! -f "$AGENT_UNIT" \
        && ! -d "$AGENT_DIR" ]] && _OFFER_AGENT=1 ;;
esac
if (( ANSWERED )); then _OFFER_AGENT=$CQ_AGENT; fi
[[ "$MODE" == 1 ]] && _OFFER_AGENT=0
if (( _OFFER_AGENT && ! ANSWERED )) && [[ ! -t 0 ]]; then
  _OFFER_AGENT=0
  [[ "$LLMSYS_UI_MODE" != verbose ]] || log "non-TTY — skipping agent install offer"
fi
if (( _OFFER_AGENT )); then
  if (( AGENT_STEP )); then ui_stream "Agent on this machine"; LLMSYS_STAGE="Install a local agent on this host?"
  else banner "Install a local agent on this host?"; fi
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
  # _agent_url_ok VALUE — refuses an address without a host.
  _agent_url_ok() {
    local host
    host="$(url_host "$(sanitize_url "$1" 5000)")"
    if [[ -z "$host" || "$host" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[xX]$ ]]; then
      echo "Enter an address such as http://192.0.2.10:5000."; return 1
    fi
  }
  PROCEED_AGENT=1
  if (( ! ANSWERED )); then ui_confirm "Install agent now?" y || PROCEED_AGENT=0; fi
  if (( PROCEED_AGENT )); then
    if (( ANSWERED )); then
      AGENT_MGR_URL="$CQ_AGENT_MGR_URL"
    else
      ui_ask AGENT_MGR_URL "Manager URL" "$AGENT_MGR_URL" _agent_url_ok
      AGENT_MGR_URL="$(sanitize_url "$AGENT_MGR_URL" 5000)"
    fi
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
      if LLMSYS_ENROLLMENT_SECRET="$AGENT_ENROLL_SECRET" "${AGENT_CMD[@]}"; then AGENT_INSTALLED=1
      else warn "The agent was not installed. To try again, run the installer and choose Agent only."; fi
    else
      err "agent installer missing at $AGENT_INSTALL_BIN — rerun mode 5 or"
      err "  ${AGENT_CMD[*]}"
    fi
  else
    log "skipped agent install — to install later:"
    log "  bash <(curl -fsSL https://get.llmsysmanager.com/install.sh) --mode 5 -- --manager-url ${AGENT_MGR_URL:-http://<manager-host>:5000}"
    offline_agent_hint "${AGENT_MGR_URL:-http://<manager-host>:5000}"
  fi
  _agent_step_end
fi

# ── Final summary ───────────────────────────────────────────────────────────
ui_begin "Final check"
banner "Install complete — health checks"
echo "  Probing now (services may still be warming up):"
PASS=0; FAIL=0; STOPPED=0; STATES=()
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
  if [[ "$CQ_START" == 0 && "$unit" == llm-systems-* ]]; then
    STOPPED=$((STOPPED+1)); STATES+=("${label/-/ }|stopped")
    continue
  fi
  # Empty 3rd arg: a release-tarball lib-common may still take a status column there.
  if report_service_health "$label" "$url" "" "$unit"; then
    PASS=$((PASS+1)); STATES+=("${label/-/ }|running")
  else
    FAIL=$((FAIL+1)); STATES+=("${label/-/ }|not answering")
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
  for tree in "$LLMSYS_INSTALL_DIR" "$AGENT_DIR"; do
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
  log "the downloaded files are kept at $LLMSYS_CLONE_TMP"
fi
if (( FAIL == 0 )); then ui_end; else ui_fail "$FAIL service(s) are not answering."; fi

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
          if ui_confirm "Replace it with a temporary password now? It is shown below." y; then
            TEMP_ADMIN="$(admin_pw_tool reset --yes --porcelain)"
          fi
        fi
        [[ -n "$TEMP_ADMIN" ]] || ADMIN_RESET_PENDING=1
        ;;
    esac
    ;;
esac

# ── Summary ─────────────────────────────────────────────────────────────────
DASHBOARD_URL="http://${PRIMARY_IP}:5000/"
CONFIG_FILE="$LLMSYS_INSTALL_DIR/config/llm-systems.toml"
_ui_style 1
_RELEASE=""
if [[ -r "$REPO_SRC/.llmsys-release" ]]; then IFS= read -r _RELEASE < "$REPO_SRC/.llmsys-release" || true
elif [[ -r "$LLMSYS_INSTALL_DIR/RELEASE" ]]; then IFS= read -r _RELEASE < "$LLMSYS_INSTALL_DIR/RELEASE" || true; fi
[[ "$_RELEASE" =~ ^v[0-9] ]] || _RELEASE=""
_TOOK="$(_ui_time $((SECONDS-_INSTALL_T0)))"
_DETAIL="${_RELEASE:+$_RELEASE $_SD }$_TOOK"

echo
if (( FAIL == 0 )); then
  ok "Installation complete  $_DETAIL"
else
  err "Installation finished with errors  $_DETAIL"
fi
echo
for _st in "${STATES[@]}"; do
  case "${_st##*|}" in running) _c="$_CG" ;; stopped) _c="$_CY" ;; *) _c="$_CR" ;; esac
  printf '    %-14s %s%s%s\n' "${_st%%|*}" "$_c" "${_st##*|}" "$_C0"
done
if (( ${AGENT_INSTALLED:-0} && AGENT_BEFORE )); then printf '    %-14s %s%s%s\n' "Agent" "$_CG" "installed" "$_C0"
elif (( ${AGENT_INSTALLED:-0} )); then printf '    %-14s %s%s%s\n' "Agent" "$_CY" "waiting for your approval" "$_C0"; fi

ui_warnings
# Warnings an older library printed but did not record for the list above.
_UNLISTED=$((${LLMSYS_WARN_COUNT:-0} - $(wc -l < "$LLMSYS_UI_DIR/warns")))
if (( OLD_RELEASE && _UNLISTED > 0 )); then warn "${_UNLISTED} more warning(s) are further up."; fi

# next_step TITLE [TEXT] — a numbered line; next_more TEXT — a line under it.
_STEP_NO=0
next_step() {
  _STEP_NO=$((_STEP_NO+1))
  if [[ -n "${2:-}" ]]; then printf '  %s. %-25s %s\n' "$_STEP_NO" "$1" "$2"; else printf '  %s. %s\n' "$_STEP_NO" "$1"; fi
}
next_more() { printf '     %s\n' "$*"; }

# The sign-in lines under the dashboard step.
signin_step() {
  local u p
  if [[ -n "$TEMP_ADMIN" ]]; then
    while read -r u p; do
      [[ -n "$p" ]] || continue
      next_more "Sign in as:               ${u}"
      next_more "Temporary password:       ${p}"
    done <<< "$TEMP_ADMIN"
    next_more "Shown only here. You choose your own when you sign in."
  elif (( ADMIN_RESET_PENDING )); then
    next_more "To sign in, create a temporary admin password first:"
    next_more "  sudo ${LLMSYS_INSTALL_DIR}/llm-systems-manager/venv/bin/python ${LLMSYS_INSTALL_DIR}/llm-systems-manager/backend/admin_password.py reset"
  fi
}

ui_heading "Next steps"
if (( STOPPED > 0 )); then
  next_step "Start the services" "sudo systemctl start ${SERVICES_TO_START[*]}"
fi
case "$MODE" in
  1|2|3)
    next_step "Open the dashboard" "$DASHBOARD_URL"
    signin_step
    ;;
esac
if (( ${AGENT_INSTALLED:-0} )); then
  if (( AGENT_BEFORE )); then next_step "Approve this machine" "Admin › Agents on the dashboard, if it isn't yet"
  else next_step "Approve this machine" "Admin › Agents on the dashboard"; fi
fi
case "$MODE" in
  3)
    next_step "Copy the alarm engine certificate to ${_AE_HOST_FOR_HINT}"
    next_more "The manager makes these two files when it first starts:"
    next_more "  ${LLMSYS_INSTALL_DIR}/data/ae-tls.{crt,key}"
    next_more "Copy them to the alarm engine's machine, into:"
    next_more "  ${LLMSYS_INSTALL_DIR}/llm-systems-alarm-engine/data/"
    next_more "Then, on that machine:"
    next_more "  sudo chown ${LLMSYS_RUN_USER}:${LLMSYS_RUN_GROUP} ${LLMSYS_INSTALL_DIR}/llm-systems-alarm-engine/data/ae-tls.{crt,key}"
    next_more "  sudo systemctl restart llm-systems-alarm-engine"
    next_more "Until then the alarm engine uses plain HTTP and shows as down on the dashboard."
    ;;
  4)
    next_step "Save the two tokens and turn them on"
    next_more "The steps are under this list."
    next_step "Copy the certificate from the manager's machine"
    next_more "The manager makes these two files when it first starts:"
    next_more "  ${LLMSYS_INSTALL_DIR}/data/ae-tls.{crt,key}"
    next_more "Copy them to this machine, into:"
    next_more "  ${LLMSYS_INSTALL_DIR}/llm-systems-alarm-engine/data/"
    next_more "Then, on this machine:"
    next_more "  sudo chown ${LLMSYS_RUN_USER}:${LLMSYS_RUN_GROUP} ${LLMSYS_INSTALL_DIR}/llm-systems-alarm-engine/data/ae-tls.{crt,key}"
    next_more "  sudo systemctl restart llm-systems-alarm-engine"
    ;;
  6)
    next_step "Copy the InfluxDB details this installer showed"
    next_more "They are not saved on this machine. On the alarm engine's machine, put them in"
    next_more "llm-systems.toml under [influxdb] and [influxdb.tokens]."
    ;;
esac
case "$MODE" in 1|2|3) next_step "Add more machines" "Admin › Agents › Manage › Enrollment" ;; esac

ui_notes

echo
_ui_style 1
printf '%s' "$_CD"
[[ "$MODE" == 6 ]] || printf '  Settings   %s\n' "$CONFIG_FILE"
if (( ${#SERVICES_TO_START[@]} > 0 )); then
  printf '  Status     sudo systemctl status %s\n' "${SERVICES_TO_START[*]}"
  printf '  Logs       sudo journalctl -u %s -f\n' "${SERVICES_TO_START[${#SERVICES_TO_START[@]}-1]}"
fi
if [[ "$MODE" != 6 ]]; then printf '  Uninstall  sudo bash %s/tools/installer/install.sh --uninstall\n' "$LLMSYS_INSTALL_DIR"; fi
printf '%s\n' "$_C0"

_TELEMETRY_DONE=1
if [[ "$MODE" != "6" && ! -e "$LLMSYS_INSTALL_DIR/data" ]]; then
  $SUDO install -d -m 0750 -o "$LLMSYS_RUN_USER" -g "$LLMSYS_RUN_GROUP" "$LLMSYS_INSTALL_DIR/data" 2>/dev/null || true
fi
_tele_root="$(telemetry_pick_root "$LLMSYS_INSTALL_DIR" "$REPO_SRC" || true)"
if (( FAIL == 0 )); then
  [[ -n "$_tele_root" ]] && telemetry_report_as_user "$LLMSYS_RUN_USER" install script "$MODE" ok \
    "$LLMSYS_INSTALL_DIR/data" "$_TELEMETRY_VERSION" "$_tele_root"
  [[ "$LLMSYS_UI_MODE" == live ]] || ok "Installation succeeded."
else
  [[ -n "$_tele_root" ]] && telemetry_report_as_user "$LLMSYS_RUN_USER" install script "$MODE" "failed:health_checks" \
    "$LLMSYS_INSTALL_DIR/data" "$_TELEMETRY_VERSION" "$_tele_root"
  [[ "$LLMSYS_UI_MODE" == live ]] || err "Installation completed with ${FAIL} failed health check(s)."
  exit 1
fi
