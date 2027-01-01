#!/usr/bin/env bash
# =============================================================================
# tools/installer/lib-common.sh — shared helpers for the universal installer
#
# Sourced by install.sh and every tools/installer/install-*.sh sub-script.
# Provides logging, prereq probing, the apt-install offer flow, source staging
# (checksum-verified release tarball or git clone), and a few common paths.
#
# All variables here are read-only constants OR are namespaced with
# LLMSYS_ to make sourcing safe.
# =============================================================================
set -euo pipefail

# ── Paths ───────────────────────────────────────────────────────────────────
LLMSYS_INSTALL_DIR="${LLMSYS_INSTALL_DIR:-/opt/llm-systems-manager}"
LLMSYS_REPO_SLUG="${LLMSYS_REPO_SLUG:-llmsyscore/llm-systems-manager}"
LLMSYS_REPO_URL="${LLMSYS_REPO_URL:-https://github.com/${LLMSYS_REPO_SLUG}}"
LLMSYS_CLONE_TMP="${LLMSYS_CLONE_TMP:-/tmp/llm-systems-manager-install}"
LLMSYS_RUN_USER="${LLMSYS_RUN_USER:-llmsys}"
LLMSYS_RUN_GROUP="${LLMSYS_RUN_GROUP:-llmsys}"

# validate_install_dir DIR — 0 iff DIR is absolute and free of whitespace,
# quotes, and & < > \ that would corrupt a rendered unit ExecStart line.
validate_install_dir() {
  [[ "$1" == /* && "$1" != *[[:space:]\"\'\\\&\<\>]* ]]
}

# ── Output and questions ────────────────────────────────────────────────────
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

# Strip pip's harmless "cache entry deserialization failed" warnings (any case) from stderr.
# Exit status preserved; the filter ignores Ctrl-C.
pip_filter() {
  ("$@") 2> >(trap '' INT; grep -viE 'cache entry deserialization failed' >&2)
}

# confirm <prompt> [default] — interactive yes/no; default "y" (empty=yes) or
# "n" (empty=no). Returns 0 for yes, 1 for no. Caller owns non-TTY handling.
confirm() {
  local prompt="${1#"${1%%[![:space:]]*}"}" default="${2:-n}" ans
  if [[ -t 0 ]]; then ui_confirm "$prompt" "$default"; return; fi
  read -r ans || true
  ans="$(printf '%s' "${ans:-$default}" | tr '[:upper:]' '[:lower:]')"
  [[ "$ans" == "y" || "$ans" == "yes" ]]
}

# ── Privilege wrapper ───────────────────────────────────────────────────────
# Set SUDO="" when running as root, "sudo" otherwise. Caller can override.
detect_sudo() {
  if [[ $EUID -eq 0 ]]; then
    SUDO=""
  else
    SUDO="sudo"
  fi
  export SUDO
}

# as_run_user <cmd...> — run a command AS $LLMSYS_RUN_USER, dropping privileges
# whether the caller is root ($SUDO empty) or not. Prefers `sudo -u`; falls back
# to `runuser` (util-linux, always present) for a root host without sudo.
# `$SUDO -u "$user"` silently breaks under root (collapses to `-u user …`).
as_run_user() {
  if command -v sudo >/dev/null 2>&1; then
    sudo -u "$LLMSYS_RUN_USER" "$@"
  else
    runuser -u "$LLMSYS_RUN_USER" -- "$@"
  fi
}

# resolve_run_group <user> — set LLMSYS_RUN_GROUP to the user's ACTUAL primary
# group. Call AFTER the user exists (useradd's group choice varies by
# USERGROUPS_ENAB). Falls back to the current value on lookup miss.
resolve_run_group() {
  LLMSYS_RUN_GROUP="$(id -gn "$1" 2>/dev/null || echo "$LLMSYS_RUN_GROUP")"
  export LLMSYS_RUN_GROUP
}

# ensure_apt_prereqs <pkg...> — install any missing apt packages (prompted).
ensure_apt_prereqs() {
  local missing=() nonempty=() p
  mapfile -t missing < <(missing_apt_pkgs "$@")  # linux-only
  for p in "${missing[@]}"; do [[ -n "$p" ]] && nonempty+=("$p"); done
  if (( ${#nonempty[@]} > 0 )); then
    offer_apt_install "${nonempty[@]}" || die "Required system packages missing"
  fi
}

# ensure_log_dir <path> — create the dir, own it $LLMSYS_RUN_USER:$LLMSYS_RUN_GROUP, 0755.
ensure_log_dir() {
  local dir="$1"
  $SUDO mkdir -p "$dir"
  $SUDO chown "$LLMSYS_RUN_USER:$LLMSYS_RUN_GROUP" "$dir"
  $SUDO chmod 0755 "$dir"
}

# enable_unit <unit_name> — systemd daemon-reload + enable (does NOT start).
enable_unit() {
  $SUDO systemctl daemon-reload
  $SUDO systemctl enable "$1"
}

# read_toml_key <key> <toml_file> — echo the quoted (else bare) value of the first
# top-level `<key> = ...` line; empty on missing key/file. Reads via $SUDO; pipefail-safe.
read_toml_key() {
  local key="$1" file="$2"
  $SUDO test -f "$file" 2>/dev/null || { echo ""; return 0; }
  { $SUDO grep -E "^[[:space:]]*${key}[[:space:]]*=" "$file" 2>/dev/null || true; } \
    | head -n1 | sed -E -e 's/[^"]*"([^"]+)".*/\1/;t' -e 's/^[^=]*=[[:space:]]*//;s/[[:space:]]*(#.*)?$//'
}

# ── Systemd unit + sudoers templating ───────────────────────────────────────
# subst_all TEXT TOKEN VALUE [TOKEN VALUE]... — replace every TOKEN, echoing
# the result. Literal split-and-join, immune to & | \ in values (unlike sed).
subst_all() {
  local text="$1" token val out; shift
  while (( $# >= 2 )); do
    token="$1"; val="$2"; shift 2
    out=""
    while [[ "$text" == *"$token"* ]]; do
      out+="${text%%"$token"*}$val"
      text="${text#*"$token"}"
    done
    text="$out$text"
  done
  printf '%s' "$text"
}

# render_unit_template <src> <out> — substitute the @@INSTALL_DIR@@/@@RUN_USER@@/
# @@RUN_GROUP@@ tokens a *.service.example uses, writing the result to <out>.
render_unit_template() {
  local src="$1" out="$2"
  { subst_all "$(<"$src")" \
      '@@INSTALL_DIR@@' "$LLMSYS_INSTALL_DIR" \
      '@@RUN_USER@@' "$LLMSYS_RUN_USER" \
      '@@RUN_GROUP@@' "$LLMSYS_RUN_GROUP"; printf '\n'; } > "$out"
}

# install_unit_template <src_tpl> <unit_dst> — render to a temp and install 0644.
# Removes the temp on every path. Returns install's exit status.
install_unit_template() {
  local tpl="$1" dst="$2" rendered rc=0
  rendered="$(mktemp)"
  render_unit_template "$tpl" "$rendered"
  $SUDO install -m 0644 "$rendered" "$dst" || rc=$?
  rm -f "$rendered"
  return "$rc"
}

# ── InfluxDB host memory tuning (#1073, #1074) ────────────────────────────
LLMSYS_INFLUX_DROPIN_DIR="${LLMSYS_INFLUX_DROPIN_DIR:-/etc/systemd/system/influxdb.service.d}"
LLMSYS_INFLUX_DROPIN_NAME="llm-systems-manager.conf"
LLMSYS_INFLUX_ENV_FILE="${LLMSYS_INFLUX_ENV_FILE:-/etc/default/influxdb2}"
LLMSYS_INFLUX_ENV_BEGIN="# === llm-systems-manager memory (managed) ==="
LLMSYS_INFLUX_ENV_END="# === END llm-systems-manager memory ==="

# influx_gomemlimit_mib <mem_total_kib> — 35% of RAM in MiB, floor 1024,
# floor 1600 on hosts with >= 4 GiB.
influx_gomemlimit_mib() {
  local mib=$(( $1 / 1024 )) lim
  lim=$(( mib * 35 / 100 ))
  (( lim < 1024 )) && lim=1024
  (( mib >= 4096 && lim < 1600 )) && lim=1600
  printf '%s\n' "$lim"
}

# apply_influxdb_host_tuning <colocated 0|1> — writes the OOMScoreAdjust drop-in and
# the managed GOMEMLIMIT env block; sets LLMSYS_INFLUX_TUNING_CHANGED and LLMSYS_INFLUX_GOMEMLIMIT.
# shellcheck disable=SC2034  # LLMSYS_INFLUX_TUNING_CHANGED is read by callers
apply_influxdb_host_tuning() {
  local colocated="$1" dropin="$LLMSYS_INFLUX_DROPIN_DIR/$LLMSYS_INFLUX_DROPIN_NAME"
  local envf="$LLMSYS_INFLUX_ENV_FILE" tmp cur want kib lim op
  LLMSYS_INFLUX_TUNING_CHANGED=0
  tmp="$(mktemp)"
  printf '[Service]\nOOMScoreAdjust=-500\n' > "$tmp"
  if ! $SUDO cmp -s "$tmp" "$dropin" 2>/dev/null; then
    $SUDO install -d -m 0755 "$LLMSYS_INFLUX_DROPIN_DIR"
    $SUDO install -o root -g root -m 0644 "$tmp" "$dropin"
    $SUDO systemctl daemon-reload
    LLMSYS_INFLUX_TUNING_CHANGED=1
    ok "influxdb OOM protection drop-in written ($dropin)"
  fi
  cur="$($SUDO cat "$envf" 2>/dev/null || true)"
  want="$(awk -v b="$LLMSYS_INFLUX_ENV_BEGIN" -v e="$LLMSYS_INFLUX_ENV_END" '
    $0 == b { skip=1; next }
    $0 == e { skip=0; next }
    !skip' <<<"$cur")"
  op="$(sed -nE 's/^[[:space:]]*(export[[:space:]]+)?GOMEMLIMIT=(.*)$/\2/p' <<<"$want" | tail -n1)"
  if [[ -n "$op" ]]; then
    LLMSYS_INFLUX_GOMEMLIMIT="$op (operator setting in $envf)"
  elif [[ "$colocated" == "1" ]]; then
    kib="$(awk '/^MemTotal:/ {print $2}' "${LLMSYS_MEMINFO:-/proc/meminfo}")"
    lim="$(influx_gomemlimit_mib "${kib:-0}")MiB"
    want="${want:+$want$'\n'}$(printf '%s\nGOMEMLIMIT=%s\n%s' "$LLMSYS_INFLUX_ENV_BEGIN" "$lim" "$LLMSYS_INFLUX_ENV_END")"
    LLMSYS_INFLUX_GOMEMLIMIT="$lim (35% of RAM)"
  else
    LLMSYS_INFLUX_GOMEMLIMIT="unset (dedicated InfluxDB host)"
  fi
  want="$(sed '/./,$!d' <<<"$want")"
  if [[ "$want" != "$cur" ]]; then
    printf '%s\n' "$want" > "$tmp"
    $SUDO install -o root -g root -m 0644 "$tmp" "$envf"
    LLMSYS_INFLUX_TUNING_CHANGED=1
    ok "influxdb GOMEMLIMIT: $LLMSYS_INFLUX_GOMEMLIMIT ($envf)"
  fi
  rm -f "$tmp"
}

# apply_influxdb_wal_fsync_delay — rewrites the managed storage-wal-fsync-delay
# line from "100ms" to "0s" in place; sets LLMSYS_INFLUX_TUNING_CHANGED=1 on a change.
LLMSYS_INFLUX_CONF="${LLMSYS_INFLUX_CONF:-/etc/influxdb/config.toml}"
apply_influxdb_wal_fsync_delay() {
  local conf="$LLMSYS_INFLUX_CONF" tmp
  LLMSYS_INFLUX_TUNING_CHANGED="${LLMSYS_INFLUX_TUNING_CHANGED:-0}"
  $SUDO test -f "$conf" 2>/dev/null || return 0
  if ! $SUDO grep -qE '^storage-wal-fsync-delay[[:space:]]*=[[:space:]]*"100ms"' "$conf" 2>/dev/null; then
    return 0
  fi
  tmp="$(mktemp)"
  $SUDO sed -E 's/^(storage-wal-fsync-delay[[:space:]]*=[[:space:]]*)"100ms"/\1"0s"/' "$conf" > "$tmp"
  $SUDO install -o root -g root -m 0644 "$tmp" "$conf"
  rm -f "$tmp"
  LLMSYS_INFLUX_TUNING_CHANGED=1
  ok "influxdb WAL fsync delay: 100ms -> 0s ($conf)"
}

# apply_influxdb_cache_snapshot_size — rewrites the managed 128 MiB
# storage-cache-snapshot-memory-size line to 16 MiB in place; flags a restart on a change.
apply_influxdb_cache_snapshot_size() {
  local conf="$LLMSYS_INFLUX_CONF" tmp
  LLMSYS_INFLUX_TUNING_CHANGED="${LLMSYS_INFLUX_TUNING_CHANGED:-0}"
  $SUDO test -f "$conf" 2>/dev/null || return 0
  if ! $SUDO grep -qE '^storage-cache-snapshot-memory-size[[:space:]]*=[[:space:]]*134217728[[:space:]]*$' "$conf" 2>/dev/null; then
    return 0
  fi
  tmp="$(mktemp)"
  $SUDO sed -E 's/^(storage-cache-snapshot-memory-size[[:space:]]*=[[:space:]]*)134217728[[:space:]]*$/\116777216/' "$conf" > "$tmp"
  $SUDO install -o root -g root -m 0644 "$tmp" "$conf"
  rm -f "$tmp"
  LLMSYS_INFLUX_TUNING_CHANGED=1
  ok "influxdb cache snapshot size: 128 MiB -> 16 MiB ($conf)"
}

# apply_influxdb_query_concurrency — sets the query-concurrency line to the host's core
# count (floor 2) and query-queue-size to 16x it, in place; flags a restart on a change.
apply_influxdb_query_concurrency() {
  local conf="$LLMSYS_INFLUX_CONF" tmp want queue cur
  LLMSYS_INFLUX_TUNING_CHANGED="${LLMSYS_INFLUX_TUNING_CHANGED:-0}"
  $SUDO test -f "$conf" 2>/dev/null || return 0
  want="$(nproc 2>/dev/null || echo 2)"
  [[ "$want" =~ ^[0-9]+$ ]] || want=2
  (( want < 2 )) && want=2
  queue=$(( want * 16 ))
  cur="$($SUDO awk '/^query-(concurrency|queue-size)[[:space:]]*=/ { sub(/^[^=]*=[[:space:]]*/, ""); printf "%s ", $0 }' "$conf" 2>/dev/null)"
  [[ -n "$cur" && "$cur" != "$want $queue " ]] || return 0
  cur="${cur%% *}"
  tmp="$(mktemp)"
  $SUDO awk -v c="$want" -v q="$queue" '
    /^# Queries \(concurrency scaled to/ { $0 = "# Queries (concurrency scaled to " c " detected cores)" }
    /^query-concurrency[[:space:]]*=/ { $0 = sprintf("%-42s = %s", "query-concurrency", c) }
    /^query-queue-size[[:space:]]*=/  { $0 = sprintf("%-42s = %s", "query-queue-size", q) }
    { print }' "$conf" > "$tmp"
  $SUDO install -o root -g root -m 0644 "$tmp" "$conf"
  rm -f "$tmp"
  LLMSYS_INFLUX_TUNING_CHANGED=1
  ok "influxdb query concurrency: $cur -> $want (queue $queue) ($conf)"
}

# install_sudoers_fragment <tpl> <dst> — render @@RUN_USER@@, visudo-validate, and
# install 0440 root:root only if valid. Removes the temp on every path. Returns 0
# on install, 1 on missing template / invalid fragment.
install_sudoers_fragment() {
  local tpl="$1" dst="$2" rendered rc=0
  if [[ ! -f "$tpl" ]]; then
    warn "sudoers template missing ($tpl) — admin-tab restart disabled"
    return 1
  fi
  rendered="$(mktemp)"
  { subst_all "$(<"$tpl")" '@@RUN_USER@@' "$LLMSYS_RUN_USER"; printf '\n'; } > "$rendered"
  if $SUDO visudo -cf "$rendered" >/dev/null 2>&1; then
    if $SUDO install -m 0440 -o root -g root "$rendered" "$dst"; then
      ok "sudoers fragment installed ($dst)"
    else
      warn "sudoers fragment install failed — admin-tab restart will error until fixed"
      rc=1
    fi
  else
    warn "sudoers fragment failed visudo validation — admin-tab restart will error until fixed"
    rc=1
  fi
  rm -f "$rendered"
  return "$rc"
}

# ── OS detection ────────────────────────────────────────────────────────────
detect_os() {
  case "$(uname -s)" in
    Linux)  LLMSYS_OS="Linux"  ;;
    Darwin) LLMSYS_OS="Darwin"  ;;
    *)      LLMSYS_OS="other"  ;;
  esac
  export LLMSYS_OS
  detect_pkg_mgr
}

# Sets LLMSYS_PKG_MGR to apt, dnf, or empty from the available package tool.
detect_pkg_mgr() {
  if command -v apt-get >/dev/null 2>&1; then LLMSYS_PKG_MGR="apt"
  elif command -v dnf >/dev/null 2>&1; then LLMSYS_PKG_MGR="dnf"
  else LLMSYS_PKG_MGR=""
  fi
  export LLMSYS_PKG_MGR
}

# Prints the dnf package names for the given apt package names, one per line.
map_pkgs_for_dnf() {
  local p
  for p in "$@"; do
    case "$p" in
      python3-venv)    ;;
      python3-dev)     printf '%s\n' python3-devel ;;
      build-essential) printf '%s\n' gcc gcc-c++ make ;;
      sqlite3)         printf '%s\n' sqlite ;;
      gnupg)           printf '%s\n' gnupg2 ;;
      *)               printf '%s\n' "$p" ;;
    esac
  done
}

