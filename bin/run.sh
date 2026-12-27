#!/usr/bin/env bash
#
# meute — autonomous fleet runner.
#
#   bin/run.sh <daily|weekly> [options]
#
# Executes exactly ONE queue item per invocation and exits. Scheduling is cron's
# job; idempotency and never-starve-the-human are this script's job.
#
# Options:
#   --engine <claude|codex>  override the manifest engine for this run
#   --runtime <host|container>
#                            PRP-004. In Phase 1 this never changes what runs; it only
#                            fails closed, in both directions, with the entry logged as
#                            an error: `container` needs the repo's pinned image (rule 1)
#                            and has no path to run in until Phase 2; `host` on a repo
#                            that opted into isolation is not a downgrade path
#   --repo <name>            force a repo (bypasses the cursor and the share gates)
#   --task <name>            force a task (bypasses the cursor and the share gates)
#   --audit-claims <path>    require a pinned JSON claim list for a forced weekly audit-intent
#   --wait-lock <secs>       wait up to <secs> for another run's lock instead of skipping
#   --source <plan|staged|manifest>
#                            plan (default): try staged work, then the manifest
#                            staged: use only staged work
#                            manifest: ignore the staged plan
#   --once                   a forced staged item already attempted exits code=already-done
#   --dry-run                select and render, invoke nothing. Not a no-op on state/:
#                            every skip before selection (hold, lock, budget, quota,
#                            nothing eligible) still appends a status=skipped line to
#                            state/log, an entry with no commits is logged as an error
#                            and stepped over, and plan bookkeeping still happens (a
#                            vanished staged repo is marked missing, a finished plan
#                            is archived)
#   --ignore-load            skip the host load check, for a forced run (lib/hostcheck.sh; disk is always checked)
#   --strict-exit            exit status names the outcome (also MEUTE_STRICT_EXIT=1); table in lib/outcome.sh
#   --record-evidence        record one read-only invocation selected with --source manifest, --repo and --task
#                            writes a claim under state/evidence for meute evidence export
#   --product-task <key>     bind a recorded run to an operator-selected project/task key
#   --validate               validate the manifest and exit
#   --help
#
# meute is subscription-only. It never runs on metered API billing: any API key
# in the environment is stripped from the child process, and a zero-cost
# preflight refuses to start if the engine did not resolve to a subscription.
#
# Environment:
#   MEUTE_MANIFEST         manifest path (default: <root>/repos.yaml)
#   MEUTE_CODEX_MODEL      model passed to `codex exec -m`; unset means codex's default
#   MEUTE_SETTING_SOURCES  value for claude --setting-sources (default: none)
#   MEUTE_CLAUDE_QUOTA_CMD, MEUTE_CODEX_QUOTA_CMD
#                          per-engine subscription probes; see bin/quota.sh
#   MEUTE_QUOTA_CMD        legacy alias for MEUTE_CLAUDE_QUOTA_CMD
#
set -Eeuo pipefail; umask 077  # owner-only state/ and reports/ on a shared host (P2.4)

readonly MEUTE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export MEUTE_ROOT
source "${MEUTE_ROOT}/lib/outcome.sh"; source "${MEUTE_ROOT}/lib/plan_quarantine.sh"; source "${MEUTE_ROOT}/lib/quota_age.sh"; source "${MEUTE_ROOT}/lib/policy_override.sh"; source "${MEUTE_ROOT}/lib/hostcheck.sh"; source "${MEUTE_ROOT}/lib/sweep.sh"
source "${MEUTE_ROOT}/lib/state.sh"
source "${MEUTE_ROOT}/lib/fleet.sh"
source "${MEUTE_ROOT}/lib/engines.sh"
source "${MEUTE_ROOT}/lib/container.sh"
source "${MEUTE_ROOT}/lib/scratch.sh"; source "${MEUTE_ROOT}/lib/repo_setup.sh"
source "${MEUTE_ROOT}/lib/publish.sh"
source "${MEUTE_ROOT}/lib/stage_run.sh"
source "${MEUTE_ROOT}/lib/preflight.sh"
source "${MEUTE_ROOT}/lib/runlock.sh"; source "${MEUTE_ROOT}/lib/plan_queue_lock.sh"
source "${MEUTE_ROOT}/lib/tmp.sh"; source "${MEUTE_ROOT}/lib/select.sh"; source "${MEUTE_ROOT}/lib/collect.sh"
readonly MANIFEST_PY="${MEUTE_ROOT}/lib/manifest.py"
# The harness is public; a real fleet config names private projects and says what
# they do. repos.local.yaml is gitignored and wins when present, so you never have
# to choose between committing your project list and using the tool.
readonly STATE_DIR="${MEUTE_ROOT}/state"
MANAGED_SELECTION_DIR=""
if [[ "${MEUTE_MANAGED_SELECTION:-}" == 1 ]]; then
  [[ "${MEUTE_MANAGED_RUN_ID:-}" =~ ^[0-9a-f]{32}$ ]] || die "invalid managed run id"
  MANAGED_SELECTION_DIR="${STATE_DIR}/managed-runs/tmp/${MEUTE_MANAGED_RUN_ID}/selection"
fi
readonly MANAGED_SELECTION_DIR
if [[ -n "$MANAGED_SELECTION_DIR" ]]; then
  readonly MANIFEST="${MANAGED_SELECTION_DIR}/manifest.yaml"
  export MEUTE_MANIFEST="$MANIFEST"
  export POLICY_OVERRIDE_FILE="${MANAGED_SELECTION_DIR}/policy-override"
elif [[ -n "${MEUTE_MANIFEST:-}" ]]; then
  readonly MANIFEST="$MEUTE_MANIFEST"
elif [[ -f "${MEUTE_ROOT}/repos.local.yaml" ]]; then
  readonly MANIFEST="${MEUTE_ROOT}/repos.local.yaml"
else
  readonly MANIFEST="${MEUTE_ROOT}/repos.yaml"
fi
readonly CURSOR_FILE="${STATE_DIR}/cursor"
readonly LOG_FILE="${STATE_DIR}/log"
readonly LOCK_FILE="${STATE_DIR}/.lock"
readonly HOLD_FILE="${STATE_DIR}/hold"
readonly PLAN_QUEUE_FILE="${STATE_DIR}/plan-queue.json"
readonly PLAN_DONE_FILE="${STATE_DIR}/plan-complete"
# A 429 is not "try again in n seconds" so much as "this pool is spent" -- the
# provider's own reset text is free-form and not worth parsing. A day-long
# hold means at most one more wasted (and, per observation, free: a 429
# attempt costs $0) attempt before it backs off again, self-correcting
# without ever needing to know the real reset time.
readonly RATE_LIMIT_HOLD="24h"
readonly WORKTREE_DIR="${MEUTE_ROOT}/.worktrees"
readonly DATE="$(date +%F)"
readonly STARTED_AT="$(date --iso-8601=seconds)"
source "${MEUTE_ROOT}/lib/week.sh"
week_init "$MANIFEST" || { echo "meute: cannot determine the budget week (see above); refusing to run" >&2; exit 1; }
readonly THIS_WEEK
# $SECONDS is 0 at script start, so elapsed time is just $SECONDS.
readonly START_EPOCH=0

SLOT=""
LOG_RUNTIME=""
LOG_IMAGE=""
LOG_STAGE=""
LOG_PR=""
QUOTA_SOURCE="?"
remaining_at_start="?"
BUDGET_LEFT="-"
SCRUBBED=""
AUTH_MODE=""
TRIAGE_COVERAGE=""
ENGINE_OVERRIDE=""
RUNTIME_OVERRIDE=""
FORCE_REPO=""
FORCE_TASK=""
AUDIT_CLAIMS_FILE=""
DRY_RUN=0; WAIT_LOCK=0; SOURCE="plan"; ONCE=0; ONCE_DONE=0
PLAN_MODE=0
RECORD_EVIDENCE=0
PRODUCT_TASK=""

# Populated during a run; the EXIT trap reads them.
REPO_PATH=""
WORKTREE=""
CONTAINER_MODE=0
SCRATCH_LFS_OVERRIDE=0
DISCARD_BRANCH=0
OUT_DIR=""
BRANCH=""
BASE_SHA=""
# A review-pipeline stage entry (PRP-004 s4.3): the stage's name, and whether this
# run is one. cleanup() reads STAGE_RUN: the branch a stage works is the ticket's
# deliverable, never an empty scratch branch to delete.
STAGE=""
# The stage without its round: `review` for review-2 and -3, `resolve` for resolve-2.
STAGE_KIND=""
STAGE_RUN=0

# --------------------------------------------------------------------------
# state/cursor holds the round-robin cursors (one key per slot, a separate one
# per slot for a staged plan) and the per-(repo,task) lens rotation counters.
# Storage lives in lib/state.sh. Everything under state/ and reports/ is
# gitignored and stays on this machine: it names private repositories and
# carries unfixed findings, so the runner never commits it.
# --------------------------------------------------------------------------
state_get() { kv_get "$CURSOR_FILE" "$1"; }
state_set() { kv_set "$CURSOR_FILE" "$1" "$2"; }

# The header comment above, however long it grows: everything after the
# shebang up to the first line that is not a comment.
usage() { awk 'NR > 1 && !/^#/ { exit } NR > 1 { sub(/^#( |$)/, ""); print }' "${BASH_SOURCE[0]}"; }

# --------------------------------------------------------------------------
# Worktree teardown. Removes the checkout; keeps the branch when it holds
# commits, because for tier-3 drafts that branch IS the deliverable and the
# in-flight cap is computed by counting them.
# --------------------------------------------------------------------------
cleanup() {
  local rc=$?
  [[ -z "$OUT_DIR" ]] || rm -rf "$OUT_DIR"
  [[ -z "${CONTAINER_PIDDIR:-}" ]] || rm -rf "$CONTAINER_PIDDIR"
  if [[ -n "$WORKTREE" && -d "$WORKTREE" ]]; then
    if (( CONTAINER_MODE )); then
      # A clone is a directory of its own: the owner's repository never
      # registered it, so there is nothing to `worktree remove` or prune.
      rm -rf "$WORKTREE"
    else
      git -C "$REPO_PATH" worktree remove --force "$WORKTREE" >/dev/null 2>&1 || rm -rf "$WORKTREE"
      git -C "$REPO_PATH" worktree prune >/dev/null 2>&1 || true
    fi
  fi
  if (( ! STAGE_RUN )) && [[ -n "$BRANCH" && -n "$REPO_PATH" && -n "$BASE_SHA" ]] \
     && git -C "$REPO_PATH" rev-parse --verify -q "$BRANCH" >/dev/null 2>&1; then
    # A branch still at the base holds nothing; one marked for discard holds
    # what must not survive (lfs-branch-moved-without-git-lfs).
    if (( DISCARD_BRANCH )) || [[ "$(git -C "$REPO_PATH" rev-parse "$BRANCH")" == "$BASE_SHA" ]]; then
      git -C "$REPO_PATH" branch -q -D "$BRANCH" >/dev/null 2>&1 || true
    fi
  fi
  tmp_cleanup; return $rc
}

