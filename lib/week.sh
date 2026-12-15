#!/usr/bin/env bash
# The budget-week label for state/log rows and every reader of them.
#
#   week_label MANIFEST   -> e.g. 2026-50
#
# The definition lives in lib/week.py. With no policy.week_reset in the manifest
# the label is the plain ISO week of the host's date (`date +%G-%V`), computed
# right here without starting Python. With one, week.py computes it; a manifest
# that does not validate is the caller's problem (it dies on policy load), so
# this falls back to the ISO label rather than failing a read-only command.
_WEEK_LIB="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

week_label() {
  local manifest="${1:-}" label=""
  if [[ -n "$manifest" && -f "$manifest" ]] && grep -Eq '^[[:space:]]+week_reset[[:space:]]*:' "$manifest"; then
    label="$(python3 "${_WEEK_LIB}/week.py" label "$manifest" 2>/dev/null)" || label=""
  fi
  [[ -n "$label" ]] || label="$(date +%G-%V)"
  printf '%s\n' "$label"
}
