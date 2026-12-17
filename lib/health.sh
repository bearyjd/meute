# `meute health`: is the fleet still running, and a way to be told when it is
# not (plan P1.8, R8). Sourced by bin/meute.
#
# A fleet stops silently in many ways: the timer is disarmed, linger is off,
# a 429 set a 24 h automatic hold, every fire skips on a probe that fails, a
# fire hangs holding the lock. `doctor` would say so, but only when asked.
# health prints one line per problem and exits 1; with --alert the same text
# goes on stdin to policy.alert_cmd, and the hourly meute-health.timer that
# install-timers writes runs exactly that. --failed (meute-alert.service, the
# OnFailure= of both run units) always alerts, with a fixed first line.
#
# Owner decision D4: alert_cmd is a generic command line (default empty) and
# the transport is the owner's; the text never names a repository, so it may
# go to a phone or a chat without leaking which projects the fleet works on.
#
# Never takes the run lock: a probe of state/.lock would make a concurrent
# fire skip. A held lock is read from state/lock-info and the holder's PID.
#
# Expects from the caller: MEUTE_ROOT, MANIFEST, MANIFEST_PY, STATE_DIR,
# LOG_FILE, note, die, plus lib/fleet.sh (fleet_load_policy, hold_active,
# now_epoch, hold_until_human), lib/timers.sh (timer_state, linger_state),
# lib/unitlimits.sh (unit_timeout_start_sec), lib/hostcheck.sh
# (hostcheck_free_mb), lib/sweep.sh (sweep_stale, _sweep_live) and
# lib/scan.sh (scan_configured, scan_config).

HEALTH_OK_MAX_SECONDS=$(( 3 * 86400 ))   # no status=ok for this long is a problem
HEALTH_BENIGN_MAX_SECONDS=$(( 14 * 86400 ))  # benign skips and nothing run, for this long
HEALTH_MAX_ERRORS=3                      # this many status=error lines in a row
HEALTH_QUOTA_MAX_SECONDS=86400           # the status-line snapshot older than this
HEALTH_ALERT_TIMEOUT=60                  # seconds alert_cmd may take
HEALTH_SCAN_MIN_SECONDS=86400            # no good repository scan for this long, at least

# The longest gap between two daily-slot firings (weekend gaps included), from
# systemd itself; one day when systemd-analyze cannot say. It runs with TZ=UTC
# so the elapse lines are UTC and no "(in UTC)" lines exist, on any host: a
# host already in UTC prints only those, so parsing "(in UTC)" found nothing.
health_cadence_seconds() {
  local cal="$1" t prev="" gap max=0
  # Never an option to systemd-analyze; such a value gets the one-day default.
  [[ "$cal" != -* ]] || cal=""
  while IFS= read -r t; do
    t="$(date -d "$t" +%s 2>/dev/null)" || continue
    [[ -z "$prev" ]] || { gap=$(( t - prev )); (( gap <= max )) || max="$gap"; }
    prev="$t"
  done < <(TZ=UTC systemd-analyze calendar --iterations=8 -- "$cal" 2>/dev/null \
             | sed -En 's/^ *(Next elapse|Iteration #[0-9]+): //p')
  (( max > 0 )) || max=86400
  printf '%s\n' "$max"
}

# When install-timers last armed the timers, as an epoch; empty when unknown.
# The unit file says so where HOME is the Meute user's own. Under a private or
# replaced HOME (a monitoring plugin, a container) it is not there, so
# install-timers also records the time in state/timers-armed. state/'s own
# mtime is no fallback: every saved scan renews it, which hid a timer that
# never fired (#92).
_health_armed() {
  local at
  at="$(stat -c %Y "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/meute-$1.timer" 2>/dev/null)" || at=""
  [[ -n "$at" ]] || at="$(head -n 1 "${STATE_DIR}/timers-armed" 2>/dev/null)" || at=""
  [[ "$at" =~ ^[0-9]+$ ]] && printf '%s\n' "$at" || true
}