require_linux() {
  [[ "${LLMSYS_OS:-}" == "Linux" ]] || \
    die "This component only runs on Linux (detected: ${LLMSYS_OS:-unknown})."
}

# Refuse in-place updates inside containers (Docker/Podman) or systemd-less
# hosts; containerized installs update via image pull, not file sync.
guard_not_containerized() {
  [[ "${LLMSYS_ALLOW_CONTAINER:-0}" == "1" ]] && return 0
  local root="${LLMSYS_CONTAINER_PROBE_ROOT:-}" reason=""
  if [[ -f "$root/.dockerenv" || -f "$root/run/.containerenv" ]]; then
    reason="container marker present (/.dockerenv or /run/.containerenv)"
  elif grep -qsE '(docker|containerd|kubepods)' "$root/proc/1/cgroup"; then
    reason="container cgroup in /proc/1/cgroup"
  elif [[ ! -d "$root/run/systemd/system" ]]; then
    err "refusing in-place update: systemd is not running (no /run/systemd/system) — the updater manages systemd units."
    err "(set LLMSYS_ALLOW_CONTAINER=1 to override)"
    exit 2
  fi
  [[ -z "$reason" ]] && return 0
  err "refusing in-place update: $reason"
  err "This is a containerized install — changes made here are ephemeral."
  err "Update the Docker control plane with:  docker compose pull && docker compose up -d"
  err "(bump LSM_IMAGE_TAG first if the tag is pinned; set LLMSYS_ALLOW_CONTAINER=1 to override)"
  exit 2
}

# native_package_installed <name> — true when a dpkg/rpm package of that
# name has files on disk (installed/held/unpacked; not removed-config-files).
native_package_installed() {
  if command -v dpkg-query >/dev/null 2>&1; then
    dpkg-query -W -f='${db:Status-Status}' "$1" 2>/dev/null \
      | grep -qE '^(installed|unpacked|half-configured|half-installed)$' && return 0
  fi
  if command -v rpm >/dev/null 2>&1; then
    rpm -q "$1" >/dev/null 2>&1 && return 0
  fi
  return 1
}

# guard_not_native_package <pkg> <what> — refuse when the component is
# managed by a native .deb/.rpm (#416). LLMSYS_IGNORE_NATIVE_PACKAGE=1 overrides.
guard_not_native_package() {
  local pkg="$1" what="${2:-$1}"
  [[ "${LLMSYS_IGNORE_NATIVE_PACKAGE:-0}" == "1" ]] && return 0
  native_package_installed "$pkg" || return 0
  err "refusing: $what on this host is managed by the native '$pkg' package."
  err "Mixing the script installer with a package install desyncs the package"
  err "database and shadows the packaged systemd units (#416)."
  err "Upgrade with:  apt install <new .deb>   or   dnf upgrade <new .rpm>"
  err "Remove with:   apt purge $pkg           or   dnf remove $pkg"
  err "(set LLMSYS_IGNORE_NATIVE_PACKAGE=1 to override)"
  exit 2
}

# ── Prereq probing ──────────────────────────────────────────────────────────
have() { command -v "$1" >/dev/null 2>&1; }

# python3 >= 3.11 check (tomllib)
python_ok() {
  have python3 || return 1
  python3 -I - <<'PYEOF' >/dev/null 2>&1
import sys
sys.exit(0 if sys.version_info >= (3, 11) else 1)
PYEOF
}

# Returns list of missing apt packages (Linux-only)
missing_apt_pkgs() {
  local pkgs=("$@") missing=() p
  if [[ "${LLMSYS_PKG_MGR:-}" == "dnf" ]]; then
    mapfile -t pkgs < <(map_pkgs_for_dnf "$@")  # linux-only
    for p in "${pkgs[@]}"; do
      rpm -q --whatprovides "$p" >/dev/null 2>&1 || missing+=("$p")
    done
  else
    for p in "${pkgs[@]}"; do
      dpkg -s "$p" >/dev/null 2>&1 || missing+=("$p")
    done
  fi
  printf '%s\n' "${missing[@]}"
}

