#!/usr/bin/env bash
#
# Publish a finished tier-3 branch: push it, open a DRAFT pull request, take one
# snapshot of its checks and record the result. PRP-004 phase 5.
#
# Sourced, never run. Nothing calls it yet; the publish stage wires it in later.
# It is deterministic and runs no model.
#
#   publish_run <clone-dir> <owner/name> <branch> <base> <title> <body-file> <prs-file>
#
# On success it prints the PR URL and "checks: <snapshot>" and writes one
# `<branch> <url> <snapshot>` row to <prs-file>. On ANY failure it returns
# nonzero and writes no row: a PR that was opened but could not be snapshotted
# has its URL on stderr so it is not lost, and is never recorded as healthy.
#
# Invariants (tests/test_publish.sh checks each against stub git and gh):
#   - the only `git push` in bin/ and lib/ is the one below, to the explicit
#     HTTPS URL of <owner/name> for the explicit ref refs/heads/<branch>, with
#     hooks off: a hook in the tree is agent-written code and would run with the
#     publish credential;
#   - the push never runs from the agent-built clone. Its .git/config is agent
#     writable and could name a credential helper, an insteadOf rewrite, a
#     proxy or an include. So the branch is fetched (refs/heads/<branch> only,
#     no tags) into a scratch bare repo and pushed from there, with the system
#     and global git config off, GIT_CONFIG_COUNT/PARAMETERS removed, and a
#     fixed credential helper (PUBLISH_CREDENTIAL_HELPER, default
#     `!gh auth git-credential`);
#   - a PR already open for the branch (a rerun after a failed snapshot) is
#     reused, so its row can still be recorded;
#   - the PR is always a draft, and every gh call carries -R, because the clone's
#     origin is a local path;
#   - `gh pr checks` runs once, without --watch; the unit never waits on CI;
#   - this file never merges anything.
#
# Snapshot values: pending | pass | fail | none. `none` (no CI at all) is
# reported as "no CI - not mergeable", never as green. The snapshot is taken
# right after the PR is opened, before Actions has registered its runs, so
# `none` can also mean "no checks reported YET"; it fails safe (never green),
# and whoever shows it later should refresh it.
#
# gh facts this relies on (measured, gh 2.46): `gh pr checks` has no --json
# there; stdout is one `name<TAB>status<TAB>elapsed<TAB>url` row per check with
# status pass|fail|pending|skipping|cancel; the exit status is 0 all passed, 1 a
# check failed, 8 pending (fail wins over pending); and a PR with ZERO checks prints nothing on stdout,
# "no checks reported on the '<branch>' branch" on stderr, and exits 1, the same
# status as a failing check. So the status alone cannot say `none`; the text does.

_publish_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=state.sh
source "$_publish_dir/state.sh"

_publish_err() { printf 'publish: %s\n' "$*" >&2; }

# stdin: stdout of `gh pr checks`; $1: its exit status; $2: its stderr.
# Prints the snapshot, or returns 1 when the output cannot be trusted: the rows
# must agree with the exit status (0 = no fail/pending row, 1 = a fail row,
# 8 = a pending row and no fail row), have all four fields, and stderr must be
# empty whenever there are rows.
publish_classify_checks() {
  local rc="$1" err="$2" rows line status any_pending=0 any_fail=0 n=0
  rows="$(cat)"
  case "$rc" in 0|1|8) ;; *) return 1 ;; esac
  if [[ -z "$rows" ]]; then
    if [[ "$rc" == 1 && "$err" == *"no checks reported"* ]]; then
      echo none; return 0
    fi
    return 1
  fi
  [[ -z "$err" ]] || return 1
  while IFS= read -r line; do
    [[ "$line" == *$'\t'*$'\t'*$'\t'* ]] || return 1
    status="$(printf '%s' "$line" | cut -f2)"
    n=$((n + 1))
    case "$status" in
      pass|skipping) ;;
      fail|cancel) any_fail=1 ;;
      pending) any_pending=1 ;;
      *) return 1 ;;
    esac
  done <<<"$rows"
  (( n > 0 )) || return 1
  if (( any_fail )); then
    [[ "$rc" == 1 ]] || return 1
    echo fail
  elif (( any_pending )); then
    [[ "$rc" == 8 ]] || return 1
    echo pending
  else
    [[ "$rc" == 0 ]] || return 1
    echo pass
  fi
}