# ISO time of the first field of a state/log line, as an epoch; empty if not one.
_health_epoch() { [[ -n "$1" ]] && date -d "$1" +%s 2>/dev/null || true; }

health_check_log() {
  local now cadence last first last_ok errors t streak armed
  now="$(now_epoch)"
  cadence="$(health_cadence_seconds "${POLICY_DAILY_CALENDAR:-*-*-* 03:17:00}")"
  if [[ ! -s "$LOG_FILE" ]]; then
    # Measured from when install-timers wrote the daily timer (state/ if it
    # did not), so a fresh install is not reported before its first fire.
    armed="$(_health_armed daily)"; armed="${armed:-0}"
    (( now - armed > 2 * cadence )) \
      && printf 'no run has been logged yet (state/log is empty): the timer may never have fired\n'
    return 0
  fi
  last="$(_health_epoch "$(tail -n 1 "$LOG_FILE" | cut -f1)")"
  if [[ -n "$last" ]] && (( now - last > 2 * cadence )); then
    printf 'no run logged for %sh (twice the daily cadence is %sh): the fleet has stopped firing\n' \
      $(( (now - last) / 3600 )) $(( 2 * cadence / 3600 ))
  fi
  # A fire skipped by a pause the owner set is not a failure, during the pause
  # or after it ends; an automatic hold's skips are (health_check_hold). Nor is
  # a fire that declined by design: a spent budget, nothing eligible, no queue,
  # or a quota under the floor is the fleet working, not a fleet that stopped.
  # For a bounded time only: `streak` is the first such skip since the last
  # run (or owner pause), and two weeks of them with nothing run is its own
  # problem, else a budget that never refills hides a dead fleet for good.
  IFS=$'\t' read -r t streak <<< "$(awk -F'\t' '
      index($0, "\tstatus=ok\t") || (index($0, "\tcode=hold\t") && !index($0, "auto: ")) { t = $1; s = ""; next }
      /\tcode=(budget|nothing-eligible|no-queue|quota-floor)\t/ { t = $1; if (s == "") s = $1 }
      END { printf "%s\t%s\n", t, s }' "$LOG_FILE")"
  last_ok="$(_health_epoch "$t")"
  streak="$(_health_epoch "$streak")"
  if [[ -n "$streak" ]] && (( now - streak > HEALTH_BENIGN_MAX_SECONDS )); then
    printf '%s days of only benign skips, nothing ran (budget, nothing eligible, no queue or quota floor; see: meute status)\n' \
      $(( (now - streak) / 86400 ))
  fi
  first="$(_health_epoch "$(head -n 1 "$LOG_FILE" | cut -f1)")"
  if [[ -n "$last_ok" ]]; then
    (( now - last_ok <= HEALTH_OK_MAX_SECONDS )) \
      || printf 'no successful run for %sd: every fire since has skipped or failed (see: meute status)\n' $(( (now - last_ok) / 86400 ))
  elif [[ -n "$first" ]] && (( now - first > HEALTH_OK_MAX_SECONDS )); then
    printf 'no successful run logged in %sd: every fire has skipped or failed (see: meute status)\n' $(( (now - first) / 86400 ))
  fi
  errors="$(awk 'index($0, "\tstatus=error") { n++; next } { n = 0 } END { print n + 0 }' "$LOG_FILE")"
  (( errors < HEALTH_MAX_ERRORS )) \
    || printf '%s consecutive runs ended in error (see: tail state/log)\n' "$errors"
}