# offer_apt_install <pkg> [<pkg>...]
#   Prompts the user; on yes, runs apt-get install. Returns 0 on install
#   success or no-op, 1 on refusal/failure.
offer_apt_install() {
  local pkgs=("$@") mapped=("$@") tool="${LLMSYS_PKG_MGR:-apt-get}"
  if (( ${#pkgs[@]} == 0 )); then return 0; fi
  if [[ "$tool" == "dnf" ]]; then mapfile -t mapped < <(map_pkgs_for_dnf "$@")  # linux-only
  else tool="apt-get"; fi
  warn "Missing system packages: ${mapped[*]}"
  if [[ ! -t 0 ]]; then
    err "stdin is not a TTY; cannot prompt. Install manually:"
    err "  sudo $tool install -y ${mapped[*]}"
    return 1
  fi
  if ! confirm "  Install ${mapped[*]} with $tool now?" y; then
    err "Refused — install manually and re-run."; return 1
  fi
  detect_sudo
  apt_update_once
  if [[ "$tool" == "dnf" ]]; then
    $SUDO dnf install -y "${mapped[@]}"
  else
    apt_get install -y --no-install-recommends "${pkgs[@]}"
  fi
}

# apt_lock_notice — prints one line when another process holds the apt/dpkg lock.
: "${LLMSYS_APT_LOCK_TIMEOUT:=300}"
apt_lock_notice() {
  command -v fuser >/dev/null 2>&1 || return 0
  if $SUDO fuser /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/lib/apt/lists/lock >/dev/null 2>&1; then
    log "waiting for another package manager to finish (up to ${LLMSYS_APT_LOCK_TIMEOUT}s)…"
  fi
}

# apt_get <args...> — apt-get that waits for the apt/dpkg lock instead of failing at once.
apt_get() {
  apt_lock_notice
  if [[ "${LLMSYS_UI_CAPTURE:-}" == "1" ]]; then
    # Inside a captured step apt asks nothing and keeps edited settings files.
    $SUDO env DEBIAN_FRONTEND=noninteractive apt-get -o "DPkg::Lock::Timeout=${LLMSYS_APT_LOCK_TIMEOUT}" \
      -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold "$@" </dev/null
  else
    $SUDO apt-get -o "DPkg::Lock::Timeout=${LLMSYS_APT_LOCK_TIMEOUT}" "$@"
  fi
}

# validate_influx_token <label> <token> [require_eqeq]
#   Sanity-check a pasted InfluxDB v2 token. Refuses anything that doesn't
#   look like a token to keep an accidental shell snippet / command pipe out
#   of the TOML (which is later sourced by Python — not bash — but the value
#   ends up in $SUDO-readable files and journald, so we still reject
#   characters that have no business in a base64-ish token).
#
#   - Allowed chars: [A-Za-z0-9+/=_-] (standard + URL-safe base64 alphabets)
#   - Length: 40..200 (real tokens are 88 chars; bound keeps us sane)
#   - If require_eqeq=1: must end in '==' (Influx scoped tokens do)
#   Returns 0 if OK, 1 with err() on failure.
validate_influx_token() {
  local label="$1" tok="$2" require_eqeq="${3:-0}"
  if [[ -z "$tok" ]]; then
    err "$label is empty"; return 1
  fi
  if (( ${#tok} < 40 || ${#tok} > 200 )); then
    err "$label looks wrong (length ${#tok}; expected ~88)"; return 1
  fi
  if [[ ! "$tok" =~ ^[A-Za-z0-9+/=_-]+$ ]]; then
    err "$label contains disallowed characters (only base64 chars allowed)"
    return 1
  fi
  if (( require_eqeq )) && [[ "$tok" != *== ]]; then
    err "$label must end in '==' (scoped InfluxDB v2 tokens always do)"
    return 1
  fi
  return 0
}

# validate_influx_host <value> — hostname / IPv4 / IPv6 charset only.
validate_influx_host() {
  local host="$1"
  if [[ -z "$host" || ${#host} -gt 253 || ! "$host" =~ ^[A-Za-z0-9._:-]+$ ]]; then
    err "InfluxDB host '$host' contains disallowed characters (hostname/IP only)"
    return 1
  fi
  return 0
}

# validate_influx_port <value> — numeric 1..65535.
validate_influx_port() {
  local port="$1"
  if [[ ! "$port" =~ ^[0-9]{1,5}$ ]] || (( 10#$port < 1 || 10#$port > 65535 )); then
    err "InfluxDB port '$port' is not a valid TCP port"
    return 1
  fi
  return 0
}

# validate_influx_org <value> — alnum, space, dot, underscore, dash.
validate_influx_org() {
  local org="$1"
  if [[ -z "$org" || ${#org} -gt 64 || ! "$org" =~ ^[A-Za-z0-9\ ._-]+$ ]]; then
    err "InfluxDB org '$org' contains disallowed characters"
    return 1
  fi
  return 0
}

# True when apt output shows a package list that doesn't match its release file.
apt_index_mismatch() {
  grep -qE 'unexpected size|Hash Sum mismatch|Mirror sync in progress' <<<"$1"
}

# Run apt-get update with one specific recovery path: if it fails with the
# 'Release file ... is not valid yet (invalid for another Xh Ymin Zs)' error
# (system clock is behind real time — common after a VM snapshot rollback),
# offer a one-time 'sudo date -s' that does NOT enable NTP or modify any
# system services, just nudges the clock for this run, then retries once.
# Also retries a mismatched list (sets _APT_LAST_MISMATCH=1 when that was the last failure).
apt_update_with_clock_recovery() {
  [[ "${LLMSYS_PKG_MGR:-apt}" == "dnf" ]] && return 0
  detect_sudo
  local output rc=0 try=1 tries="${LLMSYS_APT_MISMATCH_TRIES:-4}"
  while :; do
    # Put the failing command in an if-context so 'set -e' in the caller
    # doesn't bail before we even examine the output.
    if output="$(apt_get update 2>&1)"; then
      printf '%s\n' "$output" | grep -E '^(Get|Hit|Reading)' || true
      return 0
    else
      rc=$?
    fi
    _APT_LAST_MISMATCH=0
    if apt_index_mismatch "$output"; then _APT_LAST_MISMATCH=1; fi
    if (( ! _APT_LAST_MISMATCH || try >= tries )); then break; fi
    warn "a package list didn't match its release file (that mirror is part-way through an update);" \
      "trying again in ${LLMSYS_APT_MISMATCH_WAIT:-20}s (attempt $(( try + 1 )) of $tries)"
    sleep "${LLMSYS_APT_MISMATCH_WAIT:-20}"
    try=$(( try + 1 ))
  done
  # Always show what apt said so the operator sees the real error.
  printf '%s\n' "$output" >&2
  if printf '%s' "$output" | grep -q 'is not valid yet (invalid for another'; then
    # apt prints one error line PER lagging repo, each with its own skew
    # amount. Take the MAXIMUM across all lines (+60s safety margin) so one
    # date adjustment lands every repo ahead of its "valid from" timestamp.
    # Picking the first line — what we used to do — left repos with bigger
    # skews still rejected after the supposed fix.
    local total max_total=0 line h m s
    while IFS= read -r line; do
      [[ -z "$line" ]] && continue
      h="$(printf '%s' "$line" | grep -oE '[0-9]+h'   | head -n1 | tr -d h   || true)"
      m="$(printf '%s' "$line" | grep -oE '[0-9]+min' | head -n1 | tr -d min || true)"
      s="$(printf '%s' "$line" | grep -oE '[0-9]+s'   | head -n1 | tr -d s   || true)"
      : "${h:=0}" "${m:=0}" "${s:=0}"
      total=$(( 10#$h * 3600 + 10#$m * 60 + 10#$s ))
      (( total > max_total )) && max_total=$total
    done < <(printf '%s' "$output" | grep -oE 'invalid for another [^)]+')
    if (( max_total <= 0 )); then return $rc; fi
    total=$(( max_total + 60 ))
    warn ""
    warn "apt rejected the repo metadata because the system clock is ~${total}s"
    warn "behind real time (common after a VM snapshot rollback)."
    warn "No system services will be modified — only a one-shot 'date -s' that"
    warn "advances the clock for THIS install run. It does NOT enable NTP and"
    warn "does NOT persist."
    if [[ -t 0 ]]; then
      confirm "  The system clock is about ${total}s behind. Set it forward once and retry apt?" y \
        || die "clock skew unresolved — fix the clock and re-run"
    else
      die "clock skew detected and stdin is not a TTY — fix and re-run"
    fi
    local new_epoch new_time
    new_epoch=$(( $(date -u +%s) + total ))
    new_time="$(date -u -d "@$new_epoch" '+%Y-%m-%d %H:%M:%S UTC')"
    if ! $SUDO date -u -s "$new_time" >/dev/null 2>&1; then
      die "failed to set clock with 'sudo date -s' — fix manually and re-run"
    fi
    ok "clock advanced to $new_time (one-time, no persistent change)"
    log "retrying apt-get update"
    if apt_get update; then
      return 0
    else
      return $?
    fi
  fi
  return $rc
}

# InfluxDB server and CLI versions and site for the download-file fallback when the package repository fails.
: "${LLMSYS_INFLUXDB_FALLBACK_VERSION:=2.10.1}"
: "${LLMSYS_INFLUXDB_CLI_FALLBACK_VERSION:=2.9.1}"
: "${LLMSYS_INFLUXDB_DL_BASE:=https://dl.influxdata.com/influxdb/releases}"
LLMSYS_INFLUXDB_KEY_URL="https://repos.influxdata.com/influxdata-archive.key"
LLMSYS_INFLUXDB_APT_KEYRING="/etc/apt/keyrings/influxdata-archive.gpg"

# influx_download_files <apt|dnf> <uname -m> — the server and CLI package file names; fails for other machines.
influx_download_files() {
  local v="$LLMSYS_INFLUXDB_FALLBACK_VERSION" c="$LLMSYS_INFLUXDB_CLI_FALLBACK_VERSION"
  case "$1:$2" in
    apt:x86_64)  echo "influxdb2_${v}-1_amd64.deb influxdb2-client-${c}-amd64.deb" ;;
    apt:aarch64) echo "influxdb2_${v}-1_arm64.deb influxdb2-client-${c}-arm64.deb" ;;
    dnf:x86_64)  echo "influxdb2-${v}.x86_64.rpm influxdb2-client-${c}.x86_64.rpm" ;;
    dnf:aarch64) echo "influxdb2-${v}.aarch64.rpm influxdb2-client-${c}.aarch64.rpm" ;;
    *) return 1 ;;
  esac
}

# True when influxdb2 and influxdb2-cli are both installed (dpkg or rpm).
influxdb_packages_installed() {
  local p
  for p in influxdb2 influxdb2-cli; do
    if [[ "${LLMSYS_PKG_MGR:-apt}" == "dnf" ]]; then
      rpm -q "$p" >/dev/null 2>&1 || return 1
    else
      [[ "$(dpkg-query -W -f='${db:Status-Status}' "$p" 2>/dev/null || true)" == "installed" ]] || return 1
    fi
  done
}

# Temp folder of the download in progress; install-influxdb.sh's EXIT trap removes it.
export LLMSYS_INFLUX_DL_DIR=""

# _influx_fetch_key <dir> — InfluxData's signing key, downloaded into <dir>/key.gpg.
_influx_fetch_key() {
  curl -fsSL --retry 3 -o "$1/key.asc" "$LLMSYS_INFLUXDB_KEY_URL" \
    || die "couldn't download InfluxData's signing key from $LLMSYS_INFLUXDB_KEY_URL"
  gpg --batch --homedir "$1/gnupg" --dearmor --yes -o "$1/key.gpg" "$1/key.asc" \
    || die "couldn't read InfluxData's signing key (gpg --dearmor failed)"
}

# _influx_verify <dir> <keyring> <file> — checks <file> against <file>.asc; gpg's output on stderr when it fails.
_influx_verify() {
  local out
  out="$(gpg --batch --homedir "$1/gnupg" --no-default-keyring --keyring "$2" --verify "$1/$3.asc" "$1/$3" 2>&1)" && return 0
  printf '%s\n' "$out" >&2
  return 1
}

# install_influxdb_from_downloads <warn|log> <reason> — installs influxdb2 + influxdb2-cli from
# InfluxData's download files, each checked against its signature; keeps an existing install.
install_influxdb_from_downloads() {
  local level="${1:-warn}" reason="${2:-}" mgr="${LLMSYS_PKG_MGR:-apt}" arch files dir f key bad paths=()
  if influxdb_packages_installed; then
    ok "influxdb2 and influxdb2-cli are already installed; keeping them"
    return 0
  fi
  "$level" "${reason:+$reason; }installing InfluxDB from InfluxData's download files instead (v$LLMSYS_INFLUXDB_FALLBACK_VERSION)"
  arch="$(uname -m)"
  files="$(influx_download_files "$mgr" "$arch")" \
    || die "no InfluxDB download for this machine ($arch): install influxdb2 and influxdb2-cli yourself, then re-run"
  dir="$(mktemp -d)"
  LLMSYS_INFLUX_DL_DIR="$dir"
  mkdir -m 0700 "$dir/gnupg"
  key="$LLMSYS_INFLUXDB_APT_KEYRING"
  if [[ "$mgr" != "apt" || ! -s "$key" ]]; then
    _influx_fetch_key "$dir"
    key="$dir/key.gpg"
  fi
  for f in $files; do
    log "downloading $LLMSYS_INFLUXDB_DL_BASE/$f"
    if ! curl -fsSL --retry 3 -o "$dir/$f" "$LLMSYS_INFLUXDB_DL_BASE/$f" \
        || ! curl -fsSL --retry 3 -o "$dir/$f.asc" "$LLMSYS_INFLUXDB_DL_BASE/$f.asc"; then
      die "couldn't download $LLMSYS_INFLUXDB_DL_BASE/$f"
    fi
    if ! _influx_verify "$dir" "$key" "$f"; then
      bad="$f doesn't pass InfluxData's signature check (gpg's message is above); not installing it"
      [[ "$key" != "$dir/key.gpg" ]] || die "$bad"
      # One more check with the downloaded key when the apt keyring's check fails.
      log "checking $f again with InfluxData's current signing key"
      _influx_fetch_key "$dir"
      key="$dir/key.gpg"
      _influx_verify "$dir" "$key" "$f" || die "$bad"
    fi
    ok "$f signature checked"
    chmod 0644 "$dir/$f"
    paths+=("$dir/$f")
  done
  chmod 0755 "$dir"
  if [[ "$mgr" == "dnf" ]]; then
    $SUDO dnf install -y "${paths[@]}" || die "dnf couldn't install the InfluxDB download files"
  else
    apt_get install -y --no-install-recommends "${paths[@]}" || die "apt couldn't install the InfluxDB download files"
  fi
  rm -rf "$dir"
  LLMSYS_INFLUX_DL_DIR=""
}

# Run `apt-get update` once per install run via the LLMSYS_APT_STAMP file
# (spans sub-installer processes), or once per process when that's unset.
: "${LLMSYS_APT_STAMP:=}"
_APT_UPDATED=0
apt_update_once() {
  [[ "${LLMSYS_PKG_MGR:-apt}" == "dnf" ]] && return 0
  if [[ -n "$LLMSYS_APT_STAMP" && -s "$LLMSYS_APT_STAMP" ]] \
     || [[ "$_APT_UPDATED" == "1" ]]; then
    return 0
  fi
  apt_update_with_clock_recovery || return $?
  apt_mark_updated
}

# Records that apt-get update ran for this install run (see apt_update_once).
apt_mark_updated() {
  _APT_UPDATED=1
  [[ -n "$LLMSYS_APT_STAMP" ]] && printf 'updated\n' > "$LLMSYS_APT_STAMP" 2>/dev/null || true
}
export _APT_UPDATED LLMSYS_APT_STAMP

# ── GitHub fetch prerequisite ───────────────────────────────────────────────
require_git() {
  # The repo is public — a plain HTTPS git clone/pull fetches it with no
  # authentication. Only git is required.
  if have git; then
    return 0
  fi
  die "git is required to fetch the repo. Install git and re-run."
}

# ── User/group management ───────────────────────────────────────────────────
ensure_runas_user() {
  local user="${1:-$LLMSYS_RUN_USER}"
  if id "$user" >/dev/null 2>&1; then
    log "user '$user' already exists (uid=$(id -u "$user"))"
    return 0
  fi
  log "creating system user '$user'"
  detect_sudo
  # No -p, so the shadow password field is created as '!' — the account is
  # password-locked by default. systemd (User=), sudo -u, sudo -i -u, SSH
  # key auth, and file ownership all still work; only password-based su /
  # SSH password login are blocked. That's the correct posture for a service
  # account. Operator who wants an interactive shell uses sudo -i -u, or
  # runs `sudo passwd $user` later to unlock.
  $SUDO useradd --system --create-home --shell /bin/bash "$user"
  ok "created user '$user' (password-locked service account)"
  log "  interactive shell:  sudo -i -u $user"
  log "  set a password:     sudo passwd $user   (if you actually want password login)"
}

# ── Repo clone (public, via git over HTTPS) ─────────────────────────────────
# assert_staging_dir_owner <dir> — dies unless <dir> is a real directory
# (not a symlink) owned by the current uid. Guards world-writable /tmp.
assert_staging_dir_owner() {
  local dir="$1" owner
  [[ -L "$dir" ]] && die "$dir is a symlink — refusing to use it as a staging dir; remove it and re-run"
  owner="$(stat -c %u "$dir" 2>/dev/null || stat -f %u "$dir" 2>/dev/null || echo '?')"
  [[ "$owner" == "$(id -u)" ]] \
    || die "$dir is owned by uid $owner, not uid $(id -u) — someone else created it; remove it and re-run"
}

clone_repo() {
  local dest="${1:-$LLMSYS_CLONE_TMP}"
  if [[ -d "$dest/.git" ]]; then
    assert_staging_dir_owner "$dest"
    log "repo already cloned at $dest — pulling latest"
    git -C "$dest" pull --ff-only -q >/dev/null 2>&1 \
      || die "git pull in $dest failed — remove the directory and re-run to get a fresh clone"
    return 0
  fi
  if [[ -f "$dest/.llmsys-release" ]]; then
    # Leftover release-staged tree from an earlier run — safe to replace.
    assert_staging_dir_owner "$dest"
    rm -rf "$dest"
  fi
  if [[ -e "$dest" ]]; then
    if [[ -t 0 ]]; then
      if confirm "  $dest exists but isn't a git repo. Remove and re-clone?" n; then
        rm -rf "$dest"
      else
        die "Refusing to clone over $dest"
      fi
    else
      die "$dest exists and isn't a git repo (non-interactive — aborting)"
    fi
  fi
  local slug="${LLMSYS_REPO_SLUG:-llmsyscore/llm-systems-manager}"
  have git || die "git is required to clone $slug. Install git and re-run."
  log "cloning $slug via public HTTPS → $dest"
  git clone -q "https://github.com/$slug.git" "$dest" >/dev/null 2>&1 \
    || die "git clone https://github.com/$slug.git → $dest failed"
  assert_staging_dir_owner "$dest"
  ok "cloned to $dest"
}

# ── GitHub Release source (tarball + SHA-256, fail-closed) ─────────────────

# Echo the newest release tag (e.g. v1.0.0) by following the releases/latest
# redirect. Non-zero (and no output) when the repo has no releases.
resolve_latest_release_tag() {
  local slug="${LLMSYS_REPO_SLUG:-llmsyscore/llm-systems-manager}" final=""
  final="$(curl -fsSL --connect-timeout 10 --max-time 20 -o /dev/null -w '%{url_effective}' \
    "https://github.com/$slug/releases/latest" 2>/dev/null)" || return 1
  case "$final" in
    */releases/tag/*) printf '%s\n' "${final##*/releases/tag/}" ;;
    *) return 1 ;;
  esac
}

# verify_sha256 SUMS_FILE — check the file(s) it lists, resolved relative to
# its own directory. Non-zero on mismatch or missing file.
verify_sha256() {
  local dir base
  dir="$(cd "$(dirname "$1")" && pwd)" || return 1
  base="$(basename "$1")"
  if have sha256sum; then
    (cd "$dir" && sha256sum -c --quiet "$base")
  else
    (cd "$dir" && shasum -a 256 -c "$base" >/dev/null)
  fi
}

# fetch_release_tree DEST TAG — download the TAG release tarball + .sha256,
# verify the checksum (die on ANY failure), and unpack the tree into DEST.
fetch_release_tree() {
  local dest="$1" tag="$2"
  local slug="${LLMSYS_REPO_SLUG:-llmsyscore/llm-systems-manager}"
  local base_url="${LLMSYS_RELEASE_BASE_URL:-https://github.com/$slug/releases/download}"
  local asset="llm-systems-manager-$tag.tar.gz" work
  have curl || die "curl is required to download the release tarball"
  have tar  || die "tar is required to unpack the release tarball"
  have sha256sum || have shasum \
    || die "need sha256sum or shasum to verify the release tarball — install coreutils, or set LLMSYS_SOURCE=git"
  work="$(mktemp -d /tmp/llmsys-release.XXXXXX)"
  log "downloading release $tag ($asset)"
  curl -fsSL "$base_url/$tag/$asset" -o "$work/$asset" \
    || { rm -rf "$work"; die "download failed: $base_url/$tag/$asset — check the tag name (releases: https://github.com/$slug/releases)"; }
  curl -fsSL "$base_url/$tag/$asset.sha256" -o "$work/$asset.sha256" \
    || { rm -rf "$work"; die "checksum download failed: $base_url/$tag/$asset.sha256 — refusing to install an unverified tarball"; }
  verify_sha256 "$work/$asset.sha256" \
    || { rm -rf "$work"; die "SHA-256 MISMATCH for $asset — refusing to install (corrupted or tampered download)"; }
  ok "checksum verified: $asset"
  tar -xzf "$work/$asset" -C "$work" \
    || { rm -rf "$work"; die "failed to extract $asset"; }
  [[ -f "$work/llm-systems-manager-$tag/tools/installer/lib-common.sh" ]] \
    || { rm -rf "$work"; die "unexpected tarball layout — llm-systems-manager-$tag/tools/installer/ missing from $asset"; }
  mv "$work/llm-systems-manager-$tag" "$dest" \
    || { rm -rf "$work"; die "failed to move the unpacked release into $dest"; }
  printf '%s\n' "$tag" > "$dest/.llmsys-release"
  rm -rf "$work"
  ok "staged release $tag → $dest"
}

# acquire_source_tree DEST — stage the source tree at DEST. Default fetches
# the LLMSYS_RELEASE_TAG (or latest) release; LLMSYS_SOURCE=git clones main.
acquire_source_tree() {
  local dest="${1:-$LLMSYS_CLONE_TMP}" tag="${LLMSYS_RELEASE_TAG:-}"
  case "${LLMSYS_SOURCE:-release}" in
    release|git) ;;
    local) die "LLMSYS_SOURCE=local needs a pre-staged tree — run install.sh --source local (it passes REPO_SRC), or set REPO_SRC to the extracted tree yourself" ;;
    *) die "LLMSYS_SOURCE must be 'release', 'git', or 'local' (got: '${LLMSYS_SOURCE:-}')" ;;
  esac
  if [[ "${LLMSYS_SOURCE:-release}" == "git" ]]; then
    require_git
    clone_repo "$dest"
    return 0
  fi
  if [[ -z "$tag" ]]; then
    tag="$(resolve_latest_release_tag)" || tag=""
    if [[ -z "$tag" ]]; then
      warn "no GitHub release found for ${LLMSYS_REPO_SLUG:-llmsyscore/llm-systems-manager} — falling back to a git clone of main"
      require_git
      clone_repo "$dest"
      return 0
    fi
  fi
  if [[ -f "$dest/.llmsys-release" ]] \
     && [[ "$(cat "$dest/.llmsys-release" 2>/dev/null)" == "$tag" ]]; then
    # Marker is written last, so its presence means a complete staged tree.
    assert_staging_dir_owner "$dest"
    ok "release $tag already staged at $dest — reusing"
    return 0
  fi
  if [[ -e "$dest" ]]; then
    # Only replace trees this installer staged (git clone or release unpack).
    [[ -e "$dest/.git" || -f "$dest/.llmsys-release" ]] \
      || die "$dest exists and isn't a staging tree this installer created — remove or rename it first"
    assert_staging_dir_owner "$dest"
    rm -rf "$dest"
  fi
  fetch_release_tree "$dest" "$tag"
}

# ── Deploy clone into INSTALL_DIR (with backup of existing config) ──────────
deploy_into_install_dir() {
  local src="$1" dest="${2:-$LLMSYS_INSTALL_DIR}"
  shift 2 || true
  local extra_excludes=("$@")   # caller-supplied paths to omit (e.g. unused service tree)
  detect_sudo

  if [[ -d "$dest" ]]; then
    if [[ "${CQ_OVERWRITE_DIR:-0}" == 1 ]]; then
      log "$dest exists; its program files are replaced"
    elif [[ -t 0 ]]; then
      warn "$dest already exists."
      confirm "  Overwrite (rsync new files in; existing config backed up)?" n \
        || die "Aborted by user."
    else
      log "$dest exists; non-interactive — proceeding with rsync (config backed up)"
    fi
    # Back up live config if present
    if [[ -f "$dest/config/llm-systems.toml" ]]; then
      local stamp
      stamp="$(date +%Y%m%d-%H%M%S)"
      $SUDO cp -a "$dest/config/llm-systems.toml" \
                  "$dest/config/llm-systems.toml.bak.$stamp"
      ok "backed up existing config → llm-systems.toml.bak.$stamp"
    fi
  fi

  have rsync || offer_apt_install rsync || die "rsync required"
  $SUDO mkdir -p "$dest"
  # Strip dev-only artifacts. .git is the full repo, .claude is Claude Code
  # session state, .github is CI config — none belong in a production deploy.
  local rsync_extra=()
  if (( ${#extra_excludes[@]} > 0 )); then
    for e in "${extra_excludes[@]}"; do rsync_extra+=("--exclude=$e"); done
    log "deploy excludes (mode-specific): ${extra_excludes[*]}"
  fi
  # If we're re-deploying over an existing tree and now excluding a subdir
  # that was deployed previously, rsync won't remove it. Wipe stale
  # service trees explicitly so the install matches the mode.
  for e in "${extra_excludes[@]}"; do
    local stale="$dest/${e%/}"
    if $SUDO test -d "$stale"; then
      $SUDO rm -rf "$stale"
      ok "removed stale tree $stale (excluded by current mode)"
    fi
  done
  $SUDO rsync -a \
              --exclude='.git' --exclude='.git/' \
              --exclude='.gitignore' --exclude='.gitattributes' \
              --exclude='.github' --exclude='.github/' \
              --exclude='.claude' --exclude='.claude/' \
              --exclude='.llmsys-release' \
              --exclude='venv/' --exclude='__pycache__/' \
              --exclude='data/' --exclude='backups/' \
              --exclude='plans/' \
              --exclude='tests/' --exclude='pytest.ini' \
              --exclude='requirements-dev.txt' \
              --exclude='.pytest_cache/' \
              --exclude='node_modules/' --exclude='test/' \
              --exclude='/docker/' --exclude='docker-compose.yml' \
              --exclude='.dockerignore' --exclude='.env.example' \
              --exclude='/design/' --exclude='/devel/' \
              --exclude='/docs/screenshots/' --exclude='/tools/packaging/' \
              --exclude='/tools/kit/' \
              --exclude='/website/' --exclude='/demo/' \
              --exclude='ci-*.sh' --exclude='/dist/' \
              "${rsync_extra[@]}" \
              "$src/" "$dest/"
  stamp_release_marker "$src" "$dest"
  $SUDO chown -R "$LLMSYS_RUN_USER:$LLMSYS_RUN_GROUP" "$dest"
  ok "deployed $src → $dest (owner $LLMSYS_RUN_USER:$LLMSYS_RUN_GROUP)"
}

# stamp_release_marker SRC DEST — write DEST/RELEASE with the staged tree's
# tag: .llmsys-release, else a substituted SRC/RELEASE, else git describe.
stamp_release_marker() {
  local src="$1" dest="${2:-$LLMSYS_INSTALL_DIR}" tag=""
  # Callers chown DEST afterwards.
  if [[ -f "$src/.llmsys-release" ]]; then
    tag="$(cat "$src/.llmsys-release" 2>/dev/null)" || tag=""
    [[ "$tag" == \$Format:* ]] && tag=""
  fi
  if [[ -z "$tag" && -f "$src/RELEASE" ]]; then
    tag="$(cat "$src/RELEASE" 2>/dev/null)" || tag=""
    [[ "$tag" == \$Format:* ]] && tag=""
  fi
  if [[ -z "$tag" && -e "$src/.git" ]] && have git; then
    tag="$(git -C "$src" describe --tags 2>/dev/null)" || tag=""
  fi
  if [[ -z "$tag" ]]; then
    warn "could not determine a release tag for $src — $dest/RELEASE left as staged; the dashboard's update check will have nothing to compare"
    return 0
  fi
  # Write then rename, so a reader never sees an empty marker.
  { printf '%s\n' "$tag" | $SUDO tee "$dest/RELEASE.tmp" >/dev/null \
      && $SUDO mv -f "$dest/RELEASE.tmp" "$dest/RELEASE"; } \
    || { $SUDO rm -f "$dest/RELEASE.tmp" 2>/dev/null; warn "could not write $dest/RELEASE"; return 0; }
  ok "stamped release marker: $tag"
}

# ── Upstream-removed path pruning (removed-paths.manifest) ──────────────────
# Shared by update.sh and install.sh; component_wanted()/backup_path()/DRY_RUN
# are honored when the caller defines them, else a sibling .bak is kept.

# Parses <manifest> into the REMOVED_FILES / REMOVED_TOML_KEYS globals.
load_removed_paths_manifest() {
  local manifest="$1" _d _pr _v
  REMOVED_FILES=()
  REMOVED_TOML_KEYS=()
  [[ -f "$manifest" ]] || return 0
  while IFS='|' read -r _d _pr _v; do
    [[ -z "$_d" || "$_d" == \#* ]] && continue
    case "$_d" in
      file)     REMOVED_FILES+=("$_v") ;;
      toml-key) REMOVED_TOML_KEYS+=("$_v") ;;
      *)        warn "removed-paths.manifest: unknown directive '$_d' — skipped" ;;
    esac
  done < "$manifest"
}

# _prune_component_key <path> — maps a manifest path to its component key.
_prune_component_key() {
  case "$1" in
    llm-systems-manager/*)      echo "manager" ;;
    llm-systems-alarm-engine/*) echo "alarm-engine" ;;
    agent/*)                    echo "agent" ;;
    *)                          echo "installer" ;;
  esac
}

# Deletes REMOVED_FILES entries (plus their stale __pycache__ bytecode)
# under <install_dir>.
prune_removed_files() {
  local install_dir="$1" _rel _target _stem _pycache _stale_pyc _pyc_gone
  local _pruned=0
  (( ${#REMOVED_FILES[@]} > 0 )) || return 0
  for _rel in "${REMOVED_FILES[@]}"; do
    # Reject absolute paths, "..", and protected trees.
    if [[ "$_rel" = /* || "/$_rel/" == *"/../"* ]]; then
      warn "manifest path rejected (absolute or ..): $_rel"; continue
    fi
    case "/$_rel/" in
      */data/*|*/config/*|*/backups/*|*/venv/*)
        warn "manifest path rejected (protected tree): $_rel"; continue ;;
    esac
    if declare -F component_wanted >/dev/null; then
      component_wanted "$(_prune_component_key "$_rel")" || continue
    fi
    _target="$install_dir/$_rel"
    if $SUDO test -f "$_target"; then
      if (( ${DRY_RUN:-0} )); then
        log "[dry-run] would remove $_target"
      else
        if declare -F backup_path >/dev/null; then
          backup_path "$_target" >/dev/null
        elif ! $SUDO cp -a "$_target" "$_target.bak.$(date +%Y%m%d-%H%M%S)"; then
          warn "backup of $_target failed — leaving it in place"; continue
        fi
        $SUDO rm -f "$_target"
        ok "removed $_target"
      fi
      _pruned=$((_pruned+1))
    fi
    # Removes the module's stale __pycache__ bytecode, even when the .py is
    # itself already gone.
    if [[ "$_rel" == *.py ]]; then
      _stem="$(basename "$_rel" .py)"
      _pycache="$(dirname "$_target")/__pycache__"
      if $SUDO test -d "$_pycache"; then
        if (( ${DRY_RUN:-0} )); then
          _stale_pyc="$($SUDO find "$_pycache" -maxdepth 1 -name "${_stem}.cpython-*.pyc" 2>/dev/null | head -1)"
          [[ -n "$_stale_pyc" ]] && { log "[dry-run] would remove stale bytecode ${_stem}.cpython-*.pyc"; _pruned=$((_pruned+1)); }
        else
          _pyc_gone="$($SUDO find "$_pycache" -maxdepth 1 -name "${_stem}.cpython-*.pyc" -print -delete 2>/dev/null || true)"
          if [[ -n "$_pyc_gone" ]]; then
            ok "removed stale bytecode: $(printf '%s' "$_pyc_gone" | tr '\n' ' ')"
            _pruned=$((_pruned+1))
          fi
        fi
      fi
    fi
  done
  if (( _pruned == 0 )); then
    ok "no stale upstream-removed files present"
  fi
}

# Prunes REMOVED_TOML_KEYS from <live_toml> via toml_reconcile.py at <script>.
prune_removed_toml_keys() {
  local live_toml="$1" script="$2" _tmp _pruned_toml _count _bak
  (( ${#REMOVED_TOML_KEYS[@]} > 0 )) || return 0
  [[ -f "$live_toml" ]] || return 0
  log "pruning upstream-removed keys from $(basename "$live_toml")"
  if (( ${DRY_RUN:-0} )); then
    log "[dry-run] would prune any of ${#REMOVED_TOML_KEYS[@]} manifest key(s) present in live TOML"
    return 0
  fi
  _tmp="$(mktemp)"
  if _pruned_toml="$($SUDO python3 "$script" prune \
                       "$live_toml" "${REMOVED_TOML_KEYS[@]}" 2>"$_tmp")"; then
    _count="$(awk -F= '/^PRUNED=/{print $2}' "$_tmp")"
    if [[ "${_count:-0}" == "0" ]]; then
      ok "no upstream-removed keys present in live TOML"
    else
      if declare -F backup_path >/dev/null; then
        _bak="$(backup_path "$live_toml")"
      else
        _bak="$live_toml.bak.$(date +%Y%m%d-%H%M%S)"
        if ! $SUDO cp -a "$live_toml" "$_bak"; then
          warn "backup of $live_toml failed — key prune skipped"
          rm -f "$_tmp"; return 0
        fi
      fi
      [[ -n "$_bak" ]] && ok "  backed up live TOML → $_bak"
      printf '%s\n' "$_pruned_toml" | $SUDO tee "$live_toml" >/dev/null
      $SUDO chmod 0600 "$live_toml"
      $SUDO chown "$LLMSYS_RUN_USER:$LLMSYS_RUN_GROUP" "$live_toml"
      ok "pruned $_count upstream-removed key(s) from $live_toml:"
      grep -E '^  - ' "$_tmp" | sed 's/^/    /'
    fi
    rm -f "$_tmp"
  else
    warn "TOML key prune failed — live config untouched (see $_tmp)"
  fi
}

# Restores the example's section/key layout in <live_toml> via <script>.
# Refuses any move that would change what the config parses to.
reorder_live_toml() {
  local live_toml="$1" script="$2" example="$3" _tmp _out _moved _bak _rc
  [[ -f "$live_toml" && -f "$example" ]] || return 0
  log "checking $(basename "$live_toml") layout against the upstream reference"
  if (( ${DRY_RUN:-0} )); then
    log "[dry-run] would move any misplaced sections/keys into example order"
    return 0
  fi
  _tmp="$(mktemp)"
  if _out="$($SUDO python3 "$script" reorder "$live_toml" "$example" 2>"$_tmp")"; then
    _rc=0
  else
    _rc=$?
  fi
  if (( _rc != 0 )); then
    if (( _rc == 3 )); then
      warn "layout repair refused — it would have changed the config; live TOML untouched"
    else
      warn "layout repair failed (exit $_rc) — live TOML untouched (see $_tmp)"
    fi
    grep -E '^(VALIDATE_FAILED|PARSE_FAILED)' "$_tmp" | sed 's/^/    /' || true
    return 0
  fi
  _moved="$(awk -F= '/^MOVED=/{print $2}' "$_tmp")"
  grep -E '^MISPLACED' "$_tmp" | sed 's/^/    /' || true
  if [[ "${_moved:-0}" == "0" ]] && ! grep -q '^STALE_COMMENT' "$_tmp"; then
    ok "config layout already matches the upstream reference"
    rm -f "$_tmp"
    return 0
  fi
  if declare -F backup_path >/dev/null; then
    _bak="$(backup_path "$live_toml")"
  else
    _bak="$live_toml.bak.$(date +%Y%m%d-%H%M%S)"
    $SUDO cp -a "$live_toml" "$_bak" || {
      warn "backup of $live_toml failed — layout repair skipped"
      rm -f "$_tmp"; return 0
    }
  fi
  [[ -n "$_bak" ]] && ok "  backed up live TOML → $_bak"
  printf '%s\n' "$_out" | $SUDO tee "$live_toml" >/dev/null
  $SUDO chmod 0600 "$live_toml"
  $SUDO chown "$LLMSYS_RUN_USER:$LLMSYS_RUN_GROUP" "$live_toml"
  ok "moved ${_moved:-0} misplaced section/key block(s) into example order"
  grep -E '^STALE_COMMENT' "$_tmp" | sed 's/^/    /' || true
  rm -f "$_tmp"
}

# ── URL sanitization ────────────────────────────────────────────────────────
# Normalize operator input into a fully-qualified URL. Accepts:
#   1.1.1.1                    → http://1.1.1.1:<default_port>
#   1.1.1.1:1234               → http://1.1.1.1:1234
#   http://1.1.1.1             → http://1.1.1.1:<default_port>
#   http://1.1.1.1:5000        → http://1.1.1.1:5000
#   https://host.tld           → https://host.tld     (no port forced; HTTPS=443)
#   host.example.com           → http://host.example.com:<default_port>
# Trims trailing slashes. Empty input echoes empty.
#
# Usage: sanitized="$(sanitize_url "$input" 5000)"
sanitize_url() {
  local raw="${1:-}" default_port="${2:-}"
  [[ -z "$raw" ]] && { printf ''; return 0; }
  # trim leading + trailing whitespace
  raw="${raw#"${raw%%[![:space:]]*}"}"
  raw="${raw%"${raw##*[![:space:]]}"}"
  raw="${raw%/}"                        # trim one trailing slash
  # Add scheme if missing. Anything starting with http:// or https:// keeps it.
  if [[ ! "$raw" =~ ^https?:// ]]; then
    raw="http://$raw"
  fi
  # Already has a port? Match scheme://host:NNNN[/...]
  if [[ "$raw" =~ ^https?://[^/]+:[0-9]+(/.*)?$ ]]; then
    printf '%s' "$raw"; return 0
  fi
  # No port — append default if caller supplied one. HTTPS without default is
  # left alone (browser uses 443).
  if [[ -z "$default_port" ]]; then
    printf '%s' "$raw"; return 0
  fi
  local scheme rest
  scheme="${raw%%://*}"; rest="${raw#*://}"
  # rest may contain a path after the host; split it.
  local host path=""
  if [[ "$rest" == *"/"* ]]; then
    host="${rest%%/*}"; path="/${rest#*/}"
  else
    host="$rest"
  fi
  printf '%s://%s:%s%s' "$scheme" "$host" "$default_port" "$path"
}

# Token-handoff file consumed by install-config-bootstrap.sh. install.sh
# sets a trap-unlinked mktemp path; ad-hoc sub-script runs use this default.
: "${LLMSYS_INFLUXDB_TOKEN_FILE:=${LLMSYS_INSTALL_DIR}/data/influxdb.env}"
export LLMSYS_INFLUXDB_TOKEN_FILE


# ── URL helpers ────────────────────────────────────────────────────────────
# Pull host or port out of a sanitize_url-shaped URL (scheme://host[:port][/...]).
# Both return empty when the URL doesn't match the expected shape.
url_host() {
  printf '%s' "${1:-}" | sed -nE 's#^https?://([^:/]+).*#\1#p'
}
url_port() {
  printf '%s' "${1:-}" | sed -nE 's#^https?://[^:/]+:([0-9]+).*#\1#p'
}


# Write the five-key INFLUX_* env handoff file at mode 0600. Shared by
# install-influxdb.sh and resolve-influxdb.sh so the file shape stays in
# one place. Arguments: PATH URL ORG OP_TOKEN METRICS_TOKEN ROLLUP_TOKEN.
write_influx_token_file() {
  local path="$1" url="$2" org="$3" op="$4" metrics="$5" rollup="$6"
  local v dir
  for v in "$url" "$org" "$op" "$metrics" "$rollup"; do
    case "$v" in *$'\n'*) die "refusing to write $path: value contains a newline" ;; esac
  done
  dir="$(dirname "$path")"
  # Literal KEY=value lines, consumed by read_influx_token_file.
  local body
  body="$(
    printf '# InfluxDB token handoff — parsed by read_influx_token_file (strict\n'
    printf '# KEY=value, never executed). Do not edit by hand.\n'
    printf 'INFLUX_HOST=%s\n' "$url"
    printf 'INFLUX_ORG=%s\n' "$org"
    printf 'INFLUX_OPERATOR_TOKEN=%s\n' "$op"
    printf 'INFLUX_METRICS_TOKEN=%s\n' "$metrics"
    printf 'INFLUX_METRICS_ROLLUP_TOKEN=%s\n' "$rollup"
  )"
  if [[ -w "$dir" && ( ! -e "$path" || -w "$path" ) ]]; then
    install -m 0600 /dev/null "$path"
    printf '%s\n' "$body" > "$path"
  else
    if [[ ! -d "$dir" ]]; then
      $SUDO install -d -m 0755 "$dir"
      # data/ is also the manager's runtime dir; own it as the run user.
      id "$LLMSYS_RUN_USER" >/dev/null 2>&1 \
        && $SUDO chown "$LLMSYS_RUN_USER:$LLMSYS_RUN_GROUP" "$dir"
    fi
    $SUDO install -m 0600 /dev/null "$path"
    printf '%s\n' "$body" | $SUDO tee "$path" >/dev/null
  fi
  # Persistent copy is owned by the run user (#432); a handoff in a sticky
  # temp dir stays with the caller so its EXIT trap can unlink it (#1139).
  if [[ ! -k "$dir" ]] && id "$LLMSYS_RUN_USER" >/dev/null 2>&1; then
    ${SUDO:-} chown "$LLMSYS_RUN_USER:$LLMSYS_RUN_GROUP" "$path" 2>/dev/null || true
  fi
}

# Strict parser for the handoff file: assigns only the five INFLUX_* keys,
# taking values as literal text — file contents are never executed.
read_influx_token_file() {
  local path="$1" line key
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    case "$line" in ''|'#'*) continue ;; esac
    key="${line%%=*}"
    case "$key" in
      INFLUX_HOST|INFLUX_ORG|INFLUX_OPERATOR_TOKEN|INFLUX_METRICS_TOKEN|INFLUX_METRICS_ROLLUP_TOKEN)
        printf -v "$key" '%s' "${line#*=}" ;;
      *)
        warn "ignoring unexpected line in $path" ;;
    esac
  done < <($SUDO cat "$path")
}


# ── Hostname resolution ────────────────────────────────────────────────────
# Bare IP literals pass through; hostnames go through getent (which honors
# both /etc/hosts and DNS). On miss, surface a clear suggestion + offer to
# patch /etc/hosts in interactive mode. Returns 0 if resolvable (or the
# operator opted to add the entry), non-zero otherwise. Safe to call in
# non-interactive mode — never prompts there, just warns and returns 1.
#
# Usage: check_resolves <host_or_ip> [<label_for_messages>]
check_resolves() {
  local host="$1" label="${2:-host}"
  [[ -z "$host" ]] && return 0
  # IPv4 literal or anything that looks IPv6-ish (contains a colon) short-
  # circuits — getent would accept these too, but skipping the resolver
  # call avoids any /etc/nsswitch surprises on hosts with funky DNS setups.
  if [[ "$host" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || [[ "$host" == *:* ]]; then
    return 0
  fi
  # `timeout 2` caps DNS stalls: glibc's resolver defaults to 5s × 2 tries,
  # which compounds across the 3+ check_resolves sites in the install flow.
  if timeout 2 getent ahosts "$host" >/dev/null 2>&1; then
    return 0
  fi
  warn "$label '$host' does not resolve via /etc/hosts or DNS"
  warn "  → manager → AE → InfluxDB calls and the install's cross-host"
  warn "    health probes will all fail with NXDOMAIN until this is fixed."
  if [[ ! -t 0 ]]; then
    return 1
  fi
  confirm "  Add an /etc/hosts entry for '$host' now?" n || return 1
  ui_ask ip "IP address for $host" ""
  if [[ ! "$ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    warn "  '$ip' is not a valid IPv4 address — skipping"
    return 1
  fi
  # grep -F + word-boundary via the surrounding spaces is overly strict
  # (would miss tab-separated entries), so keep -E. Hostname metachar
  # collisions in /etc/hosts in practice are vanishingly rare.
  if grep -qE "[[:space:]]$host([[:space:]]|\$)" /etc/hosts 2>/dev/null; then
    warn "  /etc/hosts already mentions $host — refusing to add a duplicate"
    return 1
  fi
  printf '%s\t%s\n' "$ip" "$host" | ${SUDO:-} tee -a /etc/hosts >/dev/null \
    || { warn "  failed to append to /etc/hosts"; return 1; }
  ok "  added '$ip $host' to /etc/hosts"
  timeout 2 getent ahosts "$host" >/dev/null 2>&1 || {
    warn "  entry written but still not resolving — nsswitch / nscd issue?"
    return 1
  }
  return 0
}

# ── Primary LAN IP ─────────────────────────────────────────────────────────
# _is_virtual_iface <name> — true for docker/podman/libvirt/veth/cni bridges.
_is_virtual_iface() {
  case "$1" in
    docker*|br-*|virbr*|veth*|lxc*|lxd*|cni*|podman*|flannel*|cali*|tun*|tap*|wg*|zt*|tailscale*) return 0 ;;
    *) return 1 ;;
  esac
}

# detect_primary_ip — print this host's LAN IPv4: LLMSYS_PRIMARY_IP override,
# else the default-route source, else the first global IPv4 on a non-virtual NIC.
detect_primary_ip() {
  local ip line ifname addr first=""
  if [[ -n "${LLMSYS_PRIMARY_IP:-}" ]]; then
    printf '%s\n' "$LLMSYS_PRIMARY_IP"
    return 0
  fi
  ip="$(ip -4 route get 1.1.1.1 2>/dev/null | sed -nE 's/.* src ([0-9.]+).*/\1/p' | head -1)"
  if [[ -n "$ip" && "$ip" != 127.* ]]; then
    printf '%s\n' "$ip"
    return 0
  fi
  while IFS= read -r line; do
    ifname="$(printf '%s' "$line" | awk '{print $2}')"
    addr="$(printf '%s' "$line" | awk '{print $4}')"
    addr="${addr%%/*}"
    [[ "$addr" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || continue
    [[ "$addr" == 127.* || "$addr" == 169.254.* ]] && continue
    [[ -z "$first" ]] && first="$addr"
    _is_virtual_iface "$ifname" && continue
    printf '%s\n' "$addr"
    return 0
  done < <(ip -4 -o addr show scope global 2>/dev/null || true)
  if [[ -z "$first" ]]; then
    first="$(hostname -I 2>/dev/null | tr ' ' '\n' | grep -m1 -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' || true)"
  fi
  printf '%s\n' "${first:-127.0.0.1}"
}

# ── HTTP probe ──────────────────────────────────────────────────────────────
# -4 forces IPv4: uvicorn `--host 0.0.0.0` only binds IPv4, and on some
# distros `localhost` resolves to ::1 first. curl's documented fallback
# to A records sometimes loses within our 5s budget, producing HTTP 000
# for a service that's actually healthy on 127.0.0.1.
probe_url() {
  local url="$1" code
  code="$(curl -4 -s -m 5 -o /dev/null -w '%{http_code}' "$url" 2>/dev/null)" || code="000"
  echo "${code:-000}"
}

# TCP-listener probe via bash's built-in /dev/tcp — no curl, no app stack.
# Returns 0 if the kernel accepts a TCP connect to host:port within ~1s,
# 1 otherwise. We don't care about the HTTP response here; the application
# health surface is exposed on the Admin tab's system-health card.
_tcp_open() {
  local host="$1" port="$2"
  # Subshell so the 2>/dev/null applies to bash's own "Connection
  # refused" / "No route to host" output. Inline `exec ... 2>/dev/null`
  # in the current shell leaks those errors on some bash builds —
  # bash prints them via the parent shell's stderr before honoring
  # the redirection on the exec line.
  ( exec 9<>/dev/tcp/"$host"/"$port" ) 2>/dev/null
}

# Used by the universal installer's final summary.
# Combines two signals: systemd thinks the unit is active AND the kernel
# accepts a TCP connection to the configured port. That answers "the
# service is up and bound" without depending on any app-layer endpoint
# response — which is the only thing flaky enough to falsely fail this
# probe on snapshot-fresh boxes.
# report_service_health LABEL URL [UNIT] — TCP port open + unit active.
# A 4th arg is taken as UNIT for callers that still pass a status column.
report_service_health() {
  local label="$1" url="$2" unit="${3:-}"
  (( $# >= 4 )) && unit="$4"
  local host port active=true bound=false attempts=5 i
  # Extract host:port from http://host:port[/path]. Defaults: 80 / 443.
  host="$(url_host "$url")"
  port="$(url_port "$url")"
  case "$url" in
    https://*) port="${port:-443}" ;;
    *)         port="${port:-80}"  ;;
  esac
  for ((i=1; i<=attempts; i++)); do
    if _tcp_open "$host" "$port"; then bound=true; break; fi
    (( i < attempts )) && sleep 2
  done
  if [[ -n "$unit" ]]; then
    if ! systemctl is-active --quiet "$unit"; then active=false; fi
  fi
  if $bound && $active; then
    ok "$label  → $url  (port $port open${unit:+, $unit active})"
    return 0
  else
    local why
    if   ! $active && ! $bound; then why="unit inactive AND port $port unreachable"
    elif ! $active;              then why="unit inactive"
    else                              why="port $port unreachable after $attempts attempts"; fi
    err "$label  → $url  ($why)"
    return 1
  fi
}

# ── Telemetry: consent, payload preview, send, retry job ───────────────────
LLMSYS_TELEMETRY_DEFAULT_ENDPOINT="https://reports.llmsysmanager.com/v1/event"

# Python with the stdlib the payload builder needs (3.11+ for tomllib is not required here).
telemetry_python() {
  local c
  for c in "${LLMSYS_INSTALL_DIR:-/opt/llm-systems-manager}/llm-systems-manager/venv/bin/python3" python3; do
    command -v "$c" >/dev/null 2>&1 && { printf '%s\n' "$c"; return 0; }
  done
  return 1
}

# telemetry_endpoint — report endpoint: https env override or the default.
telemetry_endpoint() {
  case "${LLMSYS_TELEMETRY_ENDPOINT:-}" in
    https://*) printf '%s\n' "$LLMSYS_TELEMETRY_ENDPOINT" ;;
    *) printf '%s\n' "$LLMSYS_TELEMETRY_DEFAULT_ENDPOINT" ;;
  esac
}

# telemetry_source_of TREE — "SOURCE TAG" for a staged tree: .git = git, .llmsys-release = release, else local.
telemetry_source_of() {
  local tag=""
  if [[ -e "$1/.git" ]]; then
    printf 'git \n'; return 0
  fi
  if [[ -f "$1/.llmsys-release" ]]; then
    tag="$(head -n1 "$1/.llmsys-release" 2>/dev/null | awk '{print $1}')"
    [[ "$tag" == \$Format* ]] && tag=""
    printf 'release %s\n' "$tag"; return 0
  fi
  if [[ -f "$1/RELEASE" ]]; then
    tag="$(head -n1 "$1/RELEASE" 2>/dev/null | awk '{print $1}')"
    [[ "$tag" == \$Format* ]] && tag=""
  fi
  printf 'local %s\n' "$tag"
}

# telemetry_export_source TREE — exports LLMSYS_TELEMETRY_SOURCE / LLMSYS_TELEMETRY_RELEASE unless already set.
telemetry_export_source() {
  [[ -n "${LLMSYS_TELEMETRY_SOURCE:-}" ]] && return 0
  local s t
  read -r s t < <(telemetry_source_of "$1")
  export LLMSYS_TELEMETRY_SOURCE="$s" LLMSYS_TELEMETRY_RELEASE="${LLMSYS_TELEMETRY_RELEASE:-$t}"
}

# telemetry_payload EVENT CHANNEL MODE OUTCOME DATA_DIR VERSION ROOT — JSON on stdout; release from RELEASE.
telemetry_payload() {
  local py rel="" f; py="$(telemetry_python)" || return 1
  for f in "$7/RELEASE" "$7/.llmsys-release" "${LLMSYS_INSTALL_DIR:-/nonexistent}/RELEASE"; do
    [[ -f "$f" ]] || continue
    rel="$(head -n1 "$f" 2>/dev/null | awk '{print $1}')"
    [[ -n "$rel" && "$rel" != \$Format* ]] && break
    rel=""
  done
  [[ -n "$rel" ]] || rel="${LLMSYS_TELEMETRY_RELEASE:-}"
  local b="$7/llm-systems-manager/backend/telemetry.py" src=()
  grep -q -- '"--source"' "$b" 2>/dev/null && src=(--source "${LLMSYS_TELEMETRY_SOURCE:-}")
  [[ -n "${LLMSYS_TELEMETRY_PROVIDER:-}" ]] && grep -q -- '"--provider"' "$b" 2>/dev/null \
    && src+=(--provider "$LLMSYS_TELEMETRY_PROVIDER")
  # Agent-only run facts: llama.cpp install and backend, approval, model count.
  if grep -q -- '"--llama-install"' "$b" 2>/dev/null; then
    [[ -n "${LLMSYS_TELEMETRY_LLAMA_INSTALL:-}" ]] && src+=(--llama-install "$LLMSYS_TELEMETRY_LLAMA_INSTALL")
    [[ -n "${LLMSYS_TELEMETRY_LLAMA_BACKEND:-}" ]] && src+=(--llama-backend "$LLMSYS_TELEMETRY_LLAMA_BACKEND")
    [[ -n "${LLMSYS_TELEMETRY_APPROVED:-}" ]] && src+=(--approved "$LLMSYS_TELEMETRY_APPROVED")
    [[ -n "${LLMSYS_TELEMETRY_MODELS:-}" ]] && src+=(--models "$LLMSYS_TELEMETRY_MODELS")
  fi
  "$py" -I "$b" payload --event "$1" --channel "$2" \
    --mode "$3" --outcome "$4" --data-dir "$5" --version "$6" --root "$7" --release "$rel" \
    ${src[@]+"${src[@]}"}
}

# telemetry_do_not_track — rc 0 when DO_NOT_TRACK is set (non-empty, not 0/false).
telemetry_do_not_track() {
  local v
  v="$(printf '%s' "${DO_NOT_TRACK:-}" | tr '[:upper:]' '[:lower:]')"
  [[ -n "$v" && "$v" != "0" && "$v" != "false" ]]
}

# telemetry_consent — exports LLMSYS_TELEMETRY / LLMSYS_HEARTBEAT (0|1) and LLMSYS_TELEMETRY_REASON.
telemetry_consent() {
  local t="${LLMSYS_TELEMETRY:-}" h="${LLMSYS_HEARTBEAT:-}" reason="default"
  if telemetry_do_not_track; then
    t=0; h=0; reason="do_not_track"
    log "Reports off: DO_NOT_TRACK is set"
  elif [[ -n "${CI:-}" ]]; then
    t=0; h=0; reason="ci"
    log "Install report skipped: CI is set"
  elif [[ -n "$t" || -n "$h" ]]; then
    reason="env"
    [[ "${t:-1}" == "1" ]] && t=1 || t=0
    [[ "$h" == "1" ]] || h=0
  elif [[ -t 0 ]]; then
    reason="prompt"
    echo
    echo "  Anonymous reports tell the project which systems it runs on and how many installs are in use."
    echo "  Nothing in them identifies you: no names, addresses, paths or tokens."
    if [[ -n "${LLMSYS_TELEMETRY_PREVIEW:-}" ]]; then
      echo "  This is the install report that would be sent:"
      printf '%s\n' "$LLMSYS_TELEMETRY_PREVIEW" | sed 's/^/    /'
    fi
    t=0; h=0
    if ui_confirm "Send anonymous install and crash reports and a daily check-in (version, operating system, install channel)?" y; then t=1; fi
    if ui_confirm "Also send a daily diagnostic report (version, OS, hardware, agent count, uptime, feature use counts)?" n; then h=1; fi
  else
    t=1; h=0
  fi
  export LLMSYS_TELEMETRY="$t" LLMSYS_HEARTBEAT="$h" LLMSYS_TELEMETRY_REASON="$reason"
}

# telemetry_log LOGF LINE — append a line unless LOGF is a symlink.
telemetry_log() {
  [[ -L "$1" ]] && return 0
  printf '%s\n' "$2" >> "$1" 2>/dev/null || true
}

# telemetry_report EVENT CHANNEL MODE OUTCOME DATA_DIR VERSION ROOT ENDPOINT — never fails the caller.
# A staged /tmp root is removed on every path except a spawned retry job, which removes it itself.
telemetry_report() {
  _TELEMETRY_KEEP_ROOT=""
  _telemetry_report_run "$@"
  [[ "$_TELEMETRY_KEEP_ROOT" == "$7" ]] || telemetry_drop_staged "$7"
  return 0
}

_telemetry_report_run() {
  [[ -z "${CI:-}" ]] || return 0
  [[ "${LLMSYS_TELEMETRY:-0}" == "1" ]] || return 0
  ! telemetry_do_not_track || return 0
  local event="$1" channel="$2" mode="$3" outcome="$4" dir="$5" ver="$6" root="$7" ep="$8"
  local py tmp pend="$5/telemetry-pending.json" logf="$5/telemetry.log" bg=(nohup)
  py="$(telemetry_python)" || return 0
  [[ -L "$dir" || ! -d "$dir" ]] && return 0
  tmp="$(mktemp "$dir/.telemetry-pending.XXXXXX")" || return 0
  telemetry_payload "$event" "$channel" "$mode" "$outcome" "$dir" "$ver" "$root" > "$tmp" 2>/dev/null \
    || { rm -f "$tmp"; return 0; }
  mv -f "$tmp" "$pend" 2>/dev/null || { rm -f "$tmp"; return 0; }
  if curl -fsS --max-time 5 -o /dev/null -H 'Content-Type: application/json' --data-binary "@$pend" "$ep" 2>/dev/null; then
    mv -f "$pend" "$dir/telemetry-last.json"
    telemetry_log "$logf" "$(date -u +%FT%TZ) attempt 1 ok ($event)"
    ok "${event} report sent"
  else
    telemetry_log "$logf" "$(date -u +%FT%TZ) attempt 1 failed ($event)"
    log "${event} report queued; retrying in the background"
    command -v setsid >/dev/null 2>&1 && bg=(setsid nohup)
    "${bg[@]}" bash "$root/tools/installer/telemetry-retry.sh" "$pend" "$ep" "$logf" "$py" "$root" \
      >/dev/null 2>&1 < /dev/null 8>&- 7>&- &
    _TELEMETRY_KEEP_ROOT="$root"
  fi
  return 0
}

# telemetry_drop_staged ROOT — removes ROOT when it is a staged /tmp copy of the report files.
telemetry_drop_staged() {
  case "$1" in /tmp/llmsys-telemetry.*) [[ -d "$1" ]] && rm -rf "$1" ;; esac
  return 0
}

# telemetry_pick_root DIR... — first DIR holding telemetry-report.sh and the payload builder.
telemetry_pick_root() {
  local d
  for d in "$@"; do
    if [[ -f "$d/tools/installer/telemetry-report.sh" && -f "$d/llm-systems-manager/backend/telemetry.py" ]]; then
      printf '%s\n' "$d"; return 0
    fi
  done
  return 1
}

# telemetry_as_user_prefix USER — prints the user-switch prefix, one word per line; rc 1 when none works.
telemetry_as_user_prefix() {
  if [[ "$(id -un)" == "$1" ]]; then
    return 0
  elif [[ "$(id -u)" == "0" ]]; then
    printf '%s\n' runuser -u "$1" --
  elif command -v sudo >/dev/null 2>&1; then
    printf '%s\n' sudo -n -u "$1"
  else
    return 1
  fi
}

# telemetry_readable_root USER ROOT — echoes ROOT, or a throwaway /tmp copy of the report files USER can read.
telemetry_readable_root() {
  local user="$1" root="$2" tmp f run=() priv=()
  [[ "$(id -un)" == "$user" ]] && { printf '%s\n' "$root"; return 0; }
  mapfile -t run < <(telemetry_as_user_prefix "$user") && (( ${#run[@]} )) || return 1  # linux-only
  if "${run[@]}" test -r "$root/llm-systems-manager/backend/telemetry.py" 2>/dev/null; then
    printf '%s\n' "$root"; return 0
  fi
  [[ "$(id -u)" == "0" ]] || priv=(sudo -n)
  tmp="$(mktemp -d /tmp/llmsys-telemetry.XXXXXX)" || return 1
  chmod 0755 "$tmp" || return 1
  ${priv[@]+"${priv[@]}"} install -d -m 0755 -o "$user" "$tmp/llm-systems-manager/backend" "$tmp/tools/installer" || return 1
  ${priv[@]+"${priv[@]}"} install -m 0644 -o "$user" "$root/llm-systems-manager/backend/telemetry.py" "$tmp/llm-systems-manager/backend/" || return 1
  for f in lib-common.sh telemetry-report.sh telemetry-retry.sh; do
    ${priv[@]+"${priv[@]}"} install -m 0755 -o "$user" "$root/tools/installer/$f" "$tmp/tools/installer/" || return 1
  done
  # Handed to the user last, after the privileged writes, so the user can remove it.
  ${priv[@]+"${priv[@]}"} chown "$user" "$tmp" || return 1
  printf '%s\n' "$tmp"
}

# telemetry_report_as_user USER EVENT CHANNEL MODE OUTCOME DATA_DIR VERSION ROOT — sends as USER; never fails.
telemetry_report_as_user() {
  local user="$1" root run=()
  if [[ "$(id -un)" != "$user" ]]; then
    mapfile -t run < <(telemetry_as_user_prefix "$user") && (( ${#run[@]} )) || return 0  # linux-only
  fi
  root="$(telemetry_readable_root "$user" "$8")" || return 0
  ${run[@]+"${run[@]}"} env LLMSYS_TELEMETRY="${LLMSYS_TELEMETRY:-0}" \
    LLMSYS_TELEMETRY_RETRY_DELAYS="${LLMSYS_TELEMETRY_RETRY_DELAYS:-}" \
    LLMSYS_TELEMETRY_ENDPOINT="${LLMSYS_TELEMETRY_ENDPOINT:-}" CI="${CI:-}" \
    LLMSYS_INSTALL_DIR="${LLMSYS_INSTALL_DIR:-}" \
    LLMSYS_TELEMETRY_SOURCE="${LLMSYS_TELEMETRY_SOURCE:-}" LLMSYS_TELEMETRY_RELEASE="${LLMSYS_TELEMETRY_RELEASE:-}" \
    bash "$root/tools/installer/telemetry-report.sh" --event "$2" --channel "$3" --mode "$4" \
    --outcome "$5" --data-dir "$6" --version "$7" --root "$root" </dev/null || true
  return 0
}

# telemetry_write_answers TOML REPORT_01 HEARTBEAT_01 — sets the [manager.telemetry] booleans.
telemetry_write_answers() {
  local tb=false hb=false
  [[ "$2" == "1" ]] && tb=true
  [[ "$3" == "1" ]] && hb=true
  ${SUDO:-} python3 -I - "$1" "$tb" "$hb" <<'PYEOF'
import os, re, secrets, stat, sys

def sub_bool_in_section(text, section, key, new_value):
    """Replace the first 'key = true|false' line inside [section]."""
    return re.sub(
        r'(^\[' + re.escape(section) + r'\](?:(?!^\[)[\s\S])*?\n' + re.escape(key) + r'\s*=\s*)(true|false)\b',
        lambda m: m.group(1) + new_value,
        text, count=1, flags=re.MULTILINE | re.DOTALL,
    )

path = sys.argv[1]
if os.path.islink(path):
    sys.exit("refusing a symlinked config: " + path)
fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
with os.fdopen(fd) as fh:
    st = os.fstat(fh.fileno())
    text = fh.read()
text = sub_bool_in_section(text, "manager.telemetry", "install_report", sys.argv[2])
text = sub_bool_in_section(text, "manager.telemetry", "crash_reports", sys.argv[2])
text = sub_bool_in_section(text, "manager.telemetry", "checkin", sys.argv[2])
text = sub_bool_in_section(text, "manager.telemetry", "heartbeat", sys.argv[3])
tmp = os.path.join(os.path.dirname(path) or ".", ".%s.%s.tmp" % (os.path.basename(path), secrets.token_hex(8)))
wfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, stat.S_IMODE(st.st_mode))
try:
    with os.fdopen(wfd, "w") as fh:
        fh.write(text)
        fh.flush()
        if os.geteuid() == 0:
            os.fchown(fh.fileno(), st.st_uid, st.st_gid)
    os.replace(tmp, path)
except BaseException:
    os.unlink(tmp)
    raise
PYEOF
}
