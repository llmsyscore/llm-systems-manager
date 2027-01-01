#!/usr/bin/env bash
# Scan the macOS-reachable installer scripts for bash >=4 constructs that fail
# on macOS's stock bash 3.2 (e.g. ${var,,} "bad substitution"). bash -n on a
# modern host does NOT catch these — they're runtime expansion errors — so this
# static check is the pre-ship gate. Exits non-zero on any hit. Default targets
# are every script a macOS agent install or uninstall runs; pass paths to override.
# A line ending in "# linux-only" is skipped.
set -uo pipefail

TARGETS=("$@")
if [[ ${#TARGETS[@]} -eq 0 ]]; then
  _here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  TARGETS=("$_here/../../agent/install/install.sh" "$_here/install.sh" "$_here/lib-common.sh"
           "$_here/uninstall.sh" "$_here/telemetry-report.sh" "$_here/telemetry-retry.sh")
fi

# label<TAB>extended-regex — each matches a bash 4+ feature absent in 3.2.
CHECKS=(
  $'case-mod ${v,,}/${v^^}\t\\$\\{[A-Za-z0-9_]+(\\[[^]]*\\])?(,,|,|\\^\\^|\\^)'
  $'param-transform ${v@U/@L}\t\\$\\{[A-Za-z0-9_]+(\\[[^]]*\\])?@[A-Za-z]'
  $'assoc array (declare/local -A)\t\\b(declare|local|typeset)[[:space:]]+-[A-Za-z]*A'
  $'declare -g\t\\bdeclare[[:space:]]+-[A-Za-z]*g'
  $'mapfile/readarray\t\\b(mapfile|readarray)\\b'
  $'coproc\t\\bcoproc\\b'
  $'wait -n\t\\bwait[[:space:]]+-n\\b'
  $'&>> append redirect\t&>>'
  $'negative array index ${a[-1]}\t\\$\\{[A-Za-z0-9_]+\\[[[:space:]]*-[0-9]'
  $'nameref / case attributes (declare -n/-l/-u)\t\\b(declare|local|typeset)[[:space:]]+-[A-Za-z]*[nlu]'
  $'|& pipe\t\\|&'
  $';& / ;;& case fallthrough\t(^|[[:space:];]);&'
  $'{fd}> redirect\t(^|[[:space:]])\\{[A-Za-z_][A-Za-z0-9_]*\\}[<>]'
  $'read -N/-i\t\\bread[[:space:]]+(-[A-Za-z]+[[:space:]]+)*-[A-Za-z]*[Ni]'
  $'[[ -v var ]]\t\\[\\[[[:space:]]+-v[[:space:]]'
  $'printf %(...)T\t%\\([^)]*\\)T'
)

hits=0
for f in "${TARGETS[@]}"; do
  [[ -f "$f" ]] || { echo "  skip (not found): $f" >&2; continue; }
  # Strip comments so documentation of a construct isn't flagged.
  stripped="$(sed -E 's/^.*# linux-only$//; s/(^|[[:space:]])#.*$//' "$f")"
  for entry in "${CHECKS[@]}"; do
    label="${entry%%$'\t'*}"; rx="${entry#*$'\t'}"
    while IFS= read -r line; do
      [[ -n "$line" ]] && { echo "  [$label] $f: $line"; hits=$((hits + 1)); }
    done < <(printf '%s\n' "$stripped" | grep -nE "$rx" || true)
  done
done

if [[ "$hits" -gt 0 ]]; then
  echo "FAIL: $hits bash 4+ construct(s) — rewrite for bash 3.2 before shipping." >&2
  exit 1
fi
echo "OK: macOS bash 3.2 compatible (no bash 4+ constructs in ${#TARGETS[@]} file(s))."