# A claude run the provider refused as unauthenticated: the adapter writes
# `detail=api 401: ...` on a status=error row (extract_claude, lib/engines.sh),
# with engine= and runtime= beside it. One line per engine and runtime, never
# per repository, and no repository name in it. Only rows inside the window
# health_check_log already uses for "no successful run" count, and a later
# status=ok row of the same engine and runtime clears it. Claude only: codex's
# wording for a refused credential is not verified, so it has no line.
health_check_auth() {
  [[ -s "$LOG_FILE" ]] || return 0
  local now t engine runtime fix
  now="$(now_epoch)"
  while IFS=$'\t' read -r t engine runtime; do
    t="$(_health_epoch "$t")"
    [[ -n "$t" ]] && (( now - t <= HEALTH_OK_MAX_SECONDS )) || continue
    case "$runtime" in
      host) fix="claude auth login" ;;
      container) fix="just auth-login claude (in Atelier)" ;;
      *) continue ;;
    esac
    printf '%s runs on the %s runtime were refused with an api 401 (authentication failed); re-authenticate with: %s\n' \
      "$engine" "$runtime" "$fix"
  done < <(awk -F'\t' '
      { st = ""; en = ""; rt = ""; hit = 0
        for (i = 1; i <= NF; i++) {
          if ($i == "status=ok") st = "ok"
          else if ($i == "status=error") st = "error"
          else if ($i == "engine=claude") en = "claude"
          else if (index($i, "runtime=") == 1) rt = substr($i, 9)
          else if (index($i, "detail=api 401:") == 1) hit = 1
        }
        if (en == "") next
        if (st == "ok") delete seen[en "\t" rt]
        else if (st == "error" && hit) seen[en "\t" rt] = $1 }
      END { for (k in seen) printf "%s\t%s\n", seen[k], k }' "$LOG_FILE" | sort -k2,3)
}

health_check_hold() {
  hold_active || return 0
  [[ "$HOLD_REASON" == auto:* ]] || return 0   # a pause the owner set is not news
  printf 'the fleet is paused until %s by an automatic hold (a provider rate limit); lift it with: meute resume\n' \
    "$(hold_until_human "$HOLD_UNTIL")"
}

health_check_lock() {
  local info="${STATE_DIR}/lock-info" pid started age limit
  [[ -f "$info" ]] || return 0
  pid="$(sed -n 's/^pid=\([0-9]*\) .*/\1/p' "$info" | head -n 1)"
  started="$(sed -n 's/.* started=\([^ ]*\) .*/\1/p' "$info" | head -n 1)"
  [[ -n "$pid" && -n "$started" ]] || return 0
  _sweep_live "$pid" || return 0   # lock-info outlives its run; only a live holder counts
  started="$(_health_epoch "$started")"
  [[ -n "$started" ]] || return 0
  age=$(( $(now_epoch) - started ))
  limit="$(unit_timeout_start_sec)"
  (( age > limit )) || return 0
  printf 'the run lock held for %sm by a live run, longer than the %sm any item may take: a fire may be hung\n' \
    $(( age / 60 )) $(( limit / 60 ))
}

health_check_timers() {
  local name state detail names=(daily weekly health)
  ! scan_configured || names+=(scan)
  for name in "${names[@]}"; do
    IFS=$'\t' read -r state detail <<< "$(timer_state "meute-${name}.timer")"
    case "$state" in
      idle|absent) printf 'meute-%s.timer is not armed (%s): it will not fire; run: meute install-timers\n' "$name" "$state" ;;
    esac
  done
  [[ "$(linger_state)" != no ]] \
    || printf 'lingering is off: timers fire only while you are logged in; run: loginctl enable-linger %s\n' "${USER:-$(id -un 2>/dev/null || echo unknown)}"
}

health_check_disk() {
  local min free
  min="$(python3 "$MANIFEST_PY" policy "$MANIFEST" 2>/dev/null | jq -r '.min_free_mb // empty' 2>/dev/null)" || min=""
  [[ "$min" =~ ^[0-9]+$ ]] && (( min > 0 )) || return 0
  free="$(hostcheck_free_mb "$STATE_DIR")"
  [[ -n "$free" ]] && (( free < min )) || return 0
  printf 'state/ has %s MB free, under policy.min_free_mb %s: every fire skips with code=disk\n' "$free" "$min"
}

