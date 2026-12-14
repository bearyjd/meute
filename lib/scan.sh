# `meute scan`: every open issue and PR in scope, without a model. Sourced by
# bin/meute; lib/scan.py does the work.
#
# It spends no quota, so it ignores `meute pause`, the quota gates and the run
# lock. Its own lock, state/scan.lock on fd 8, is held over every read and write
# of state/scan.json and never while printing to a person: a scan left in a
# pager would otherwise block every timer run. So `run` writes the text and the
# list of marks it shows into a private directory, and the marks are cleared in
# a second locked step, only once the text has reached a terminal.
#
# Expects from the caller: MEUTE_ROOT, MANIFEST, MANIFEST_PY, STATE_DIR, note,
# die, plus health_alert from lib/health.sh.

SCAN_LOCK_WAIT_DEFAULT=600
SCAN_WORK=""

# Whether the manifest has a scan: key. Read raw, like health_alert_cmd, so a
# section or a manifest broken elsewhere still counts as opted in.
scan_configured() {
  python3 -c '
import sys, yaml
try:
    sys.exit(0 if "scan" in (yaml.safe_load(open(sys.argv[1])) or {}) else 1)
except Exception:
    sys.exit(1)' "$MANIFEST" 2>/dev/null
}

# The scan: section merged with its defaults, as JSON; fails on an invalid one.
scan_config() { python3 "$MANIFEST_PY" scan "$MANIFEST"; }

# scan_lock: take the lock in the calling shell (never in $(...)). Returns 1,
# holding nothing, if another scan keeps it past the wait.
scan_lock() {
  mkdir -p "$STATE_DIR"
  exec 8>>"${STATE_DIR}/scan.lock" || die "scan: cannot open ${STATE_DIR}/scan.lock"
  flock -n 8 && return 0
  note "scan: waiting for another scan"
  flock -w "${MEUTE_SCAN_LOCK_WAIT:-$SCAN_LOCK_WAIT_DEFAULT}" 8 && return 0
  scan_unlock
  return 1
}

scan_unlock() { exec 8>&-; }

scan_cleanup() {
  [[ -n "$SCAN_WORK" ]] || return 0
  rm -f -- "${SCAN_WORK}/text" "${SCAN_WORK}/ack.json" "${SCAN_WORK}/manifest" \
    "${SCAN_WORK}/manifest.again" "${SCAN_WORK}/owner"
  rmdir -- "$SCAN_WORK" 2>/dev/null || true
  SCAN_WORK=""
}

scan_py() { python3 "${MEUTE_ROOT}/lib/scan.py" "$@" --state-dir "$STATE_DIR"; }

# scan_copy <dest>: copy the manifest without blocking, and print how old it
# is in seconds. Opened non-blocking and taken only if it is a regular file of
# a sane size, so one replaced by a FIFO or a device cannot hang a scan that
# holds the lock. Fails, taking nothing, otherwise.
scan_copy() {
  python3 -c '
import os, stat, sys, time
try:
    fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NONBLOCK)
except OSError:
    sys.exit(1)
with os.fdopen(fd, "rb") as source:
    info = os.fstat(source.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_size > 1 << 20:
        sys.exit(1)
    data = source.read(1 << 21)
with open(sys.argv[2], "wb") as copy:
    copy.write(data)
print(int(time.time() - info.st_mtime))' "$MANIFEST" "$1" 2>/dev/null
}

# scan_read_copy <dest>: copy the manifest and print its scan: section as JSON.
scan_read_copy() {
  scan_copy "$1" > /dev/null && python3 "$MANIFEST_PY" scan "$1" 2>/dev/null
}

