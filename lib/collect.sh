#!/usr/bin/env bash
#
# The runner's half of a `collect:` tier. Sourced by bin/run.sh.
#
# The input is gathered here, by a fixed script, before the engine starts: the
# model that then reads issue and PR text has no shell and no network, so
# nothing that text says can reach a command line or leave the machine.
#
# Expects from the caller: MEUTE_ROOT, WORKTREE, ENGINE_ENV, TIMEOUT_SECONDS,
# FORCED, abort_precondition and engine_detail_clean. Sets TRIAGE_COVERAGE to
# "complete" or "partial", the word the report's front matter carries.

# collect_input <entry>: fill ${WORKTREE}/triage-data. Collection may spend half
# the entry's timeout and the engine gets what is left, so the fire still fits
# inside the start timeout install-timers derived from it. A collection that
# yields nothing is a precondition (gh login, network): no engine is started.
collect_input() {
  local entry="$1" budget=$(( TIMEOUT_SECONDS / 2 )) started=$SECONDS err rc=0 spent
  err="$(mktemp)"
  TRIAGE_COVERAGE="$(timeout --kill-after=30 $(( budget + 60 )) "${ENGINE_ENV[@]}" \
    python3 "${MEUTE_ROOT}/lib/gh_triage.py" collect "${WORKTREE}/triage-data" \
    --budget "$budget" 2> "$err" 9>&-)" || rc=$?
  if (( rc != 0 )) || [[ ! "$TRIAGE_COVERAGE" =~ ^(complete|partial)$ ]]; then
    TRIAGE_COVERAGE=""
    local why; why="$(tail -n 1 "$err")"
    abort_precondition "$entry" "$(engine_detail_clean "collect: ${why:-failed (exit ${rc})}")"
  fi
  spent=$(( SECONDS - started ))
  (( spent < budget )) || spent=$budget
  TIMEOUT_SECONDS=$(( TIMEOUT_SECONDS - spent ))
}