health_check_leftovers() {
  local n
  n="$(sweep_stale --dry-run 2>/dev/null | grep -c . || true)"
  (( n == 0 )) || printf '%s leftover(s) of killed runs (meute doctor lists them; the next fire removes them)\n' "$n"
}

health_check_quota() {
  local snap="${STATE_DIR}/rate-limits.json" at age
  [[ -f "$snap" ]] || return 0
  at="$(jq -r '.captured_at // 0 | floor' "$snap" 2>/dev/null)" || at=0
  [[ "$at" =~ ^[0-9]+$ ]] || at=0
  age=$(( $(now_epoch) - at ))
  (( age > HEALTH_QUOTA_MAX_SECONDS )) || return 0
  printf 'the quota snapshot is %sh old: the subscription gate reads stale numbers (is the status line capture still installed?)\n' \
    $(( age / 3600 ))
}

health_check_override() {
  (( ${POLICY_OVERRIDE_ACTIVE:-0} )) || return 0
  printf 'a policy override is in force, not the manifest policy (meute policy show; meute policy clear)\n'
}

# The repository scan (lib/scan.py), only where the manifest opts in. A timer
# scan fails or stays partial in silence otherwise. Counts only, never a name.
health_check_scan() {
  scan_configured || return 0
  local config calendar="hourly" now limit summary last stale short since subject="repositories have"
  if config="$(scan_config 2>/dev/null)"; then
    calendar="$(jq -r '.calendar' <<< "$config")"
    ! command -v systemd-analyze >/dev/null 2>&1 || calendar_valid "$calendar" \
      || printf 'scan.calendar is not a valid OnCalendar spec, so install-timers refuses it (see: meute doctor)\n'
  else
    printf 'the scan: section of the manifest is invalid, so the repository scan cannot run (see: meute scan)\n'
  fi
  now="$(now_epoch)"
  limit=$(( 3 * $(health_cadence_seconds "$calendar") ))
  (( limit >= HEALTH_SCAN_MIN_SECONDS )) || limit="$HEALTH_SCAN_MIN_SECONDS"
  if ! summary="$(MEUTE_NOW="$now" python3 "${MEUTE_ROOT}/lib/scan.py" health --state-dir "$STATE_DIR" 2>/dev/null)"; then
    printf 'state/scan.json cannot be read, so the repository scan fails (see: meute scan)\n'
    return 0
  fi
  IFS=$'\t' read -r last stale short <<< "$summary"
  # state/scan.json records the last success, wherever the timer unit lives.
  # Never succeeded: counted from when install-timers armed the timer, and
  # reported at once when nothing says when that was.
  since="$last"
  [[ "$since" != - ]] || since="$(_health_armed scan)"
  if [[ -z "$since" ]]; then
    printf 'the repository scan has never succeeded (see: meute scan)\n'
  elif (( now - since > limit )); then
    printf 'the repository scan has not succeeded for %sh (see: meute scan)\n' $(( (now - since) / 3600 ))
  fi
  (( stale != 1 )) || subject="repository has"
  (( stale == 0 )) \
    || printf '%s %s not been read completely for over 24h (see: meute scan)\n' "$stale" "$subject"
  # Such a scan still succeeds, and a repository never listed is not "unread".
  (( short == 0 )) \
    || printf 'the repository list has been incomplete for over 24h, so the scan may be missing repositories (see: meute scan)\n'
}

# Every problem, one line each; nothing when the fleet is healthy.
health_problems() {
  fleet_load_policy >/dev/null 2>&1 || true
  health_check_log
  health_check_hold
  health_check_auth
  health_check_lock
  health_check_timers
  health_check_disk
  health_check_leftovers
  health_check_quota
  health_check_override
  health_check_scan
}

