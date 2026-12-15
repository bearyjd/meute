#!/usr/bin/env bash
# The budget week for state/log rows and every reader of them. lib/week.py is the
# one definition; this is its bash face.
#
#   week_label MANIFEST          -> the label to stamp, e.g. 2026-50
#   week_rows MANIFEST LOGFILE   -> the LOGFILE rows in the current window
#
# week.py always decides (no text-matching of the YAML), so flow style or quoted
# keys cannot hide a policy.week_reset. When the manifest is unusable or the rule
# is invalid both fail loudly: a message on stderr and status 1. They never fall
# back to the ISO week, which would silently loosen a configured ceiling. With no
# manifest file at all there is no rule, so the host's ISO week applies.
# NB: `readonly X="$(week_label ...)"` hides the status; assign, test, then readonly.
_WEEK_LIB="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

week_label() {
  local manifest="${1:-}"
  if [[ -n "$manifest" && -f "$manifest" ]]; then
    python3 "${_WEEK_LIB}/week.py" label "$manifest"
  else
    date +%G-%V
  fi
}

week_rows() {
  local manifest="${1:-}" log="${2:-}"
  [[ -f "$log" ]] || return 0
  if [[ -n "$manifest" && -f "$manifest" ]]; then
    python3 "${_WEEK_LIB}/week.py" rows "$manifest" "$log"
  else
    awk -v wk="week=$(date +%G-%V)" 'index($0, wk) { print }' "$log"
  fi
}
