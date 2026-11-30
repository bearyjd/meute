#!/usr/bin/env bash
#
# The runner's half of a `collect:` tier or task. Sourced by bin/run.sh.
#
# GitHub data is gathered here, by fixed scripts, before the engine starts: no
# model holds a gh command, so nothing in issue or pull request text can choose
# what gh is asked or where.
#
# Expects from the caller: MEUTE_ROOT, WORKTREE, ENGINE_ENV, TIMEOUT_SECONDS,
# FORCED, abort_precondition and engine_detail_clean. Collection may spend half
# the entry's timeout and the engine gets what is left, so the fire still fits
# inside the start timeout install-timers derived from it. A collection that
# yields nothing is a precondition (gh login, network): no engine is started.

# run_collector <entry> <script> <args...>: its stdout lands in COLLECTED.
run_collector() {
  local entry="$1" script="$2"; shift 2
  local budget=$(( TIMEOUT_SECONDS / 2 )) started=$SECONDS err rc=0 spent
  # A gh failure is a precondition, not the repo's failed build: in a container
  # run the stage already reads "build" here. Restored on return.
  local LOG_STAGE="${LOG_STAGE:-}"
  (( ! ${CONTAINER_MODE:-0} )) || LOG_STAGE="preflight"
  err="$(mktemp)"
  COLLECTED="$(timeout --kill-after=30 $(( budget + 60 )) "${ENGINE_ENV[@]}" \
    python3 "${MEUTE_ROOT}/lib/${script}" "$@" --budget "$budget" 2> "$err" 9>&-)" || rc=$?
  if (( rc != 0 )) || [[ -z "$COLLECTED" ]]; then
    local why; why="$(tail -n 1 "$err")"
    abort_precondition "$entry" "$(engine_detail_clean "collect: ${why:-failed (exit ${rc})}")"
  fi
  spent=$(( SECONDS - started ))
  (( spent < budget )) || spent=$budget
  TIMEOUT_SECONDS=$(( TIMEOUT_SECONDS - spent ))
}

# collect_input <entry> <github|github-project>: fill COLLECT_DIR inside the
# worktree. Sets TRIAGE_COVERAGE to "complete" or "partial", the word the
# report's front matter carries.
collect_input() {
  local entry="$1" kind="$2"
  case "$kind" in
    github)
      COLLECT_DIR="${WORKTREE}/triage-data"
      # The login only: the collector fetches its token and keeps it.
      local account; account="$(jq -r '.account // ""' <<< "$entry")"
      run_collector "$entry" gh_triage.py collect "$COLLECT_DIR" \
        ${account:+"--account=${account}"} ;;
    github-project)
      COLLECT_DIR="${WORKTREE}/meute-github-data"
      run_collector "$entry" gh_community.py project "$COLLECT_DIR" \
        "$(jq -r '.upstream' <<< "$entry")" ;;
    *) abort_precondition "$entry" "collect: unknown collector ${kind}" ;;
  esac
  [[ "$COLLECTED" =~ ^(complete|partial)$ ]] \
    || abort_precondition "$entry" "collect: the collector reported no coverage"
  TRIAGE_COVERAGE="$COLLECTED"
  # Read now, before an engine runs, for the report's `account:` line.
  if [[ "$kind" == "github" ]]; then
    TRIAGE_LOGIN="$(cat "${COLLECT_DIR}/login" 2>/dev/null)"
    [[ "$TRIAGE_LOGIN" =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]] \
      || abort_precondition "$entry" "collect: the collector reported no login"
  fi
}

# collect_ticket <entry>: set TICKET_CONTENT to the ticket's issue as quoted text.
collect_ticket() {
  local entry="$1"
  run_collector "$entry" gh_community.py ticket \
    "$(jq -r '.upstream' <<< "$entry")" "$(jq -r '.ticket_id' <<< "$entry")"
  TICKET_CONTENT="$COLLECTED"
  # Said in the journal too: otherwise only the model learns there was no issue.
  [[ "$TICKET_CONTENT" != "No issue was collected:"* ]] || note "$TICKET_CONTENT"
}