parse_args() {
  while (( $# )); do
    case "$1" in
      daily|weekly) SLOT="$1" ;;
      --engine)   ENGINE_OVERRIDE="${2:?--engine needs a value}"; shift ;;
      --runtime)  RUNTIME_OVERRIDE="${2:?--runtime needs a value}"; shift ;;
      --repo)     FORCE_REPO="${2:?--repo needs a value}"; shift ;;
      --task)     FORCE_TASK="${2:?--task needs a value}"; shift ;;
      --audit-claims) AUDIT_CLAIMS_FILE="${2:?--audit-claims needs a path}"; shift ;;
      --dry-run)  DRY_RUN=1 ;;
      --ignore-load) HOST_IGNORE_LOAD=1 ;;
      --wait-lock) WAIT_LOCK="${2:?--wait-lock needs a value}"; shift ;;
      --source)   SOURCE="${2:?--source needs a value}"; shift ;;
      --once)     ONCE=1 ;;
      --strict-exit) ;;   # read by outcome_scan_args, before anything can fail
      --record-evidence) RECORD_EVIDENCE=1 ;;
      --product-task) PRODUCT_TASK="${2:?--product-task needs a value}"; shift ;;
      --validate) python3 "$MANIFEST_PY" validate "$MANIFEST"; exit $? ;;   # validate's own status, even under --strict-exit
      --help|-h)  usage; exit 0 ;;
      *)          usage_die "unknown argument: $1 (try --help)" ;;
    esac
    shift
  done
  [[ -n "$SLOT" ]] || usage_die "missing slot: expected 'daily' or 'weekly' (try --help)"
  [[ -z "$ENGINE_OVERRIDE" || "$ENGINE_OVERRIDE" =~ ^(claude|codex)$ ]] || usage_die "unknown engine: $ENGINE_OVERRIDE"
  [[ -z "$RUNTIME_OVERRIDE" || "$RUNTIME_OVERRIDE" =~ ^(host|container)$ ]] || usage_die "unknown runtime: $RUNTIME_OVERRIDE (expected host or container)"
  [[ "$WAIT_LOCK" =~ ^(0|[1-9][0-9]*)$ ]] || usage_die "--wait-lock needs whole seconds: $WAIT_LOCK"
  [[ "$SOURCE" =~ ^(plan|staged|manifest)$ ]] \
    || usage_die "unknown source: $SOURCE (expected plan, staged or manifest)"
  if [[ -n "$AUDIT_CLAIMS_FILE" ]]; then
    [[ "$SLOT" == "weekly" && "$SOURCE" == "manifest" && -n "$FORCE_REPO" && "$FORCE_TASK" == "audit-intent" ]] \
      || usage_die "--audit-claims requires weekly --source manifest --repo NAME --task audit-intent"
  fi
  if (( RECORD_EVIDENCE )); then
    [[ "$SOURCE" == manifest && -n "$FORCE_REPO" && -n "$FORCE_TASK" && "$DRY_RUN" == 0 ]] \
      || usage_die "--record-evidence requires --source manifest, --repo and --task for an executed run"
  fi
  if [[ -n "$PRODUCT_TASK" ]]; then
    (( RECORD_EVIDENCE )) || usage_die "--product-task requires --record-evidence"
    [[ ${#PRODUCT_TASK} -le 160 && "$PRODUCT_TASK" =~ ^[a-z0-9][a-z0-9_-]{0,127}/[0-9]+$ ]] \
      || usage_die "--product-task must be a project/numeric task key"
  fi
}


# The runner owns LOCK_FILE, so this cannot race another runner; callers hold
# state/.plan-lock too (lib/plan_queue_lock.sh), so it cannot race an
# enqueue's read-merge-rename either. A plan replaced between fires is
# validated from scratch by the next one.
retire_completed_plan() {
  [[ -f "$PLAN_QUEUE_FILE" ]] || return 0
  local all_file entry key archive complete=1
  all_file="$(mktemp)"
  python3 "$MANIFEST_PY" plan-queue "$MANIFEST" "$PLAN_QUEUE_FILE" all > "$all_file" \
    || { rm -f "$all_file"; plan_quarantine "staged plan queue failed validation"; return 0; }
  while IFS= read -r entry; do
    [[ -n "$entry" ]] || continue
    key="$(jq -r '.key' <<< "$entry")"
    if [[ -z "$(kv_get "$PLAN_DONE_FILE" "$key")" ]]; then
      complete=0
      break
    fi
  done < "$all_file"
  rm -f "$all_file"
  (( complete )) || return 0

  archive="${STATE_DIR}/plan-queue.completed-$(date +%Y%m%dT%H%M%S).json"
  [[ ! -e "$archive" ]] || archive="${archive}.$$"
  mv "$PLAN_QUEUE_FILE" "$archive"
  rm -f "$PLAN_DONE_FILE"
  note "all staged plan items were attempted; archived queue at ${archive}"
}

main() {
  outcome_scan_args "$@"; parse_args "$@"; trap 'outcome_on_exit tmp_cleanup' EXIT
  mkdir -p "$STATE_DIR" "$WORKTREE_DIR" "${MEUTE_ROOT}/reports"
  command -v jq >/dev/null || die "jq is required"
  scrub_env; tmp_init "$STATE_DIR"
  type -P git >/dev/null || die "git is required"

  # Cheapest verdict first, and it depends on nothing: a fleet you have stood
  # down should decline without needing a lock, a valid manifest or a quota
  # probe. See lib/fleet.sh for why a manual hold exists at all.
  hold_gate
  hostcheck_gate   # lib/hostcheck.sh: load and disk, before the lock

  # One runner at a time. A slow run must not stack up under a tight timer.
  runlock_acquire "$LOCK_FILE" "${STATE_DIR}/lock-info" "$SLOT" "${FORCE_REPO}${FORCE_TASK:+/$FORCE_TASK}" "$WAIT_LOCK" \
    || skip lock "another run holds the lock"
  (( ! WAIT_LOCK )) || hold_gate   # a hold set while we waited for the lock
  # Keep checking admission when a previously initialized store disappears.
  if [[ -e "${STATE_DIR}/managed-runs" || -L "${STATE_DIR}/managed-runs" ||
        -e "${STATE_DIR}/.managed-runs-initialized" || -L "${STATE_DIR}/.managed-runs-initialized" ]]; then
    local managed_hold gate_status=0
    managed_hold="$(/usr/bin/python3 "${MEUTE_ROOT}/lib/managed_runs.py" _gate \
      --required --current="${MEUTE_MANAGED_RUN_ID:-}" 9>&- 2>&1)" || gate_status=$?
    if (( gate_status == 18 )); then
      local blocking_run
      blocking_run="$(jq -er '.run_id | select(type == "string" and test("^[0-9a-f]{32}$"))' <<< "$managed_hold")" \
        || die "could not verify the managed fleet hold"
      OUTCOME_CODE="managed-hold"
      log_run "error" "reason=managed run ${blocking_run} holds the fleet"
      (( ! OUTCOME_STRICT )) || exit "$(outcome_exit_status managed-hold)"
      exit 1
    fi
    (( gate_status == 0 )) || die "could not verify the managed fleet hold"
  fi
  sweep_stale || true   # lib/sweep.sh: what a killed run left behind

  if [[ -n "$MANAGED_SELECTION_DIR" ]]; then
    (( RECORD_EVIDENCE )) || usage_die "a managed selection requires the forced evidence runner"
    [[ -f "$MANIFEST" && -f "$POLICY_OVERRIDE_FILE" && -f "${MANAGED_SELECTION_DIR}/entry.json" ]] \
      || die "managed selection snapshot is incomplete"
  else
    python3 "$MANIFEST_PY" validate "$MANIFEST" >/dev/null || die "manifest failed validation"
  fi

  fleet_load_policy || die "could not read policy from ${MANIFEST}"

  # Gate 1 of 2: meute's own weekly ceiling, when the manifest declares one.
  # Not `|| true`: if this function goes missing the ceiling lapses silently,
  # which is the exact failure this check exists to prevent. It returns 1
  # legitimately when no ceiling is declared, so only a *missing* function
  # (127) is fatal.
  local rc=0; fleet_wire_self_budget || rc=$?
  (( rc == 127 )) && die "lib/fleet.sh is missing fleet_wire_self_budget"
  if (( rc == 0 )); then
    BUDGET_LEFT="$(fleet_self_budget_remaining)" || skip budget "self-budget probe failed"
    (( BUDGET_LEFT < 1 )) \
      && skip budget "meute's own weekly ceiling is spent" "budget=${BUDGET_LEFT}"
  fi

  local queue_file
  queue_file="$(mktemp)"
  # A portfolio plan exists only after an explicit `meute plan --enqueue`.
  # It is independently re-expanded and refuses writing tiers in manifest.py;
  # then the ordinary timers prioritize it until every staged item is attempted.
  # --source manifest leaves it untouched: not read, retired or quarantined.
  if [[ "$SOURCE" == staged ]]; then
    plan_queue_lock || skip lock "another process holds the staged plan queue lock"
    retire_completed_plan
  elif [[ "$SOURCE" == plan && -f "$PLAN_QUEUE_FILE" ]]; then
    plan_queue_locked retire_completed_plan
  fi
  if [[ "$SOURCE" != manifest && -f "$PLAN_QUEUE_FILE" ]]; then
    python3 "$MANIFEST_PY" plan-queue "$MANIFEST" "$PLAN_QUEUE_FILE" "$SLOT" > "$queue_file" \
      || plan_quarantine "staged plan queue failed validation"
    if [[ -s "$queue_file" ]]; then
      PLAN_MODE=1
    fi
  fi
  # MEUTE_ONLY_TICKET=<repo>/<ticket>, set by the roadmap driver, narrows without forcing.
  # The roadmap's own tasks are left out of every other fire that does not name one.
  local -a queue_scope=(--no-roadmap)
  [[ -z "$FORCE_TASK" ]] || queue_scope=()
  [[ -z "${MEUTE_ONLY_TICKET:-}" ]] || queue_scope=(--ticket "$MEUTE_ONLY_TICKET")
  # A repo named on the command line runs even while it is switched off.
  [[ -z "$FORCE_REPO" ]] || queue_scope+=(--off)
  if [[ "$SOURCE" == staged ]]; then
    plan_queue_unlock
    (( PLAN_MODE )) || skip no-queue "no staged plan entries for slot ${SLOT}"
  elif [[ -n "$MANAGED_SELECTION_DIR" ]]; then
    cat "${MANAGED_SELECTION_DIR}/entry.json" > "$queue_file" || die "managed selection entry is unavailable"
  elif (( ! PLAN_MODE )); then
    python3 "$MANIFEST_PY" queue "$MANIFEST" "$SLOT" "${queue_scope[@]}" > "$queue_file" || die "queue build failed"
  fi
  # A managed selection already contains the force-selected entry. Fleet-wide
  # scope accounting is only used for the eligibility of unforced queue entries.
  [[ -n "$MANAGED_SELECTION_DIR" ]] || fleet_load_scope || die "queue build failed"

  FORCED=0
  [[ -z "$FORCE_REPO" && -z "$FORCE_TASK" ]] || FORCED=1
  load_queue "$queue_file"

  if (( RECORD_EVIDENCE && ${#QUEUE[@]} )); then
    (( ${#QUEUE[@]} == 1 )) && jq -e --arg key "$FORCE_REPO/$FORCE_TASK" \
      '.key == $key and .writes_code == false and .stage_entry == false and .ticket_id == ""' \
      <<< "${QUEUE[0]}" >/dev/null \
      || usage_die "--record-evidence requires one read-only manifest task without a ticket or stage"
  fi

  local entry
  select_entry || true
  entry="$SELECTED"
  # A plan's daily items drain in days; its weekly items take weeks. A slot
  # that finds nothing eligible in the plan -- every item attempted, missing,
  # or filtered out by --repo/--task -- falls through to the manifest rather
  # than skip every fire until the other slot retires the plan. Retire first:
  # a plan whose last item just went missing is complete now, not next fire.
  if [[ -z "$entry" ]] && (( PLAN_MODE )); then
    (( ! ONCE_DONE )) || skip already-done "staged plan item already attempted (--once)" "repo=${FORCE_REPO:--}" "task=${FORCE_TASK:--}"
    if [[ "$SOURCE" == staged ]]; then
      plan_queue_locked retire_completed_plan
      skip_nothing_eligible
    fi
    note "no eligible staged plan item for slot ${SLOT}; falling back to the manifest queue"
    plan_queue_locked retire_completed_plan
    PLAN_MODE=0
    python3 "$MANIFEST_PY" queue "$MANIFEST" "$SLOT" "${queue_scope[@]}" > "$queue_file" || die "queue build failed"
    load_queue "$queue_file"
    select_entry || true
    entry="$SELECTED"
  fi
  (( ${#QUEUE[@]} )) || skip no-queue "no queue entries for slot ${SLOT}"
  [[ -n "$entry" ]] || skip_nothing_eligible

  # The selected entry's pool, from the reading eligible() cached -- or, for
  # a forced --repo/--task, which bypasses eligible()'s gates, probed here:
  # a human's choice of entry is not a licence to spend a pool that is gone.
  # The engine is written alongside the source in state/log, making each
  # quota reading attributable.
  local engine remaining
  engine="${ENGINE_OVERRIDE:-$(jq -r '.engine' <<< "$entry")}"
  # A review stage's engine is derived, never chosen: gate the pool it will run on.
  [[ "$(jq -r '.stage_entry' <<< "$entry")" != "true" ]] || engine="$(jq -r '.engine' <<< "$entry")"
  if [[ -n "$engine" ]]; then
    if [[ "$engine" == codex && -n "$CODEX_LIMIT_REASON" ]]; then
      skip nothing-eligible "$CODEX_LIMIT_REASON" "engine=codex"
    fi
    quota_for_engine "$engine"
    [[ "$QUOTA_PROBE" != "fail" ]] || skip quota-unknown "${engine} quota probe failed or snapshot stale"
    remaining="${QUOTA_PROBE%% *}"
    QUOTA_SOURCE="${QUOTA_PROBE#* }"
    (( remaining < QUOTA_FLOOR )) \
      && skip quota-floor "${engine} quota ${remaining}% below floor ${QUOTA_FLOOR}%" "quota=${remaining}:${QUOTA_SOURCE}" "engine=${engine}"
    remaining_at_start="$remaining"
  fi
  run_entry "$entry"
}

# Recheck at dispatch under the runner lock. A killed engine may never
# reach log_run, so charge before starting it and never refund on error.
reserve_codex_run() {
  [[ "$1" == codex && "$CODEX_WEEKLY_LIMIT" != null ]] || return 0
  codex_reservations reserve >/dev/null ||
    skip nothing-eligible "could not reserve a Codex weekly run" "engine=codex"
}

run_entry() {
  local entry="$1"
  local key repo task tier engine spec template file_budget default_branch
  key="$(jq -r '.key' <<< "$entry")"
  repo="$(jq -r '.repo' <<< "$entry")"
  task="$(jq -r '.task' <<< "$entry")"
  tier="$(jq -r '.tier' <<< "$entry")"
  spec="$(jq -r '.spec' <<< "$entry")"
  template="$(jq -r '.template' <<< "$entry")"
  file_budget="$(jq -r '.file_budget' <<< "$entry")"
  default_branch="$(jq -r '.default_branch' <<< "$entry")"
  REPO_PATH="$(jq -r '.path' <<< "$entry")"
  MODEL="$(jq -r '.model' <<< "$entry")"
  TOOLS="$(jq -r '.tools' <<< "$entry")"
  PERMISSION_MODE="$(jq -r '.permission_mode' <<< "$entry")"
  ALLOWED_TOOLS="$(jq -r '.allowed_tools' <<< "$entry")"
  TIMEOUT_SECONDS="$(jq -r '.timeout_seconds' <<< "$entry")"
  WRITES_CODE=0; [[ "$(jq -r '.writes_code' <<< "$entry")" == "true" ]] && WRITES_CODE=1
  local audit_claims="" audit_claim_ids="" audit_claim_digest="" audit_claim_detail=""
  if [[ "$task" == "audit-intent" ]]; then
    audit_claim_ids="unvalidated"
  fi
  if [[ -n "$AUDIT_CLAIMS_FILE" ]]; then
    (( ! WRITES_CODE )) || abort_precondition "$entry" "--audit-claims requires a read-only audit-intent task"
    local -x GIT_NO_REPLACE_OBJECTS=1
  fi
  engine="${ENGINE_OVERRIDE:-$(jq -r '.engine' <<< "$entry")}"
  # A GitHub repository meute keeps the checkout of: clone or refresh it first,
  # so the run reads what is on GitHub now and never a stale copy.
  local clone_account; clone_account="$(jq -r '.clone // ""' <<< "$entry")"
  if [[ -n "$clone_account" ]]; then
    if (( DRY_RUN )); then
      [[ -d "$REPO_PATH/.git" ]] || { note "dry run: ${key} would first clone $(jq -r '.upstream' <<< "$entry")"; exit 0; }
    else
      python3 -B "${MEUTE_ROOT}/lib/checkout.py" --root "$MEUTE_ROOT" --account "$clone_account" \
          --repo "$(jq -r '.upstream' <<< "$entry")" --path "$REPO_PATH" 9>&- \
        || abort_entry "$entry" "checkout-failed"
    fi
  fi
  local kind; kind="$(jq -r '.kind' <<< "$entry")"
  local collect; collect="$(jq -r '.collect // ""' <<< "$entry")"
  # A pinned run's token must not reach the engine by another door: the same
  # value may be exported here. Dropped from the login probe, the collector
  # (which asks gh's own store) and the engine alike.
  if [[ -n "$(jq -r '.account // ""' <<< "$entry")" ]]; then
    ENGINE_ENV+=( -u GH_TOKEN -u GITHUB_TOKEN -u GH_ENTERPRISE_TOKEN -u GITHUB_ENTERPRISE_TOKEN )
  fi
  # The tier's tool list is what keeps untrusted text harmless, and only claude
  # is handed it: the manifest pins the engine, and --engine cannot undo that.
  [[ -z "$collect" || "$engine" == "claude" ]] \
    || abort_precondition "$entry" "this task runs on claude only: codex ignores the tier's tool list"

  # A stage entry (PRP-004 s4.3) is a tier-3 ticket mid-pipeline: a review or a
  # resolve of either round runs below (host runtime); publish runs no engine and is
  # handled whole by stage_publish (lib/stage_run.sh). The log names the stage the entry
  # is FOR (review-2 is the review stage again, resolve-2 the resolve).
  local stage_entry stage_head=""
  stage_entry="$(jq -r '.stage_entry' <<< "$entry")"
  if [[ "$stage_entry" == "true" ]]; then
    STAGE="$(jq -r '.stage' <<< "$entry")"; STAGE_RUN=1
    STAGE_KIND="${STAGE%-[0-9]}"
    LOG_STAGE="$STAGE_KIND"
    case "$STAGE" in
      review|review-2|review-3|resolve|resolve-2) ;;
      publish) stage_publish "$entry" ;;   # runs no engine, and never returns
      *) abort_entry "$entry" "the ${STAGE} stage is not runnable" ;;
    esac
    stage_head="$(jq -r '.reviewed_head' <<< "$entry")"
    # The entry's engine is derived from the row, never chosen: the other engine
    # reviews, the builder resolves. --engine may not retarget it.
    engine="$(jq -r '.engine' <<< "$entry")"
    [[ -z "$ENGINE_OVERRIDE" || "$ENGINE_OVERRIDE" == "$engine" ]] \
      || abort_precondition "$entry" "--engine ${ENGINE_OVERRIDE} cannot retarget the ${STAGE} stage, which runs on ${engine}"
    case "$STAGE_KIND" in
      resolve) template="${MEUTE_ROOT}/tasks/resolve.md" ;;
      *)       template="${MEUTE_ROOT}/tasks/review.md" ;;
    esac
    [[ -f "$template" ]] || die "missing stage template: ${template}"
  fi
  # Rule 5, fail closed. A container run needs a pinned image to run in;
  # without one the answer is the validator's, not a fallback to the host.
  # And with one, Phase 2b has yet to put a credential inside it -- a repo that
  # isolation must not be quietly run without it, and the CLI may not talk
  # it down either: --runtime host is accepted only where the manifest
  # already says host, so it changes nothing; against anything else -- a
  # container repo, a missing or unreadable runtime -- it is the same silent
  # loss of isolation, asked for by hand. Anything that is not plainly
  # `host` takes the container path below.
  local manifest_runtime runtime
  manifest_runtime="$(jq -r '.runtime // ""' <<< "$entry")"
  runtime="${RUNTIME_OVERRIDE:-$manifest_runtime}"
  [[ "$RUNTIME_OVERRIDE" != "host" || "$manifest_runtime" == "host" ]] \
    || abort_precondition "$entry" "repo opted into isolation; --runtime host is not a downgrade path before Phase 2"
  CONTAINER_MODE=0
  if [[ "$runtime" != "host" ]]; then
    [[ -n "$(jq -r '.image.tag // ""' <<< "$entry")" ]] \
      || abort_precondition "$entry" "$(manifest_section "$kind").${repo}.image: tag and digest are required when runtime is container"
    # A review stage on a container repo is not built: the stage clones the
    # branch, and a branch a container build left only as an aside ref needs
    # the import path of PRP-004 s4.2. Refused, not run on the host.
    (( ! STAGE_RUN )) || abort_entry "$entry" "the ${STAGE} stage is not runnable on a runtime: container repo yet"
    # Phase 2b: the entry is dispatched into the container rather than
    # refused. eligible() has already asserted the pin and the proxy for it
    # -- everything 2a built to fail closed is load-bearing from here.
    CONTAINER_MODE=1
  fi

  # Rotating lens: one narrow angle per run, advanced only on success.
  local stage_preflight_msg=""
  local lenses lens="none" lens_index=0
  lenses="$(jq -r '.lenses | join(",")' <<< "$entry")"
  if [[ -n "$lenses" ]] && (( ! STAGE_RUN )); then
    lens_index="$(state_get "lens.${repo}.${task}")"; lens_index="${lens_index:-0}"
    local -a lens_list; IFS=',' read -ra lens_list <<< "$lenses"
    lens="${lens_list[$(( lens_index % ${#lens_list[@]} ))]}"
  fi

  if (( CONTAINER_MODE )); then
    # Named before the probe, not after it: a preflight that fails exits
    # here, and §7's demotion rule excludes `stage=preflight` lines BY NAME.
    # Logged as `-`, a signed-out credential would count toward demoting the
    # repo for a reason that has nothing to do with the repo.
    LOG_RUNTIME="$runtime"; LOG_IMAGE="${CONTAINER_IMAGE_ID:0:12}"; LOG_STAGE="preflight"
    preflight_container "$entry" "$engine" \
      || abort_precondition "$entry" "preflight: ${PREFLIGHT_DETAIL}"
    LOG_STAGE="build"
  elif (( STAGE_RUN )); then
    # A host login that fails is a Blocked ticket, not a died fire (PRP-004
    # s4.3): the engine cannot judge, and nothing may stand in for it. preflight
    # exits the shell it runs in, so it is asked in a subshell first.
    LOG_RUNTIME="$runtime"
    if stage_preflight_msg="$(preflight "$engine" 2>&1)"; then
      preflight "$engine"
    else
      stage_preflight_msg="${stage_preflight_msg#meute: }"
    fi
  else
    preflight "$engine"
    LOG_RUNTIME="$runtime"
  fi

  # Unique branch and report path even if the slot fires twice in one day. A
  # stage works the branch the row names and cuts no new one.
  local suffix=2 report_rel
  if (( STAGE_RUN )); then
    BRANCH="$(jq -r '.branch' <<< "$entry")"
    report_rel="reports/${repo}/${task}-${STAGE}-${DATE}.md"
  else
    # A roadmap item's branch carries its ticket: the driver deletes a merged draft, and
    # the next one that day must not take the name its pull request still has on GitHub.
    local branch_stem="${BRANCH_PREFIX}/${task}-${DATE}"
    [[ -z "$(jq -r '.roadmap // ""' <<< "$entry")" ]] || branch_stem+="-$(jq -r '.ticket_id' <<< "$entry")"
    BRANCH="$branch_stem"
    while git -C "$REPO_PATH" rev-parse --verify -q "$BRANCH" >/dev/null 2>&1; do
      BRANCH="${branch_stem}.${suffix}"; suffix=$(( suffix + 1 ))
    done
    report_rel="reports/${repo}/${task}-${DATE}.md"
  fi
  suffix=2
  local report_stem="${report_rel%.md}"
  while [[ -e "${MEUTE_ROOT}/${report_rel}" ]]; do
    report_rel="${report_stem}.${suffix}.md"; suffix=$(( suffix + 1 ))
  done

  local base_ref="HEAD"
  if [[ -n "$default_branch" ]] && git -C "$REPO_PATH" rev-parse --verify -q "$default_branch" >/dev/null 2>&1; then
    base_ref="$default_branch"
  fi
  # A repository with no commits yet (`git init` and nothing else) has no
  # tree to audit and nothing to cut a worktree from. Stepped over like a
  # failed worktree add -- logged, marked, cursor advanced -- because dying
  # here under set -e would pin the slot on it every fire, visible only in
  # the journal. Recorded on dry runs too: an unborn HEAD is a fact about the
  # repository, not an effect of running.
  if (( STAGE_RUN )); then
    # The base the build recorded, not the default branch's tip now: the review's
    # diff is base...head, and the base is an ancestor of the branch.
    base_ref="$(jq -r '.base' <<< "$entry")"
    BASE_SHA="$(git -C "$REPO_PATH" rev-parse --verify -q "${base_ref}^{commit}")" || BASE_SHA=""
  else
    BASE_SHA="$(git -C "$REPO_PATH" rev-parse --verify -q "${base_ref}^{commit}")" \
      || abort_entry "$entry" "no-head"
  fi
  # Everything a stage needs true before an engine is spent on it. Each failure
  # ends the ticket Blocked: the branch is kept, nothing is published.
  local stage_tip="" stage_why=""
  if (( STAGE_RUN )); then
    stage_tip="$(git -C "$REPO_PATH" rev-parse --verify -q "refs/heads/${BRANCH}^{commit}" 2>/dev/null)" || stage_tip=""
    if [[ -n "$stage_preflight_msg" ]]; then
      stage_why="preflight: ${stage_preflight_msg}"
    elif [[ "$BRANCH" == refs/* || "$BRANCH" == -* ]]; then
      stage_why="the row names ${BRANCH}, which is not a local branch a stage can work"
    elif [[ -z "$BASE_SHA" ]]; then
      stage_why="the recorded base commit is not in the repository"
    elif [[ -z "$stage_tip" ]]; then
      stage_why="branch missing: ${BRANCH} no longer exists"
    elif [[ "$stage_tip" != "$stage_head" ]]; then
      stage_why="the branch moved since it was reviewed: ${BRANCH} is at ${stage_tip:0:12}, the row recorded ${stage_head:0:12}"
    elif [[ "$STAGE" == resolve-2 ]] && (( $(jq -r '.resolve_rounds // 1' <<< "$entry") < 2 )); then
      # The manifest is asked again, as for a publish: a row left behind by a
      # setting since turned off spends no builder.
      stage_why="a second resolve round is off for this repo"
    fi
    [[ -z "$stage_why" ]] || stage_block "$entry" "$stage_why"
    # Not a verdict on the ticket: the owner has the branch open, which is how a
    # draft is read. Stepped over and retried, the row untouched.
    if [[ "$STAGE_KIND" == resolve ]] && scratch_branch_is_checked_out "$REPO_PATH" "$BRANCH"; then
      abort_entry "$entry" "branch ${BRANCH} is checked out in the owner's repository"
    fi
  fi
  if [[ -n "$AUDIT_CLAIMS_FILE" ]]; then
    audit_claims="${RUN_TMP}/audit-claims.json"
    local claim_validation_error
    claim_validation_error="$(python3 "${MEUTE_ROOT}/lib/audit_intent.py" prepare -- \
      "$AUDIT_CLAIMS_FILE" "$REPO_PATH" "$BASE_SHA" 2>&1 > "$audit_claims")" \
      || abort_precondition "$entry" "$(engine_detail_clean "${claim_validation_error:-invalid --audit-claims list}")"
    audit_claim_digest="$(sha256sum < "$audit_claims")"
    audit_claim_digest="${audit_claim_digest%% *}"
  fi

  local run_id="" report_sha256=""
  if (( RECORD_EVIDENCE )); then
    local claim
    claim="$(python3 "${MEUTE_ROOT}/lib/native_evidence.py" "$STATE_DIR" "$repo" "$task" \
      "$SLOT" "$DATE" "$STARTED_AT" "$BASE_SHA" "$engine" "$AUTH_MODE" "$PRODUCT_TASK")" \
      || die "could not record native run claim"
    IFS=$'\t' read -r run_id report_rel <<< "$claim"
  fi

  # The agent runs with the worktree as its cwd, and under dontAsk a read
  # outside cwd is refused. So the path the prompt calls "checked out at" has
  # to be the worktree, not the repo it was cut from -- the first
  # market-comparison run had every Read/Glob of the original path denied.
  # Fixed here rather than at the call site because it is deterministic.
  if [[ -n "${MEUTE_MANAGED_RUN_ID:-}" ]]; then
    [[ "$MEUTE_MANAGED_RUN_ID" =~ ^[0-9a-f]{32}$ ]] || die "invalid managed run id"
    WORKTREE="${WORKTREE_DIR}/.managed-${MEUTE_MANAGED_RUN_ID}"
  else
    WORKTREE="${WORKTREE_DIR}/${repo}-${task}-${DATE}.$$"
  fi
  # Inside the container the scratch tree is mounted at /work, so that is
  # what the prompt must call "checked out at": a host path the agent cannot
  # reach would fail every Read the template asks for.
  local agent_path="$WORKTREE"
  (( CONTAINER_MODE )) && agent_path="/work"
  # A ticket stage's issue, fetched by the runner because the stage has no gh.
  # A dry run calls nothing outside this machine.
  local ticket_collect issue_content=""
  ticket_collect="$(jq -r '.ticket_collect // ""' <<< "$entry")"
  # A stage reads the ticket's own text; the issue fetch is the build's.
  if [[ -n "$ticket_collect" ]] && (( ! STAGE_RUN )); then
    if (( DRY_RUN )); then
      issue_content="(the runner collects the issue here at run time)"
    else
      collect_ticket "$entry"
      issue_content="$TICKET_CONTENT"
    fi
  fi

  local dry_prompt="${STATE_DIR}/dry-run-prompt.md" prompt_file
  prompt_file="$dry_prompt"
  if (( ! DRY_RUN )) || [[ -n "$audit_claims" ]]; then prompt_file="$(mktemp)"; fi
  # What a run writes is committed, so it must be able to take a file away again.
  # Not a rule for `rm`, which would reach the whole host: git refuses any path
  # outside the checkout, or through a symlink. Added here because the manifest refuses git
  # rules. codex has its own sandbox, in which git cannot write its index.
  local can_delete=0
  if (( WRITES_CODE )) && [[ "$engine" == claude && -n "$ALLOWED_TOOLS" && ",${TOOLS}," == *,Bash,* ]]; then
    can_delete=1; ALLOWED_TOOLS+=" Bash(git rm:*) Bash(git clean -fd --:*)"
  fi
  # Said here, once, for every template that quotes the list: no rule names
  # these, and a model told "those prefixes exactly" would not try them.
  local allowed_note="${ALLOWED_TOOLS:-<none: no shell command is pre-approved>}"
  # The resolve template carries the reviewer's findings; a missing sidecar is a
  # Blocked ticket, not a resolve with nothing to resolve.
  local stage_findings="" stage_appendix="" stage_report_path=""
  # Not the real name: the reviewer is not to write it.
  (( ! STAGE_RUN )) || stage_report_path="(the runner files it)"
  if [[ "$STAGE_KIND" == resolve ]]; then
    stage_findings="$(stage_findings_text "${repo}/$(jq -r '.ticket_id' <<< "$entry")")" \
      || stage_block "$entry" "the review's findings were not recorded for this ticket"
  elif (( STAGE_RUN )); then
    stage_appendix="${RUN_TMP}/stage-appendix"
    stage_review_appendix "$(jq -r '.build_report' <<< "$entry")" "$REPO_PATH" "$BASE_SHA" "$stage_head" \
      > "$stage_appendix" || stage_block "$entry" "$STAGE_WHY"
    local last_review=1
    [[ "$STAGE" != review-2 ]] || (( $(jq -r '.resolve_rounds // 1' <<< "$entry") < 2 )) || last_review=0
    [[ "$STAGE" == review ]] \
      || stage_earlier_review "${repo}/$(jq -r '.ticket_id' <<< "$entry")" "$last_review" >> "$stage_appendix"
  fi
  if [[ ",${TOOLS}," == *,Bash,* ]]; then
    allowed_note+=$'\n\n# Also allowed, though not listed above: read-only git status, diff, log and\n# show. Do not use --output or redirect output into files.'
    (( ! can_delete )) \
      || allowed_note+=$'\n\n# To delete a file git tracks: git rm -- PATH. One it does not track, such as a\n# report your test run left: git clean -fd -- PATH, always with a path. What you\n# leave in the worktree is committed.'
    ! setup_wanted "$entry" \
      || allowed_note+=$'\n\n# The runner has installed the dependencies the base commit declares. Do not\n# install any yourself.'
  fi
  python3 "$MANIFEST_PY" render "$template" \
    "REPO_NAME=${repo}" "REPO_SPEC=${spec}" "REPO_PATH=${agent_path}" \
    "TASK=${task}" "TIER=${tier}" "DATE=${DATE}" "BRANCH=${BRANCH}" \
    "FILE_BUDGET=${file_budget}" "LENS=${lens}" "REPORT_PATH=${stage_report_path:-$report_rel}" \
    "ALLOWED_COMMANDS=${allowed_note}" \
    "DEFAULT_BRANCH=${base_ref}" "BASE_SHA=${BASE_SHA}" "UPSTREAM=$(jq -r '.upstream' <<< "$entry")" \
    "ETIQUETTE=$(jq -r '.etiquette' <<< "$entry")" \
    "ETIQUETTE_CONTENT=$(etiquette_content "$entry")" \
    "TICKET_ID=$(jq -r '.ticket_id' <<< "$entry")" \
    "TICKET_TITLE=$(jq -r '.ticket_title' <<< "$entry")" \
    "TICKET_NOTES=$(jq -r '.ticket_notes' <<< "$entry")" \
    "ISSUE_CONTENT=${issue_content}" "FINDINGS=${stage_findings}" \
    > "$prompt_file" || die "prompt render failed for ${template}"
  [[ -z "$stage_appendix" ]] || cat -- "$stage_appendix" >> "$prompt_file"
  # What the roadmap already holds, delivered and skipped items too, so a planning run
  # does not propose it again.
  if [[ "$(jq -r '.on_request // false' <<< "$entry")" == true && -f "${STATE_DIR}/roadmap.json" ]]; then
    { printf '\n## Already on the Meute roadmap (do not propose these again)\n\n'
      jq -r --arg repo "$repo" '.items[] | select(.repo == $repo) | "- \(.title) (\(.state))"' "${STATE_DIR}/roadmap.json"
    } >> "$prompt_file" || die "state/roadmap.json could not be read"
  fi
  if [[ -n "$audit_claims" ]]; then
    {
      printf '\n## Operator claim list\n\n```json\n'
      cat "$audit_claims"
      printf '```\n'
    } >> "$prompt_file"
    # codex takes the entire prompt as one argv element, which Linux caps at
    # 128 KiB. claude reads it on stdin; the cap is applied to both engines.
    local prompt_bytes
    prompt_bytes="$(wc -c < "$prompt_file")"
    (( prompt_bytes <= 96 * 1024 )) \
      || abort_precondition "$entry" "pinned audit prompt exceeds 96 KiB"
    if (( DRY_RUN )); then
      mv -- "$prompt_file" "$dry_prompt"
      prompt_file="$dry_prompt"
    fi
  fi

  if (( DRY_RUN )); then
    note "would run: key=${key} tier=${tier} engine=${engine} model=$(model_label "$engine") lens=${lens} runtime=${runtime}"
    if [[ "$engine" == codex ]]; then
      note "  branch=${BRANCH} base=${base_ref}@${BASE_SHA:0:8} sandbox=$(codex_sandbox "$runtime" "$WRITES_CODE")"
    else
      note "  branch=${BRANCH} base=${base_ref}@${BASE_SHA:0:8} tools=${TOOLS} mode=${PERMISSION_MODE}"
      note "  allowed=${ALLOWED_TOOLS:-<none>}"
    fi
    ! setup_wanted "$entry" || note "  setup: the repo's setup.run comes first, on the base commit"
    ! { (( STAGE_RUN )) && [[ "$STAGE_KIND" != resolve ]] && review_tests_wanted "$entry"; } \
      || note "  tests: the runner runs setup.test before the review, on the reviewed commit"
    note "  report=${report_rel} auth=${AUTH_MODE} prompt=${prompt_file} ($(wc -c < "$prompt_file") bytes)"
    exit 0
  fi

  # Asked of the commit about to be checked out, by SHA: the branch a later
  # stage continues if it exists (as scratch_clone decides), else the base
  # both checkouts below are cut from. The suffix loop above makes BRANCH
  # fresh today, so the first case is Phase 4's.
  local lfs_at="$BASE_SHA"
  lfs_at="$(git -C "$REPO_PATH" rev-parse --verify -q "refs/heads/${BRANCH}^{commit}" 2>/dev/null)" \
    || lfs_at="$BASE_SHA"
  scratch_git_env "$REPO_PATH" "$lfs_at"
  # With the LFS filter off, `git add` stores an LFS file as its full
  # content -- the runner's add and an engine's own alike -- and a check of
  # what was staged would read .gitattributes from the tree the engine just
  # edited. So a tier that writes is refused before anything is checked out:
  # a precondition the operator remedies by installing git-lfs, logged at
  # stage=preflight so §7's demotion counter does not hold it against the
  # repo. Read-only tiers run on the pointer files.
  if (( SCRATCH_LFS_OVERRIDE && WRITES_CODE )); then
    LOG_STAGE="preflight"
    abort_precondition "$entry" "lfs-repo-needs-git-lfs-for-write-tiers"
  fi
  # Every run that gets here under the override is read-only, so its branch
  # never holds anything meute keeps: cleanup deletes it whatever it points
  # at. The check after the engine names a move; this closes the window
  # after that check, where a child the engine left running could still
  # commit before cleanup.
  # A stage's branch is the ticket's deliverable, never a scratch branch: it is
  # not discarded (cleanup leaves it alone for a stage as well).
  (( SCRATCH_LFS_OVERRIDE && ! STAGE_RUN )) && DISCARD_BRANCH=1
  trap 'outcome_on_exit cleanup' EXIT
  if (( CONTAINER_MODE )); then
    # A linked worktree's .git points at a host path that is not there on the
    # other side of the mount, so the container gets a self-contained clone
    # (PRP-004 §4.2). The owner's checkout is never mounted.
    scratch_branch_is_checked_out "$REPO_PATH" "$BRANCH" \
      && abort_entry "$entry" "branch ${BRANCH} is checked out in the owner's repository"
    scratch_clone "$REPO_PATH" "$WORKTREE" "$base_ref" "$BRANCH" "$BASE_SHA" \
      || abort_entry "$entry" "scratch-clone-failed"
  else
    # An LFS repo's post-checkout exits 2 without git-lfs; off for this one
    # command, never the run.
    local -a checkout_c=()
    if (( SCRATCH_LFS_OVERRIDE )); then checkout_c=( -c core.hooksPath=/dev/null ); fi
    if (( STAGE_RUN )) && setup_wanted "$entry"; then
      # Setup runs the checkout's own install scripts, so never the branch's: see
      # lib/repo_setup.sh. The branch is checked out over what it installed.
      local stage_ref="$stage_head"
      local -a stage_detach=( --detach )
      if [[ "$STAGE_KIND" == resolve ]]; then stage_ref="$BRANCH"; stage_detach=(); fi
      git -C "$REPO_PATH" "${checkout_c[@]}" worktree add -q --detach "$WORKTREE" "$BASE_SHA" 9>&- \
        || abort_entry "$entry" "worktree-add-failed"
      copy_worktree_files "$entry"
      setup_run "$entry" || abort_entry "$entry" "$SETUP_WHY"
      git -C "$WORKTREE" "${checkout_c[@]}" checkout -q --force "${stage_detach[@]}" "$stage_ref" -- 9>&- \
        || abort_entry "$entry" "worktree-add-failed"
    elif [[ "$STAGE_KIND" == resolve ]]; then
      # The branch itself, no -b: the resolve's commit lands on it. Its tip was
      # asserted to be the reviewed head above.
      git -C "$REPO_PATH" "${checkout_c[@]}" worktree add -q "$WORKTREE" "$BRANCH" 9>&- \
        || abort_entry "$entry" "worktree-add-failed"
    elif (( STAGE_RUN )); then
      # A review reads the reviewed commit, detached: whatever its test runs
      # write is lost with the checkout, and no ref of the ticket can move.
      git -C "$REPO_PATH" "${checkout_c[@]}" worktree add -q --detach "$WORKTREE" "$stage_head" 9>&- \
        || abort_entry "$entry" "worktree-add-failed"
    else
      # From BASE_SHA, not $base_ref: the ref can move after it was resolved,
      # and the tree checked out must be the one LFS detection was asked of.
      git -C "$REPO_PATH" "${checkout_c[@]}" worktree add -q -b "$BRANCH" "$WORKTREE" "$BASE_SHA" 9>&- \
        || abort_entry "$entry" "worktree-add-failed"
    fi
  fi
  local REVIEW_TESTS_SAID=""
  if (( STAGE_RUN )) && [[ "$STAGE_KIND" != resolve ]] && review_tests_wanted "$entry"; then
    review_tests_run "$entry" "$stage_head" > "${RUN_TMP}/review-tests" || abort_entry "$entry" "$SETUP_WHY"
    cat -- "${RUN_TMP}/review-tests" >> "$prompt_file" || abort_entry "$entry" "cannot add the test result to the prompt"
  fi
  if [[ -n "$collect" ]]; then collect_input "$entry" "$collect"; fi
  if [[ -z "$audit_claims" ]]; then
    copy_worktree_files "$entry"
  elif jq -e '.worktree_files | length > 0' <<< "$entry" >/dev/null; then
    note "pinned audit uses the commit checkout without worktree file overlays"
  fi
  # A build's checkout is the base commit. A failure is the attempt's: the ticket or
  # the stage row stays, and no engine was started.
  if (( ! STAGE_RUN )) && setup_wanted "$entry"; then
    setup_run "$entry" || abort_entry "$entry" "$SETUP_WHY"
  fi

  local out err; out="$(mktemp)"; err="$(mktemp)"
  # Everything the runner reads back lands here, never in /work: the capture
  # would otherwise be swept into the branch by commit_worktree's `git add -A`.
  OUT_DIR="$(mktemp -d "${TMPDIR:-/tmp}/meute-out-XXXXXX")"
  CODEX_LAST="$(mktemp)"
  (( CONTAINER_MODE )) && CODEX_LAST="${OUT_DIR}/codex-last"
  REPORT=""; ENGINE_STATUS="error"; ENGINE_DETAIL=""; COST="-"; TURNS="-"; RATE_LIMITED=0
  local rc=0
  # lib/engines.sh builds the argv and runs nothing; the working directory,
  # the timeout and the redirection are supplied here because they differ on
  # the two sides of the container boundary. This is the host side, and it
  # runs each engine exactly where it has always run: claude from inside the
  # worktree (under dontAsk a read outside cwd is refused), codex from the
  # runner's own cwd with --cd naming the worktree. They are not unified,
  # because what codex's `-s workspace-write` derives its writable root from
  # -- cwd or --cd -- is unverified (PRP-004 §8), and moving the process
  # would change the sandbox's shape on a guess.
  local -a engine_cd=() review_env=()
  # A reviewer runs the branch's tests, which need a temp directory. Its own: the
  # run's holds the prompt and the verdict file, and the branch is untrusted code.
  local engine_writable=""
  if (( STAGE_RUN )) && [[ "$STAGE_KIND" != resolve ]]; then
    mkdir -m 700 "${RUN_TMP}/review-tmp" || die "cannot create the review's temp directory"
    review_env=( "TMPDIR=${RUN_TMP}/review-tmp" ); engine_writable=tmp
  fi
  local -a SETUP_ENV=()
  if setup_wanted "$entry"; then
    local tests_tmp="${RUN_TMP}/review-tmp"
    # codex may write only to its own TMPDIR; everyone else gets a short path.
    if [[ -z "$engine_writable" || "$engine" != codex ]]; then
      tests_tmp_init || abort_entry "$entry" "cannot create the tests' temp directory"
      tests_tmp="$TESTS_TMP"
    fi
    setup_env "$entry" "$tests_tmp" || abort_entry "$entry" "$SETUP_WHY"
  fi
  # Both engines read the prompt on stdin, never the runner's own, which from
  # a terminal would hold the run until its timeout.
  local engine_stdin=/dev/null
  # container_run's, which reads it by name: set for both engines.
  local CONTAINER_PROMPT_FILE=""
  if (( CONTAINER_MODE )); then
    # The paths the engine is told about are the container's, and podman
    # enforces the timeout, so neither cd nor `timeout` belongs here.
    case "$engine" in
      claude) engine_argv_claude; CONTAINER_PROMPT_FILE="$prompt_file" ;;
      codex)  engine_argv_codex  "$prompt_file" /work /out/codex-last container \
                || abort_precondition "$entry" "empty prompt"
              CONTAINER_PROMPT_FILE="$prompt_file" ;;
      *) die "unknown engine: $engine" ;;
    esac
    reserve_codex_run "$engine"
    container_run "$entry" build "$engine" "$WORKTREE" "$OUT_DIR" -- \
      "${ENGINE_ARGV[@]}" 9>&- > "$out" 2> "$err" || rc=$?
  else
    case "$engine" in
      claude) engine_argv_claude; engine_stdin="$prompt_file"; engine_cd=( cd "$WORKTREE" ) ;;
      codex)  engine_argv_codex  "$prompt_file" "$WORKTREE" "$CODEX_LAST" host "$engine_writable" \
                || abort_precondition "$entry" "empty prompt"
              engine_stdin="$prompt_file"; engine_cd=( : ) ;;
      *) die "unknown engine: $engine" ;;
    esac
    reserve_codex_run "$engine"
    ( "${engine_cd[@]}" && timeout --kill-after=30 "$TIMEOUT_SECONDS" \
        "${ENGINE_ENV[@]}" "${review_env[@]}" "${SETUP_ENV[@]}" "${ENGINE_ARGV[@]}" ) 9>&- < "$engine_stdin" > "$out" 2> "$err" || rc=$?
  fi
  case "$engine" in
    claude) extract_claude "$out" || true ;;
    codex)  extract_codex "$out" "$err" "$rc" || true ;;
  esac
  if (( rc != 0 )) && [[ "$ENGINE_STATUS" == "ok" ]]; then
    ENGINE_STATUS="error"; ENGINE_DETAIL="engine exited ${rc}"
  fi
  [[ -n "$REPORT" ]] || { ENGINE_STATUS="error"; ENGINE_DETAIL="${ENGINE_DETAIL:-empty report}"; }
  # The token secret was present at the preflight, but it can vanish before
  # the build starts, and podman then refuses the container. Recorded as a
  # build failure, that would count toward demoting the REPO (§7) for a
  # credential it has nothing to do with. So a failed claude container run
  # asks the preflight's own host-side question again, and an absent secret
  # (podman's exit status 1 -- never its stderr) is logged as the preflight
  # failure it is, with the preflight's detail. Only when the container
  # process never existed (container_run's CONTAINER_STARTED, from podman's
  # --pidfile): one that started already held its token, so a secret deleted
  # while claude runs never makes claude's own failure the preflight's. The
  # exit status alone cannot say this -- podman forwards claude's, and claude
  # can exit 125 too. 125 stays a conjunct because, for a container that
  # never started, it can only be podman's own; it keeps out a refusal by
  # container_argv (1) and the outer wall clock (124), which a secret
  # deleted at the same moment did not cause.
  if (( CONTAINER_MODE && ! ${CONTAINER_STARTED:-1} && rc == 125 )) && [[ "$engine" == "claude" ]]; then
    if ! preflight_container "$entry" claude && [[ "$PREFLIGHT_SECRET_RC" == "1" ]]; then
      LOG_STAGE="preflight"; ENGINE_STATUS="error"; ENGINE_DETAIL="preflight: ${PREFLIGHT_DETAIL}"
    fi
  fi

  # Under the LFS override any `git add` stores full blobs, and a tier's
  # writes_code:false does not stop its engine committing. Before meute
  # commits anything, the branch and HEAD must still be at the base; if
  # anything moved them the run is an error and cleanup deletes the branch,
  # so nothing reaches the owner's refs (host) or is fetched back (container).
  if (( SCRATCH_LFS_OVERRIDE )); then
    local branch_at head_at
    branch_at="$(git -C "$WORKTREE" rev-parse --verify -q "refs/heads/${BRANCH}^{commit}" 2>/dev/null)" || branch_at=""
    head_at="$(git -C "$WORKTREE" rev-parse --verify -q "HEAD^{commit}" 2>/dev/null)" || head_at=""
    local expect_at="$BASE_SHA"; (( ! STAGE_RUN )) || expect_at="$stage_head"
    if [[ "$branch_at" != "$expect_at" || "$head_at" != "$expect_at" ]]; then
      (( STAGE_RUN )) || DISCARD_BRANCH=1
      abort_entry "$entry" "lfs-branch-moved-without-git-lfs"
    fi
  fi

  # The self-budget gate only sees meute's own spend, never the subscription
  # it draws from -- a 429 here means the real pool is already gone and every
  # slot until the hold lifts would fail the same way for nothing.
  if (( RATE_LIMITED )); then
    local hold_secs paused_until
    hold_secs="$(hold_duration_seconds "$RATE_LIMIT_HOLD")"
    paused_until="$(hold_extend "$hold_secs" "auto: provider rate limit — ${ENGINE_DETAIL}")"
    note "provider rate limit hit; auto-paused until $(hold_until_human "$paused_until")"
  fi

  if [[ -n "$audit_claims" ]]; then
    check_audit_claim_results "$audit_claims"
  fi
  write_report "$report_rel" "$entry" "$engine" "$lens" "$base_ref" "$err" "$run_id"
  [[ -z "$REVIEW_TESTS_SAID" ]] || stage_report_note "$report_rel" "Tests" "$REVIEW_TESTS_SAID" \
    || note "could not add the test result to ${report_rel}"
  if [[ -n "$run_id" ]]; then
    report_sha256="$(sha256sum < "${MEUTE_ROOT}/${report_rel}")"
    report_sha256="${report_sha256%% *}"
  fi

  local committed="-" imported=""
  # A stage run that did not finish -- a 429, a crash -- leaves its partial
  # edits uncommitted: the branch must stay at the head the stage was given, or
  # the retry would find it moved and end the ticket Blocked.
  if (( STAGE_RUN )) && { (( RATE_LIMITED )) || [[ "$ENGINE_STATUS" != "ok" ]]; }; then
    committed="none"
  elif (( WRITES_CODE )); then
    local commit_rc=0
    committed="$(commit_worktree "$repo" "$task" "$lens")" || commit_rc=$?
    # 3: a refusal commit_worktree names on stdout (a commit git itself
    # refused); nothing was committed.
    if (( commit_rc == 3 )); then abort_entry "$entry" "$committed"; fi
    (( commit_rc == 0 )) || exit "$commit_rc"
  fi
  # cleanup removes the clone, so anything committed in it has to reach the
  # owner's repository first (PRP-004 §4.2). A fetch git refuses -- the
  # branch moved on, or is checked out -- lands on a dated aside ref rather
  # than being lost with the directory.
  if (( CONTAINER_MODE )) && [[ "$committed" != "-" && "$committed" != "none" ]]; then
    if scratch_import "$REPO_PATH" "$WORKTREE" "$BRANCH" "$DATE"; then
      imported="$SCRATCH_IMPORT"
      [[ "$imported" == "branch" ]] \
        || ENGINE_DETAIL="${ENGINE_DETAIL:+${ENGINE_DETAIL}; }branch-imported-aside:${SCRATCH_IMPORT_REF}"
    else
      ENGINE_STATUS="error"
      ENGINE_DETAIL="${ENGINE_DETAIL:+${ENGINE_DETAIL}; }could not import ${BRANCH} from the scratch tree"
    fi
  fi

  # Opt-in (repos: `review: true`, set on the entry only for a tier-3 build):
  # an ok build that committed leaves the row the review stage will read, and
  # the ticket stays queued so the row is consumed by the review stage.
  # The row names a ref only if its tip is the commit just made -- in container
  # mode the ref the import reached. If the handoff cannot be made (the ref is
  # not the commit, or the row did not land as written) the entry fails and
  # keeps its ticket: it must not fall through to retirement, which would drop
  # a build that was meant for review. Without the key none of this runs.
  local ticket_id; ticket_id="$(jq -r '.ticket_id' <<< "$entry")"
  # A stage entry ends in its own transition (stage_conclude), never in a
  # build's row write or its retirement of the ticket.
  if (( STAGE_RUN )); then stage_conclude "$entry" "$report_rel" "$committed"; fi
  local row_written=0 review_failed=0
  if [[ -n "$ticket_id" && "$(jq -r '.review // false' <<< "$entry")" == "true" \
        && "$(jq -r '.stage_entry // false' <<< "$entry")" != "true" \
        && "$committed" != "-" && "$committed" != "none" && "$ENGINE_STATUS" == "ok" ]]; then
    local row_branch="$BRANCH" row_at="" built_at="" row_key="${repo}/${ticket_id}" row_why=""
    (( ! CONTAINER_MODE )) || row_branch="$SCRATCH_IMPORT_REF"
    built_at="$(git -C "$WORKTREE" rev-parse --verify -q "HEAD^{commit}" 2>/dev/null)" || built_at=""
    [[ -z "$row_branch" ]] \
      || row_at="$(git -C "$REPO_PATH" rev-parse --verify -q "${row_branch}^{commit}" 2>/dev/null)" || row_at=""
    if [[ -z "$built_at" || "$row_at" != "$built_at" ]]; then
      row_why="review-row-skipped:branch-is-not-the-commit"
    elif [[ "$row_key" =~ [[:cntrl:]] || "$row_key" == *\\* ]]; then
      row_why="review-row-failed:unsafe-key"
    else
      local want_row got_row f
      want_row="$row_key"
      # built_at is the reviewed head: the commit publish must still find at the tip.
      for f in review "$row_branch" "$BASE_SHA" "$report_rel" "$engine" "$built_at"; do want_row+=$'\t'"$f"; done
      kv_set_row "${STATE_DIR}/stages" "$row_key" review "$row_branch" "$BASE_SHA" "$report_rel" "$engine" "$built_at" 2>/dev/null \
        || row_why="review-row-failed:write"
      if [[ -z "$row_why" ]]; then
        got_row="$(kv_row "${STATE_DIR}/stages" "$row_key" 2>/dev/null)" || got_row=""
        [[ "$got_row" == "$want_row" ]] || row_why="review-row-failed:read-back"
      fi
    fi
    if [[ -z "$row_why" ]]; then
      row_written=1
    else
      review_failed=1
      ENGINE_STATUS="error"
      ENGINE_DETAIL="${ENGINE_DETAIL:+${ENGINE_DETAIL}; }${row_why}; ticket ${ticket_id} kept queued"
    fi
  fi

  # A tier-3 ticket that produced a branch is delivered; retire it so the next
  # weekly slot does not redo work already awaiting review. A review handoff
  # that failed leaves it queued.
  if (( ! STAGE_RUN && ! row_written && ! review_failed )) && [[ -n "$ticket_id" && "$committed" != "-" && "$committed" != "none" && "$ENGINE_STATUS" == "ok" ]]; then
    python3 "$MANIFEST_PY" mark-delivered "$MANIFEST" "$repo" "$ticket_id" "$BRANCH" >/dev/null \
      && note "ticket ${ticket_id} delivered on ${BRANCH}; retired from the queue"
  fi

  # The cursor advances on failure too: a poisoned entry must not stall the
  # whole fleet under cron. The log line is where failures surface.
  advance_past "$key"
  [[ "$lens" == "none" || "$ENGINE_STATUS" != "ok" ]] \
    || state_set "lens.${repo}.${task}" "$(( lens_index + 1 ))"

  local -a evidence_fields=()
  if [[ -n "$run_id" ]]; then
    evidence_fields=("run_id=$run_id" "report_sha256=$report_sha256")
    [[ -z "$PRODUCT_TASK" ]] || evidence_fields+=("product_task=$PRODUCT_TASK")
  fi
  log_run "$ENGINE_STATUS" "kind=${kind}" "repo=${repo}" "task=${task}" "tier=${tier}" \
          ${TRIAGE_COVERAGE:+"coverage=${TRIAGE_COVERAGE}"} "lens=${lens}" "engine=${engine}" "auth=${AUTH_MODE}" "branch=${BRANCH}" "quota=${remaining_at_start}:${QUOTA_SOURCE}" "quota_age=${QUOTA_AGE}" "budget=${BUDGET_LEFT}" \
          ${SCRUBBED:+"scrubbed=${SCRUBBED// /,}"} "commit=${committed}" "report=${report_rel}" "cost=${COST}" "turns=${TURNS}" \
          ${evidence_fields[@]+"${evidence_fields[@]}"} \
          ${ENGINE_DETAIL:+"detail=${ENGINE_DETAIL}"}
  [[ "$ENGINE_STATUS" == "ok" ]]
}

# Move the rotation past an entry, attempted or not. In plan mode the item is
# also marked so the plan can retire once every item has had its turn.
advance_past() {
  local key="$1"
  state_set "$(cursor_key)" "$key"
  if (( PLAN_MODE )); then
    kv_set "$PLAN_DONE_FILE" "$key" "$STARTED_AT"
    plan_queue_locked retire_completed_plan
  fi
}

# The manifest section an entry came from, as the validator names it, so a
# runtime refusal reads the same as the validation error it stands in for.
manifest_section() {
  case "$1" in
    personal)  printf 'repos\n' ;;
    community) printf 'community\n' ;;
    *)         printf '%s\n' "$1" ;;
  esac
}

# Which of the two an entry gets, by one rule: a PRECONDITION the operator
# can remediate stays retryable; a failure of the ATTEMPT itself advances.
#
# Unforced, both are the same thing -- the rotation must move past an entry
# it cannot run, or the whole fleet stalls behind it (PRP-001 §10). Forced,
# they differ: the operator named this entry, and advancing would move the
# cursor they did not ask to rotate and, in plan mode, mark the staged item
# done and archive the plan. They fix the flag, the pin or the credential,
# re-run, and it has to still be there.
#
# Failures of the attempt -- an unborn HEAD, a worktree that would not cut --
# stay on abort_entry even when forced: nothing about them is a precondition
# waiting on the operator, and a poisoned entry that never advances is the
# stall §10 exists to prevent.
abort_precondition() {
  local entry="$1" detail="$2"
  (( FORCED )) && refuse_entry "$entry" "$detail"
  abort_entry "$entry" "$detail"
}

# A forced entry refused on a precondition. Logged like any failure, with the
# cause in detail=, and then the fire ends -- leaving the cursor where it was
# and any staged plan item still pending, because the operator asked for THIS
# entry and will ask again once the condition is gone.
refuse_entry() {
  local entry="$1" detail="$2"
  log_run "error" "kind=$(jq -r '.kind' <<< "$entry")" "repo=$(jq -r '.repo' <<< "$entry")" \
          "task=$(jq -r '.task' <<< "$entry")" "detail=${detail}"
  exit 1
}

# An entry the runner cannot even start on. Logged as an error with the cause
# in detail=, then stepped over: the log line is the only place an unattended
# failure surfaces, and an entry that dies before the cursor moves would be
# re-selected every fire, wedging the slot on it.
abort_entry() {
  local entry="$1" detail="$2"
  log_run "error" "kind=$(jq -r '.kind' <<< "$entry")" "repo=$(jq -r '.repo' <<< "$entry")" \
          "task=$(jq -r '.task' <<< "$entry")" "detail=${detail}"
  advance_past "$(jq -r '.key' <<< "$entry")"
  exit 1
}

# --------------------------------------------------------------------------
# The review pipeline's transitions (PRP-004 s4.3). They run inside run_entry's
# dynamic scope and read its locals (report_rel, lens, base_ref, stage_head).
#
# Every way a ticket can fail here ends in `done`, Blocked, a report, no PR --
# except a provider 429 and a spent pool, which WAIT: the row is left as it was.
# --------------------------------------------------------------------------

# Record the ticket's row as `done`, retire a machine-written ticket, and drop the
# findings sidecar. $1 entry, $2 head the row should name. A row that will not
# write is said in detail= and never passed over silently.
stage_done() {
  local entry="$1" head="$2" repo ticket
  repo="$(jq -r '.repo' <<< "$entry")"; ticket="$(jq -r '.ticket_id' <<< "$entry")"
  stage_row_put "$repo" "$ticket" done "$BRANCH" "$(jq -r '.base' <<< "$entry")" \
      "$(jq -r '.build_report' <<< "$entry")" "$(jq -r '.build_engine' <<< "$entry")" "$head" \
    || ENGINE_DETAIL="${ENGINE_DETAIL:+${ENGINE_DETAIL}; }stage-row-failed:done"
  python3 "$MANIFEST_PY" mark-delivered "$MANIFEST" "$repo" "$ticket" "$BRANCH" >/dev/null || true
  stage_findings_clear "${repo}/${ticket}"
}

# A Blocked ticket before an engine ran (or without one): a runner-written report
# so the owner reads why, the row to done, one log line, and the fire ends. $1
# entry, $2 reason (runner-worded or a report.py message; never model text).
stage_block() {
  local entry="$1" reason
  reason="$(engine_detail_clean "$2")"
  if (( DRY_RUN )); then
    note "would block: key=$(jq -r '.key' <<< "$entry") ${reason}"
    exit 0
  fi
  REPORT="## Summary

**Blocked: ${reason}.** The ${STAGE} stage did not run to a verdict, so nothing advances: no pull request, and the branch \`${BRANCH}\` is kept for you."
  ENGINE_STATUS="error"; ENGINE_DETAIL="blocked: ${reason}"; COST="-"; TURNS="-"
  write_report "$report_rel" "$entry" "$engine" "none" "$base_ref" /dev/null ""
  stage_done "$entry" "$stage_head"
  advance_past "$(jq -r '.key' <<< "$entry")"
  log_run "error" "kind=$(jq -r '.kind' <<< "$entry")" "repo=$(jq -r '.repo' <<< "$entry")" \
          "task=$(jq -r '.task' <<< "$entry")" "tier=$(jq -r '.tier' <<< "$entry")" "engine=${engine}" \
          "branch=${BRANCH}" "commit=-" "report=${report_rel}" "detail=${ENGINE_DETAIL}"
  exit 1
}

# After the engine ran and the report is on disk: decide the transition. Sets
# ENGINE_STATUS/ENGINE_DETAIL for the fire's one log line. $1 entry, $2 report
# path (relative to MEUTE_ROOT), $3 what commit_worktree reported.
stage_conclude() {
  local entry="$1" rel="$2" committed="$3"
  local repo ticket key file="${MEUTE_ROOT}/$2" result="" why="" tip="" new_tip=""
  repo="$(jq -r '.repo' <<< "$entry")"; ticket="$(jq -r '.ticket_id' <<< "$entry")"
  key="${repo}/${ticket}"
  # The pool is spent, not the ticket: the hold was set above, the row stays.
  if (( RATE_LIMITED )); then
    ENGINE_DETAIL="${ENGINE_DETAIL:+${ENGINE_DETAIL}; }ticket ${ticket} stays at ${STAGE}"
    return 0
  fi
  # Blocked with a verdict-less or failed run: an engine that failed, or one that
  # said nothing a machine can read, is never read as approval.
  stage_conclude_block() {
    why="$(engine_detail_clean "$1")"
    stage_report_note "$rel" "Blocked" "$(printf 'Blocked: %s. No pull request; the branch `%s` is kept.' "$why" "$BRANCH")"
    stage_done "$entry" "$stage_head"
    ENGINE_STATUS="error"; ENGINE_DETAIL="blocked: ${why}${ENGINE_DETAIL:+; ${ENGINE_DETAIL}}"
    ENGINE_DETAIL="$(engine_detail_clean "$ENGINE_DETAIL")"
  }
  tip="$(git -C "$REPO_PATH" rev-parse --verify -q "refs/heads/${BRANCH}^{commit}" 2>/dev/null)" || tip=""
  case "$STAGE_KIND" in
    review)
      if [[ "$ENGINE_STATUS" != "ok" ]]; then
        stage_conclude_block "the ${STAGE} did not complete"; return 0
      fi
      if [[ "$tip" != "$stage_head" ]]; then
        stage_conclude_block "the branch moved during the ${STAGE}"; return 0
      fi
      local verdict_json verdict
      verdict_json="$(python3 "${MEUTE_ROOT}/lib/report.py" verdict "$file" 2>&1)" \
        || { stage_conclude_block "no verdict: ${verdict_json#meute/report: }"; return 0; }
      python3 "${MEUTE_ROOT}/lib/report.py" evidence "$file" "$ALLOWED_TOOLS" >/dev/null 2>"${RUN_TMP}/evidence-err" \
        || { stage_conclude_block "no test evidence: $(sed 's/^meute\/report: //' "${RUN_TMP}/evidence-err" | head -n 1)"; return 0; }
      verdict="$(jq -r '.verdict' <<< "$verdict_json")"
      case "$verdict" in
        approve)
          # push: false (the default) ends the ticket here: no push, no PR, no
          # token. push: true moves it to the publish stage at the SAME head the
          # reviewer judged; the publish stage asserts the branch is still there.
          if [[ "$(jq -r '.push // false' <<< "$entry")" == "true" ]]; then
            if ! stage_row_put "$repo" "$ticket" publish "$BRANCH" "$(jq -r '.base' <<< "$entry")" \
                   "$(jq -r '.build_report' <<< "$entry")" "$(jq -r '.build_engine' <<< "$entry")" "$stage_head"; then
              stage_conclude_block "approved, but the publish row could not be written"; return 0
            fi
            stage_findings_clear "$key"
            stage_report_note "$rel" "Outcome" "$(printf 'Verdict approve, with cited test evidence. The ticket moves to the publish stage, which opens a draft pull request for `%s` if the branch is still at the reviewed commit. Nothing merges.' "$BRANCH")"
            ENGINE_DETAIL="verdict=approve; ticket moves to publish"
          else
            stage_report_note "$rel" "Outcome" "$(printf 'Verdict approve, with cited test evidence. Ticket done; push is off for this repo, so no pull request was opened. The branch `%s` is yours to read.' "$BRANCH")"
            stage_done "$entry" "$stage_head"
            ENGINE_DETAIL="verdict=approve; ticket done (push is off for this repo), no PR"
          fi ;;
        changes)
          # The one place a ticket goes back to its builder, so the one place the
          # rounds are bounded: review opens the first, review-2 the second only
          # where the repo asks for it, review-3 none.
          local next=""
          case "$STAGE" in
            review)   next=resolve; stage_findings_clear "$key" ;;
            review-2) (( $(jq -r '.resolve_rounds // 1' <<< "$entry") < 2 )) || next=resolve-2 ;;
          esac
          if [[ -n "$next" ]]; then
            if { [[ "$next" == resolve-2 ]] && ! stage_findings_rotate "$key"; } \
               || ! stage_findings_save "$key" "$verdict_json" \
               || ! stage_row_put "$repo" "$ticket" "$next" "$BRANCH" "$(jq -r '.base' <<< "$entry")" \
                    "$(jq -r '.build_report' <<< "$entry")" "$(jq -r '.build_engine' <<< "$entry")" "$stage_head"; then
              stage_conclude_block "the review asked for changes but the ${next} row could not be written"; return 0
            fi
            ENGINE_DETAIL="verdict=changes; ticket moves to ${next}"
          else
            stage_report_note "$rel" "Blocked" "$(printf 'Verdict changes after the resolve. No pull request; the branch `%s` is kept.' "$BRANCH")"
            stage_done "$entry" "$stage_head"
            ENGINE_DETAIL="verdict=changes after resolve; blocked, no PR"
          fi ;;
        reject)
          stage_report_note "$rel" "Blocked" "$(printf 'Verdict reject. No pull request; the branch `%s` is kept.' "$BRANCH")"
          stage_done "$entry" "$stage_head"
          ENGINE_DETAIL="verdict=reject; blocked, no PR" ;;
      esac
      return 0 ;;
    resolve)
      local after=review-2
      [[ "$STAGE" == resolve ]] || after=review-3
      if [[ "$ENGINE_STATUS" != "ok" ]]; then
        stage_conclude_block "the resolve did not complete"; return 0
      fi
      # The resolve may add commits to the reviewed head and nothing else:
      # history the reviewer judged is never rewritten under it.
      new_tip="$tip"
      if [[ -z "$new_tip" || "$new_tip" == "$stage_head" ]]; then
        stage_conclude_block "the resolve changed nothing, so the findings stand"; return 0
      fi
      if ! git -C "$REPO_PATH" merge-base --is-ancestor "$stage_head" "$new_tip" 2>/dev/null; then
        stage_conclude_block "the resolve did not build on the reviewed commit"; return 0
      fi
      if ! stage_row_put "$repo" "$ticket" "$after" "$BRANCH" "$(jq -r '.base' <<< "$entry")" \
             "$(jq -r '.build_report' <<< "$entry")" "$(jq -r '.build_engine' <<< "$entry")" "$new_tip"; then
        stage_conclude_block "the resolve committed but the ${after} row could not be written"; return 0
      fi
      # Kept with the findings until the next review ends. Without it that review still runs.
      stage_answer_save "$key" "$file" || note "the resolve's answers were not kept for ${after}"
      ENGINE_DETAIL="resolved; ticket moves to ${after} at ${new_tip:0:12}" ;;
  esac
  return 0
}

# A worktree holds only what git tracks. Build plumbing that is gitignored by
# design -- Android's local.properties with its sdk.dir, a .env -- is absent,
# and a tier that has to run the build then fails on "SDK location not
# found" before it has done anything. Found live: the first tier-3 draft on
# an Android repo had to create local.properties by hand to get gradle to
# configure, and disclosed it under Blocked. Each repo names what to carry
# across; missing sources are skipped, never an error.
copy_worktree_files() {
  local entry="$1" rel source source_real repo_real part probe
  local -a parts
  repo_real="$(readlink -f -- "$REPO_PATH")" \
    || die "worktree files: cannot resolve repository path: ${REPO_PATH}"
  while IFS= read -r rel; do
    [[ -n "$rel" ]] || continue
    source="${REPO_PATH}/${rel}"
    [[ -f "$source" ]] || continue

    # `-f` follows symlinks. Refuse both a symlink file and a symlinked
    # directory component, so a manifest entry cannot smuggle host data into
    # an agent worktree. Every component is probed, the last one included.
    IFS=/ read -ra parts <<< "$rel"
    probe="$REPO_PATH"
    for part in "${parts[@]}"; do
      [[ -z "$part" || "$part" == "." ]] && continue
      probe+="/${part}"
      if [[ -L "$probe" ]]; then
        note "WARNING: skipped unsafe worktree file ${rel} (source traverses a symlink)"
        continue 2
      fi
    done
    source_real="$(readlink -f -- "$source")" || {
      note "WARNING: skipped unsafe worktree file ${rel} (source cannot be resolved)"
      continue
    }
    if [[ "$source_real" != "$repo_real/"* ]]; then
      note "WARNING: skipped unsafe worktree file ${rel} (source resolves outside the repository)"
      continue
    fi
    mkdir -p "${WORKTREE}/$(dirname "$rel")"
    cp -p -- "$source" "${WORKTREE}/${rel}"
    note "carried ${rel} into the worktree"
  done < <(jq -r '.worktree_files[]? // empty' <<< "$entry")
}

# The agent runs inside a worktree of the TARGET repo, so a path under MEUTE_ROOT
# is unreachable to it by construction. The policy that governs a contribution
# has to travel in the prompt, not as a filename.
etiquette_content() {
  local rel path; rel="$(jq -r '.etiquette' <<< "$1")"
  # Absolute, or relative to MEUTE_ROOT: what the validator's os.path.join reads.
  path="$rel"; [[ "$path" == /* ]] || path="${MEUTE_ROOT}/${path}"
  if [[ -z "$rel" || ! -f "$path" ]]; then
    printf '(no etiquette file — this project must not receive a contribution)\n'
    return 0
  fi
  cat -- "$path"
}

check_audit_claim_results() {
  audit_claim_ids="unverified"
  if [[ "$ENGINE_STATUS" != "ok" ]]; then
    audit_claim_detail="engine did not complete successfully"
  elif audit_claim_detail="$(printf '%s\n' "$REPORT" | python3 "${MEUTE_ROOT}/lib/audit_intent.py" check-output "$1" 2>&1)"; then
    audit_claim_ids="verified"
  else
    audit_claim_detail="$(engine_detail_clean "${audit_claim_detail:-claim result validation failed}")"
    ENGINE_STATUS="error"
    ENGINE_DETAIL="$audit_claim_detail"
  fi
}

model_label() {
  # Codex never consumes the Claude tier model. Keep arbitrary environment
  # values out of report front matter and describe the selection source.
  if [[ "$1" != codex ]]; then
    printf '%s' "$MODEL"
  elif [[ -n "${MEUTE_CODEX_MODEL:-}" ]]; then
    printf 'codex-override'
  else
    printf 'codex-default'
  fi
}

# The report is written by the runner, not the subprocess: reports/ lives in
# meute while the worktree lives in the target repo, and a read-only audit
# cannot write outside its checkout by construction.
write_report() {
  local rel="$1" entry="$2" engine="$3" lens="$4" base_ref="$5" err="$6" run_id="$7"
  local dest="${MEUTE_ROOT}/${rel}" output
  mkdir -p "$(dirname "$dest")"
  output="$dest"
  if [[ -n "$run_id" ]]; then
    output="$(mktemp "$(dirname "$dest")/.report.XXXXXX")"
  fi
  local write_rc=0
  {
    printf -- '---\n'
    printf 'repo: %s\n'    "$(jq -r '.repo' <<< "$entry")"
    printf 'task: %s\n'    "$(jq -r '.task' <<< "$entry")"
    printf 'tier: %s\n'    "$(jq -r '.tier' <<< "$entry")"
    printf 'lens: %s\n'    "$lens"
    printf 'slot: %s\n'    "$SLOT"
    printf 'engine: %s\n'  "$engine"
    printf 'model: %s\n'   "$(model_label "$engine")"
    printf 'auth: %s\n'    "$AUTH_MODE"
    printf 'branch: %s\n'  "$BRANCH"
    printf 'base: %s\n'    "${base_ref}@${BASE_SHA}"
    printf 'started: %s\n' "$STARTED_AT"
    printf 'status: %s\n'  "$ENGINE_STATUS"
    printf 'cost_usd: %s\n' "$COST"
    printf 'turns: %s\n'   "$TURNS"
    if [[ -n "$TRIAGE_COVERAGE" ]]; then
      printf 'collect: %s\ncoverage: %s\n' "$(jq -r '.collect' <<< "$entry")" "$TRIAGE_COVERAGE"
    fi
    if [[ -n "$audit_claim_ids" ]]; then
      printf 'audit_claim_ids: %s\n' "$audit_claim_ids"
      [[ -z "$audit_claim_digest" ]] || printf 'audit_claim_list_sha256: %s\n' "$audit_claim_digest"
      [[ -z "$audit_claim_detail" ]] || printf 'audit_claim_ids_detail: %s\n' "$audit_claim_detail"
    fi
    if [[ -n "$run_id" ]]; then
      printf 'run_id: %s\nreport_ref: %s\n' "$run_id" "$rel"
      [[ -z "$PRODUCT_TASK" ]] || printf 'product_task: %s\n' "$PRODUCT_TASK"
    fi
    printf -- '---\n\n'
    if [[ -n "$REPORT" ]]; then
      printf '%s\n' "$REPORT"
    else
      printf '# Run produced no report\n\n**Status:** %s — %s\n\n' "$ENGINE_STATUS" "${ENGINE_DETAIL:-no detail}"
      printf 'Last 40 lines of engine stderr:\n\n```\n%s\n```\n' "$(tail -n 40 "$err")"
    fi
    # What was actually read, in the runner's words rather than the model's.
    if [[ -n "$TRIAGE_COVERAGE" ]]; then
      printf '\n## Collection (recorded by the runner)\n\n'
      cat "${COLLECT_DIR}/coverage.md"
    fi
  } | python3 "${MEUTE_ROOT}/lib/redact.py" > "$output" || write_rc=$?
  if (( write_rc )); then
    [[ -z "$run_id" ]] || rm -f "$output"
    return "$write_rc"
  fi
  if [[ -n "$run_id" ]]; then
    # Install the completed, redacted inode without replacing a report or symlink.
    if ! ln -T "$output" "$dest"; then
      rm -f "$output"
      die "could not install native report without replacing an artifact"
    fi
    rm -f "$output"
  fi
}

# Commits whatever the write tier left in the worktree, onto the scratch branch
# only. Never touches the target repo's default branch, never pushes.
commit_worktree() {
  local repo="$1" task="$2" lens="$3"
  local porcelain
  porcelain="$(git -C "$WORKTREE" -c "core.excludesFile=${MEUTE_ROOT}/lib/artifacts.gitignore" status --porcelain)"
  [[ -n "$porcelain" ]] || { printf 'none\n'; return 0; }
  local ident=()
  if [[ -z "$(git -C "$WORKTREE" config user.email || true)" ]]; then
    ident=( -c "user.name=${MEUTE_GIT_NAME:-meute}" -c "user.email=${MEUTE_GIT_EMAIL:-meute@localhost}" )
  fi
  # Layer meute's artifact excludes under the repo's own .gitignore so a green
  # test run does not commit its own __pycache__ / node_modules to the branch.
  git -C "$WORKTREE" -c "core.excludesFile=${MEUTE_ROOT}/lib/artifacts.gitignore" add -A
  # A commit git refused -- the owner's pre-commit, say -- is the run's
  # failure; under $(...) set -e never sees it, and HEAD would still name
  # the base as if it were this run's commit.
  git -C "$WORKTREE" "${ident[@]}" commit -q -m "$(printf 'chore: %s (%s)\n\nUnattended meute run on %s.\nTask: %s%s\nReview before merging; nothing here has been pushed.' \
      "$task" "$repo" "$DATE" "$task" "$([[ "$lens" != "none" ]] && printf ' (lens: %s)' "$lens")")" \
    || { printf 'commit-failed\n'; return 3; }
  git -C "$WORKTREE" rev-parse --short HEAD
}

main "$@"
