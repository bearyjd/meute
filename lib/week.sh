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
    # By stamp, or by the host-local date of the row's timestamp falling in this
    # ISO week: rows stamped under a since-removed week_reset rule carry the label
    # of the day their window started, which can differ from their ISO week. For a
    # default-only log the two agree, so nothing changes. Builtins only (no spawn);
    # skipped if the clock disagrees with THIS_WEEK (a pinned `date`).
    # Clock fields are zero-padded: force base 10 (08 and 09 are invalid octal).
    local now noon i days="" hh mm ss
    now="${MEUTE_NOW:-}"; [[ "$now" =~ ^[0-9]+$ ]] || printf -v now '%(%s)T' -1
    read -r hh mm ss < <(printf '%(%H %M %S)T' "$now")
    noon=$(( now - (10#$hh * 3600 + 10#$mm * 60 + 10#$ss) + 43200 ))
    local dow; printf -v dow '%(%u)T' "$noon"
    local mon=$(( noon - (dow - 1) * 86400 )) lbl
    printf -v lbl '%(%G-%V)T' "$mon"
    if [[ "$lbl" == "$THIS_WEEK" ]]; then
      for i in 0 1 2 3 4 5 6; do
        local d; printf -v d '%(%Y-%m-%d)T' $(( mon + i * 86400 ))
        days+="${d},"
      done
    fi
    awk -v wk="week=${THIS_WEEK}" -v days="$days" '
      BEGIN { n = split(days, a, ","); for (i = 1; i <= n; i++) if (a[i] != "") ok[a[i]] = 1 }
      index($0, wk) { print; next }
      { d = substr($0, 1, 10); if (d in ok && substr($0, 11, 1) == "T") print }' "$log"
  fi
}
