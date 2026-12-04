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
SCAN_CONFIG=""
SCAN_CMD=""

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
  rm -f -- "${SCAN_WORK}/text" "${SCAN_WORK}/ack.json" "${SCAN_WORK}/manifest"
  rmdir -- "$SCAN_WORK" 2>/dev/null || true
  SCAN_WORK=""
}

scan_py() { python3 "${MEUTE_ROOT}/lib/scan.py" "$@" --state-dir "$STATE_DIR"; }

# scan_alert_digest <command>: what the queue is bound to. Only a digest: the
# command may hold a secret, and the config goes on a command line.
scan_alert_digest() {
  local digest
  digest="$(printf '%s\n' "$1" | sha256sum)" || return 1
  printf '%s\n' "${digest%% *}"
}

# scan_with_alert <config> <command>: the config plus the digest of <command>.
scan_with_alert() {
  local digest
  digest="$(scan_alert_digest "$2")" || return 1
  jq -c --arg alert "$digest" '. + {alert: $alert}' <<< "$1"
}

# scan_settings: under the lock, the scan: section (SCAN_CONFIG) and
# policy.alert_cmd (SCAN_CMD) from one private copy of the manifest, so the
# notify mode and the destination it is sent to are always from one version of
# it, whatever is edited while a scan waits. The copy is removed at once.
scan_settings() {
  local copy="${SCAN_WORK}/manifest" ok=0
  if ( umask 077; cp -- "$MANIFEST" "$copy" ) 2>/dev/null; then
    # Its warnings were printed by the first read, before the lock.
    SCAN_CONFIG="$(MANIFEST="$copy" scan_config 2>/dev/null)" \
      && SCAN_CMD="$(MANIFEST="$copy" health_alert_cmd)" && ok=1
  fi
  rm -f -- "$copy"
  (( ok ))
}

# scan_deliver <config> <command>: send the queued notifications, under the
# lock. <config> is bound to <command>'s digest: the batch it selects goes to
# that very command. Items leave the queue only after it exits 0. The command
# is the owner's transport and has no use for a GitHub token, so it gets none
# of gh's.
scan_deliver() {
  local text
  text="$(scan_py pending --config "$1")" || { note "scan: could not read the queued notifications"; return 0; }
  [[ -n "$text" ]] || return 0
  if ( unset GH_TOKEN GITHUB_TOKEN GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN
       health_alert "$text" scan "$2" 8>&- ); then
    scan_py delivered --config "$1" \
      || note "scan: sent, but that could not be recorded; the message may be sent again"
  else
    note "scan: the notification stays queued for the next run"
  fi
}

scan_usage() { note "scan: $1 (usage: meute scan [--new] [--json] | meute scan --notify)"; exit 2; }

cmd_scan() {
  local new=0 json=0 notify=0 config rc=0 printed=1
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
  # Read again: the manifest may have changed while this scan waited.
  scan_settings || die "scan: the manifest changed while waiting for the lock and cannot be read now; GitHub was not asked anything"
  if (( notify )) && [[ "$(jq -r '.configured' <<< "$SCAN_CONFIG")" != true ]]; then
    note "scan: the manifest has no scan: section; nothing to do (see README)"
    scan_unlock
    return 0
  fi
  local bound
  bound="$(scan_with_alert "$SCAN_CONFIG" "$SCAN_CMD")" || die "scan: could not read policy.alert_cmd"
  scan_py run --config "$bound" --out "$SCAN_WORK" ${flags[@]+"${flags[@]}"} || rc=$?
  # Also after a failed scan, so a GitHub outage cannot hold a message back.
  # Not after 3: that state belongs to someone else, or cannot be read.
  (( ! notify || rc == 3 )) || scan_deliver "$bound" "$SCAN_CMD"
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