# Fetch refs/heads/<branch> of <clone> into a scratch bare repo and push it from
# there. Nothing of the clone's own git config is ever read by the push.
_publish_push() {
  local clone="$1" repo="$2" branch="$3" scratch rc=0 cred
  cred="credential.helper=${PUBLISH_CREDENTIAL_HELPER-!gh auth git-credential}"
  local -a genv=(-u GIT_CONFIG_COUNT -u GIT_CONFIG_PARAMETERS -u GIT_DIR -u GIT_WORK_TREE
                 -u GIT_INDEX_FILE -u GIT_ASKPASS -u SSH_ASKPASS
                 GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0)
  scratch="$(mktemp -d)" || return 1
  (
    cd "$scratch" || exit 1
    env "${genv[@]}" git init --bare -q . >&2 || exit 1
    env "${genv[@]}" git fetch -q --no-tags --no-recurse-submodules -- "$clone" \
        "refs/heads/${branch}:refs/heads/${branch}" >&2 || exit 1
    env "${genv[@]}" git -c core.hooksPath=/dev/null -c push.followTags=false -c credential.helper= -c "$cred" push --no-verify \
        "https://github.com/${repo}.git" "refs/heads/${branch}:refs/heads/${branch}" >&2
  ) || rc=$?
  rm -rf "$scratch"
  return "$rc"
}

publish_run() {
  [[ "$#" == 7 ]] || { _publish_err "usage: publish_run clone-dir repo branch base title body-file prs-file"; return 2; }
  local clone="$1" repo="$2" branch="$3" base="$4" title="$5" body="$6" prs="$7"
  local out url lurl lrepo n checks_out checks_err checks_rc snap errf

  [[ -d "$clone" ]] || { _publish_err "clone dir missing"; return 2; }
  [[ "$repo" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] \
    || { _publish_err "repo must be owner/name"; return 2; }
  [[ "$branch" =~ ^[A-Za-z0-9_][A-Za-z0-9_./-]*$ && "$branch" != *..* ]] \
    || { _publish_err "unsafe branch name"; return 2; }
  [[ "$base" =~ ^[A-Za-z0-9_][A-Za-z0-9_./-]*$ ]] \
    || { _publish_err "unsafe base branch name"; return 2; }
  [[ -f "$body" ]] || { _publish_err "body file missing"; return 2; }
  [[ -n "$title" && "$prs" != "" ]] || { _publish_err "title and prs-file required"; return 2; }
  # An unreadable ledger must stop us before anything is published.
  if [[ -e "$prs" && ! ( -f "$prs" && -r "$prs" ) ]]; then
    _publish_err "prs file is not readable"; return 1
  fi

  _publish_push "$clone" "$repo" "$branch" \
    || { _publish_err "push failed"; return 1; }

  out="$(gh pr list -R "$repo" --state open --head "$branch" --json url --jq '.[0].url // empty' 2>/dev/null)" || out=""
  if [[ -z "$out" ]]; then
    out="$(gh pr create -R "$repo" --draft --base "$base" --head "$branch" \
             --title "$title" --body-file "$body")" \
      || { _publish_err "pr create failed"; return 1; }
  fi
  url="${out##*$'\n'}"
  lurl="$(printf '%s' "$url" | tr '[:upper:]' '[:lower:]')"
  lrepo="$(printf '%s' "$repo" | tr '[:upper:]' '[:lower:]')"
  [[ "$lurl" =~ ^https://github\.com/${lrepo//./\\.}/pull/([0-9]+)$ ]] \
    || { _publish_err "no PR url for $repo (got: $url)"; return 1; }
  n="${BASH_REMATCH[1]}"

  errf="$(mktemp)" || { _publish_err "could not read the checks of $url; PR left open, not recorded"; return 1; }
  if checks_out="$(gh pr checks -R "$repo" "$n" 2>"$errf")"; then checks_rc=0; else checks_rc=$?; fi
  checks_err="$(cat "$errf")"; rm -f "$errf"
  if ! snap="$(printf '%s\n' "$checks_out" | publish_classify_checks "$checks_rc" "$checks_err")"; then
    _publish_err "could not read the checks of $url (status $checks_rc); PR left open, not recorded"
    return 1
  fi

  kv_set_row "$prs" "$branch" "$url" "$snap" \
    || { _publish_err "could not write $prs; PR $url is open"; return 1; }
  printf '%s\n' "$url"
  if [[ "$snap" == none ]]; then
    printf 'checks: none - no CI - not mergeable (no checks reported yet)\n'
  else
    printf 'checks: %s\n' "$snap"
  fi
}