# policy.alert_cmd, read from the raw manifest rather than through
# merged_policy, so a manifest broken elsewhere still gets its alert out.
# health_alert_cmd [manifest]: $MANIFEST unless another file is named.
health_alert_cmd() {
  python3 -c '
import sys, yaml
try:
    d = yaml.safe_load(open(sys.argv[1])) or {}
    v = (d.get("policy") or {}).get("alert_cmd") or ""
except Exception:
    v = ""
print(v if isinstance(v, str) else "")' "${1:-$MANIFEST}" 2>/dev/null || true
}

# health_alert <text> [label] [manifest]: the text on alert_cmd's stdin,
# bounded in time. Returns 1 when nothing was delivered (no alert_cmd, or it
# failed). The label names the sender in the notes; the manifest, $MANIFEST
# unless named, is where alert_cmd is read.
health_alert() {
  local cmd rc=0 label="${2:-health}"
  cmd="$(health_alert_cmd "${3:-}")"
  if [[ -z "$cmd" ]]; then
    note "${label}: policy.alert_cmd is not set; nothing was sent"
    return 1
  fi
  printf '%s\n' "$1" | timeout -k 5 "$HEALTH_ALERT_TIMEOUT" bash -c "$cmd" >/dev/null 2>&1 || rc=$?
  (( rc == 0 )) && return 0
  note "${label}: policy.alert_cmd failed (exit ${rc})"
  return 1
}

# One alert per problem, not one per hourly check: state/health-alerted holds
# the problems already sent, one key per line (the line with its numbers
# blanked, so "held for 61m" and "held for 121m" are one problem). --alert
# sends only when a problem is not in it; a problem that clears drops out, so
# its return is news again. A delivery that fails records nothing new.
_health_keys() { sed 's/[0-9][0-9]*/#/g' | sort -u; }

# health_alert_once <text> <always>
health_alert_once() {
  local marker="${STATE_DIR}/health-alerted" keys seen
  keys="$(_health_keys <<< "$1")"
  seen="$(sort -u "$marker" 2>/dev/null)" || seen=""
  if (( $2 )) || [[ -n "$(comm -23 <(printf '%s\n' "$keys") <(printf '%s\n' "$seen"))" ]]; then
    if health_alert "$1"; then _health_mark "$marker" "$keys"; return 0; fi
    keys="$(comm -12 <(printf '%s\n' "$keys") <(printf '%s\n' "$seen"))"
  fi
  if [[ -n "$keys" ]]; then _health_mark "$marker" "$keys"
  else rm -f -- "$marker" 2>/dev/null || note "health: could not remove ${marker}"; fi
}

# _health_mark <marker> <keys>: replace the marker whole, never in place. A
# write that fails (full disk, read-only state/) leaves the old marker as it
# was, removes its own temp file, and is noted: never an errexit.
_health_mark() {
  local tmp="$1.$$"
  if { printf '%s\n' "$2" > "$tmp"; } 2>/dev/null && mv -f -- "$tmp" "$1" 2>/dev/null; then return 0; fi
  rm -f -- "$tmp" 2>/dev/null || true
  note "health: could not record the alerted problems in $1; they may be sent again"
  return 0
}

cmd_health() {
  local alert=0 failed=0 text
  while (( $# )); do
    case "$1" in
      --alert) alert=1 ;;
      --failed) failed=1 ;;
      *) die "health: unknown argument $1 (try: meute health [--alert])" ;;
    esac
    shift
  done
  text="$(health_problems)"
  (( ! failed )) \
    || text="a scheduled meute run failed; see: journalctl --user -u meute-daily -u meute-weekly${text:+$'\n'${text}}"
  if [[ -z "$text" ]]; then
    (( ! alert )) || rm -f "${STATE_DIR}/health-alerted"
    return 0
  fi
  printf '%s\n' "$text"
  (( ! alert )) || health_alert_once "$text" "$failed"
  return 1
}