# scan_settle <notify> <started-with-notify> <pin>: after a scan has run, under
# the lock. The manifest may have changed during the GitHub phase: the scan:
# settings that choose what is sent and the command it goes to are read
# together, from one copy of it taken now, so a pair no manifest held is never
# used.
#
# With notify on in it and <notify> 1 (--notify), the queued notification is
# sent. It is counts only (lib/scan.py), so it goes to whatever
# policy.alert_cmd says when it is sent. Items leave the queue only after the
# command exits 0. The command is the owner's transport and has no use for a
# GitHub token, so it gets none of gh's.
#
# With a scan: section that has notify off, after a scan that started with it
# on, the queue is dropped, as a scan starting with it off would drop it, so
# turning it back on before the next scan sends no old counts. A manifest
# being saved in place can be read as a prefix, which may look the same, so
# nothing is dropped from one with no scan: section, from one changed in the
# last two seconds, or unless a second copy taken after them is identical.
# scan.py drop leaves the queue of an account the scan did not verify.
scan_settle() {
  local notify="$1" queued="$2" pin="$3" text config age copy="${SCAN_WORK}/manifest"
  config="$(scan_read_copy "$copy")" || config=""
  if [[ -z "$config" ]]; then
    (( ! notify )) \
      || note "scan: the manifest cannot be read now; the notification stays queued for the next run"
    return 0
  fi
  if [[ "$(jq -r '.configured and .notify == "counts"' <<< "$config")" != true ]]; then
    [[ "$queued" == 1 && "$(jq -r '.configured' <<< "$config")" == true ]] || return 0
    sleep 2
    if age="$(scan_copy "${copy}.again")" && (( age >= 2 )) && cmp -s -- "$copy" "${copy}.again" \
       && config="$(python3 "$MANIFEST_PY" scan "${copy}.again" 2>/dev/null)"; then
      scan_py drop --config "$config" --owner "${SCAN_WORK}/owner" --started-with "$pin" \
        || note "scan: could not drop the queued notifications"
    else
      note "scan: the manifest changed while it was read; the queue is left for the next scan"
    fi
    return 0
  fi
  (( notify )) || return 0
  text="$(scan_py pending --config "$config")" || { note "scan: could not read the queued notifications"; return 0; }
  [[ -n "$text" ]] || return 0
  if ( unset GH_TOKEN GITHUB_TOKEN GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN
       health_alert "$text" scan "$copy" 8>&- ); then
    scan_py delivered --config "$config" \
      || note "scan: sent, but that could not be recorded; the message may be sent again"
  else
    note "scan: the notification stays queued for the next run"
  fi
}

scan_usage() { note "scan: $1 (usage: meute scan [--new] [--json] | meute scan --notify)"; exit 2; }

cmd_scan() {
  local new=0 json=0 notify=0 config rc=0 printed=1 queued=0 pin
  local flags=()
  while (( $# )); do
    case "$1" in
      --new) new=1 ;;
      --json) json=1 ;;
      --notify) notify=1 ;;
      *) scan_usage "unknown argument $1" ;;
    esac
    flags+=( "$1" )
    shift
  done
  (( ! notify || ( ! new && ! json ) )) || scan_usage "--notify takes no other flag"
  config="$(scan_config)" || die "scan: fix the manifest's scan: section; GitHub was not asked anything"
  if (( notify )) && [[ "$(jq -r '.configured' <<< "$config")" != true ]]; then
    note "scan: the manifest has no scan: section; nothing to do (see README)"
    return 0
  fi
  SCAN_WORK="$(mktemp -d "${TMPDIR:-/tmp}/meute-scan.XXXXXX")" || die "scan: cannot create a temp directory"
  trap scan_cleanup EXIT
  scan_lock || { note "scan: another scan still holds the lock; nothing was done"; exit 11; }
  # Read again: the manifest may have changed while this scan waited. Its
  # warnings were printed by the first read.
  config="$(scan_read_copy "${SCAN_WORK}/manifest")" \
    || die "scan: the manifest changed while waiting for the lock and cannot be read now; GitHub was not asked anything"
  if (( notify )) && [[ "$(jq -r '.configured' <<< "$config")" != true ]]; then
    note "scan: the manifest has no scan: section; nothing to do (see README)"
    scan_unlock
    return 0
  fi
  # Items are queued only by a scan that starts with notify on.
  [[ "$(jq -r '.notify' <<< "$config")" != counts ]] || queued=1
  pin="$(jq -r '.account // empty' <<< "$config")"
  scan_py run --config "$config" --out "$SCAN_WORK" ${flags[@]+"${flags[@]}"} || rc=$?
  # Also after a failed scan, so a GitHub outage cannot hold a message back.
  # Not after 3: that state belongs to someone else or cannot be read, or the
  # token is not the pinned account's.
  (( rc == 3 )) || scan_settle "$notify" "$queued" "$pin"
  scan_unlock
  if [[ -f "${SCAN_WORK}/text" ]]; then cat -- "${SCAN_WORK}/text" || printed=0; fi
  (( rc == 0 )) || exit 1
  (( printed )) || die "scan: the result could not be printed; nothing was marked as seen"
  (( ! json && ! notify )) || return 0
  if [[ ! -t 1 ]]; then
    note "not marked as seen: output is not a terminal"
    return 0
  fi
  scan_lock || { note "scan: another scan holds the lock; these items stay marked"; exit 11; }
  scan_py clear --acks "${SCAN_WORK}/ack.json" || die "scan: could not mark these items as seen"
  scan_unlock
}
