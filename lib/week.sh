#!/usr/bin/env bash
# The budget week for state/log rows and every reader of them. lib/week.py is the
# one definition; this is its bash face.
#
#   week_init MANIFEST           sets THIS_WEEK (the label to stamp, e.g. 2026-50)
#                                and WEEK_RULED (1 under policy.week_reset, else 0)
#   week_label MANIFEST          prints the label (for callers that need no rows)
#   week_rows MANIFEST LOGFILE   prints the LOGFILE rows in the current window
#
# week.py always decides whether a rule exists (no text-matching of the YAML, so
# flow style or a quoted key cannot hide one). With no rule the label is the
# host's `date +%G-%V` and rows are matched by it, as before. An unusable manifest
# or invalid rule fails loudly (stderr message, status 1); it never falls back to
# the ISO week, which would silently loosen a configured ceiling. With no manifest
# file at all there is no rule.
# NB: `readonly X="$(...)"` hides a status; assign, test, then readonly.
_WEEK_LIB="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

week_init() {
  local manifest="${1:-}" out=""
  if [[ -n "$manifest" && -f "$manifest" ]]; then
    out="$(python3 "${_WEEK_LIB}/week.py" label "$manifest")" || return 1
  fi
  if [[ -n "$out" ]]; then WEEK_RULED=1; THIS_WEEK="$out"
  else WEEK_RULED=0; THIS_WEEK="$(date +%G-%V)"; fi
}

week_label() {
  week_init "${1:-}" || return 1
  printf '%s\n' "$THIS_WEEK"
}

week_rows() {
  local manifest="${1:-}" log="${2:-}"
  [[ -f "$log" ]] || return 0
  if [[ -z "${WEEK_RULED:-}" ]]; then
    if [[ -n "$manifest" && -f "$manifest" ]]; then week_init "$manifest" || return 1
    else WEEK_RULED=0; THIS_WEEK="${THIS_WEEK:-$(date +%G-%V)}"; fi
  fi
  if (( WEEK_RULED )); then
    python3 "${_WEEK_LIB}/week.py" rows "$manifest" "$log"
  else
    awk -v wk="week=${THIS_WEEK}" 'index($0, wk) { print }' "$log"
  fi
}
