#!/usr/bin/env bash
#
# Publish a finished tier-3 branch: push it, open a DRAFT pull request, take one
# snapshot of its checks and record the result. PRP-004 phase 5.
#
# Sourced, never run. Nothing calls it yet; the publish stage wires it in later.
# It is deterministic and runs no model.
#
#   publish_run <owner/name> <branch> <base> <title> <body-file> <prs-file>
#
# On success it prints the PR URL and "checks: <snapshot>" and writes one
# `<branch> <url> <snapshot>` row to <prs-file>. On ANY failure it returns
# nonzero and writes no row: a PR that was opened but could not be snapshotted
# has its URL on stderr so it is not lost, and is never recorded as healthy.
#
# Invariants (tests/test_publish.sh checks each against stub git and gh):
#   - the only `git push` in bin/ and lib/ is the one below, to the explicit
#     HTTPS URL of <owner/name> for <branch>, with hooks off: a hook in the tree
#     is agent-written code and would run with the publish credential;
#   - the PR is always a draft, and every gh call carries -R, because the clone's
#     origin is a local path;
#   - `gh pr checks` runs once, without --watch; the unit never waits on CI;
#   - this file never merges anything.
#
# Snapshot values: pending | pass | fail | none. `none` (no CI at all) is
# reported as "no CI - not mergeable", never as green.
#
# gh facts this relies on (measured, gh 2.46): `gh pr checks` has no --json
# there; stdout is one `name<TAB>status<TAB>elapsed<TAB>url` row per check with
# status pass|fail|pending|skipping|cancel; the exit status is 0 all passed, 1 a
# check failed, 8 pending; and a PR with ZERO checks prints nothing on stdout,
# "no checks reported on the '<branch>' branch" on stderr, and exits 1, the same
# status as a failing check. So the status alone cannot say `none`; the text does.

_publish_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=state.sh
source "$_publish_dir/state.sh"

_publish_err() { printf 'publish: %s\n' "$*" >&2; }

# stdin: stdout of `gh pr checks`; $1: its exit status; $2: its stderr.
# Prints the snapshot, or returns 1 when the output cannot be trusted.
publish_classify_checks() {
  local rc="$1" err="$2" rows status any_pending=0 any_fail=0 n=0
  rows="$(cat)"
  case "$rc" in 0|1|8) ;; *) return 1 ;; esac
  if [[ -z "$rows" ]]; then
    if [[ "$rc" == 1 && "$err" == *"no checks reported"* ]]; then
      echo none; return 0
    fi
    return 1
  fi
  while IFS=$'\t' read -r _ status _; do
    n=$((n + 1))
    case "$status" in
      pass|skipping) ;;
      fail|cancel) any_fail=1 ;;
      pending) any_pending=1 ;;
      *) return 1 ;;
    esac
  done <<<"$rows"
  (( n > 0 )) || return 1
  if (( any_fail )); then echo fail
  elif (( any_pending )); then echo pending
  else echo pass; fi
}

publish_run() {
  [[ "$#" == 6 ]] || { _publish_err "usage: publish_run repo branch base title body-file prs-file"; return 2; }
  local repo="$1" branch="$2" base="$3" title="$4" body="$5" prs="$6"
  local url n checks_out checks_err checks_rc snap errf

  [[ "$repo" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] \
    || { _publish_err "repo must be owner/name"; return 2; }
  [[ "$branch" =~ ^[A-Za-z0-9_][A-Za-z0-9_./-]*$ && "$branch" != *..* ]] \
    || { _publish_err "unsafe branch name"; return 2; }
  [[ "$base" =~ ^[A-Za-z0-9_][A-Za-z0-9_./-]*$ ]] \
    || { _publish_err "unsafe base branch name"; return 2; }
  [[ -f "$body" ]] || { _publish_err "body file missing"; return 2; }
  [[ -n "$title" && "$prs" != "" ]] || { _publish_err "title and prs-file required"; return 2; }

  git -c core.hooksPath=/dev/null push --no-verify \
      "https://github.com/${repo}.git" "$branch" >&2 \
    || { _publish_err "push failed"; return 1; }

  url="$(gh pr create -R "$repo" --draft --base "$base" --head "$branch" \
           --title "$title" --body-file "$body" | tail -n 1)" \
    || { _publish_err "pr create failed"; return 1; }
  [[ "$url" =~ ^https://github\.com/${repo//./\\.}/pull/([0-9]+)$ ]] \
    || { _publish_err "pr create returned no PR url"; return 1; }
  n="${BASH_REMATCH[1]}"

  errf="$(mktemp)" || return 1
  checks_out="$(gh pr checks -R "$repo" "$n" 2>"$errf")"; checks_rc=$?
  checks_err="$(cat "$errf")"; rm -f "$errf"
  if ! snap="$(printf '%s\n' "$checks_out" | publish_classify_checks "$checks_rc" "$checks_err")"; then
    _publish_err "could not read the checks of $url (status $checks_rc); PR left open, not recorded"
    return 1
  fi

  kv_set_row "$prs" "$branch" "$url" "$snap" \
    || { _publish_err "could not write $prs"; return 1; }
  printf '%s\n' "$url"
  if [[ "$snap" == none ]]; then
    printf 'checks: none - no CI - not mergeable\n'
  else
    printf 'checks: %s\n' "$snap"
  fi
}
