#!/usr/bin/env bash
#
# Publish a finished tier-3 branch: push it, open a DRAFT pull request, take one
# snapshot of its checks and record the result. PRP-004 phase 5.
#
# Sourced, never run. bin/run.sh calls it from the publish stage (lib/stage_run.sh);
# bin/meute sources it only for publish_classify_checks.
# It is deterministic and runs no model.
#
#   publish_run <clone-dir> <owner/name> <branch> <base> <title> <body-text> <prs-file>
#
# On success it prints the PR URL and "checks: <snapshot>" and writes one row
#   <owner/name, lower case>:<branch> TAB <url> TAB <snapshot> TAB <head sha>
# to <prs-file>. The key carries the repo because branch names are only unique
# inside one repo while the ledger is shared. On ANY failure it returns nonzero
# and writes no row: a PR that was opened but could not be snapshotted has its
# URL on stderr so it is not lost, and is never recorded as healthy.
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
#   - the push only ever CREATES the remote branch, or finds it already at the
#     very commit being published (a rerun). A remote branch of that name at any
#     other commit is refused, and --force-with-lease pins that expectation so
#     the server enforces it atomically: the lease value is "must not exist" or
#     our own commit, so it can never move or overwrite anybody's ref;
#   - a draft PR of our own (same repo, not a fork's; same base) already open
#     for the branch (a rerun after a failed snapshot) is reused, so its row
#     can still be recorded; a failed lookup is a failure;
#   - after the snapshot the PR is read back once: it must be open, a draft, and
#     its head must be the commit that was pushed, or nothing is recorded (the
#     snapshot would belong to somebody else's commit);
#   - branch and base must differ;
#   - the PR body is text, not a path: this file never opens a caller-named
#     file to publish it, so no symlink (in any path component) and no race can
#     make it publish a file of the publisher's. Whoever builds the body from
#     agent output owns reading it safely;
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
# 8 = a pending row and no fail row; cancel rows are counted apart from fails by
# gh, so they exit 0 alone and 8 with a pending row, and fail wins), have all
# four fields, and stderr must be empty whenever there are rows. A cancel row is
# reported as fail. `pass` needs at least one real pass row: all-skipped is none.
publish_classify_checks() {
  local rc="$1" err="$2" rows line status any_pending=0 any_fail=0 any_cancel=0 n_pass=0 n=0
  rows="$(cat)"
  case "$rc" in 0|1|8) ;; *) return 1 ;; esac
  if [[ -z "$rows" ]]; then
    # the whole of stderr must be that one sentence: an API error next to it is an error
    if [[ "$rc" == 1 && "$err" =~ ^no\ checks\ reported\ on\ the\ \'[^\'[:cntrl:]]+\'\ branch$ ]]; then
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
      pass) n_pass=$((n_pass + 1)) ;;
      skipping) ;;
      fail) any_fail=1 ;;
      cancel) any_cancel=1 ;;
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
    if (( any_cancel )); then echo fail; else echo pending; fi
  else
    [[ "$rc" == 0 ]] || return 1
    if (( any_cancel )); then echo fail
    elif (( n_pass > 0 )); then echo pass
    else echo none; fi
  fi
}

# Fetch refs/heads/<branch> of <clone> into a scratch bare repo and push it from
# there. Nothing of the clone's own git config is ever read by the push.
# Prints the pushed commit on stdout; everything git says goes to stderr.
_publish_push() {
  local clone="$1" repo="$2" branch="$3" scratch rc=0 cred
  cred="credential.helper=${PUBLISH_CREDENTIAL_HELPER-!gh auth git-credential}"
  # Every GIT_* variable of the caller is dropped, not a list of known ones:
  # GIT_COMMON_DIR, GIT_OBJECT_DIRECTORY, GIT_ALTERNATE_OBJECT_DIRECTORIES,
  # GIT_NAMESPACE, GIT_EXEC_PATH, GIT_SSH*, GIT_TRACE* (which can print the
  # credential) and the rest would all let the scratch repo read or leak
  # something it should not. Only the fixed ones below are set.
  local -a genv=() ; local v
  while IFS= read -r v; do genv+=(-u "$v"); done < <(compgen -e | grep -E '^(GIT_|SSH_ASKPASS$|GCM_)' || true)
  genv+=(GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0)
  scratch="$(mktemp -d)" || return 1
  (
    cd "$scratch" || exit 1
    url="https://github.com/${repo}.git" ref="refs/heads/${branch}"
    env "${genv[@]}" git init --bare -q . >&2 || exit 1
    env "${genv[@]}" git fetch -q --no-tags --no-recurse-submodules -- "$clone" "${ref}:${ref}" >&2 || exit 1
    sha="$(env "${genv[@]}" git rev-parse --verify -q "${ref}^{commit}")" || exit 1
    [[ "$sha" =~ ^[0-9a-f]{40,64}$ ]] || exit 1
    # What is on the remote under that name now? A failed lookup is a failure.
    remote="$(env "${genv[@]}" timeout -k 5 "${PUBLISH_NET_TIMEOUT:-120}" git -c credential.helper= -c "$cred" ls-remote "$url" "$ref")" || exit 1
    remote="$(awk -F'\t' -v r="$ref" '$2 == r { print $1 }' <<<"$remote")"
    case "$remote" in
      "")     lease="${ref}:" ;;         # must not exist: the push creates it
      "$sha") lease="${ref}:${sha}" ;;   # a rerun: already there, nothing moves
      *) _publish_err "remote branch $branch already exists at another commit; not touched"; exit 1 ;;
    esac
    env "${genv[@]}" timeout -k 5 "${PUBLISH_NET_TIMEOUT:-120}" git -c core.hooksPath=/dev/null -c push.followTags=false -c credential.helper= -c "$cred" push --no-verify \
        "--force-with-lease=${lease}" "$url" "${ref}:${ref}" >&2 || {
      prc=$?
      if (( prc == 124 || prc == 137 )); then
        _publish_err "push of $sha timed out; $branch may already be on the remote at that commit, a rerun resumes"
      else
        _publish_err "push of $sha failed (status $prc)"
      fi
      exit 1; }
    printf '%s\n' "$sha"
  ) || rc=$?
  rm -rf "$scratch"
  return "$rc"
}

# $1 repo, $2 PR number, $3 pushed commit, $4 branch, $5 base, $6 lower-case PR url.
# The PR must be open, a draft, not from a fork, headed by <branch> at <commit>,
# based on <base>, and be the PR at that url. One gh call; any failure is nonzero.
_publish_readback() {
  local got want lurl
  got="$(timeout -k 5 "${PUBLISH_NET_TIMEOUT:-120}" gh pr view -R "$1" "$2" --json headRefOid,headRefName,baseRefName,state,isDraft,isCrossRepository,url \
           --jq '"\(.headRefOid) \(.state) draft=\(.isDraft) fork=\(.isCrossRepository) head=\(.headRefName) base=\(.baseRefName) \(.url|ascii_downcase)"')" \
    || return 1
  want="$3 OPEN draft=true fork=false head=$4 base=$5 $6"
  [[ "$got" == "$want" ]] || { _publish_err "read-back mismatch (got: $got)"; return 1; }
}

_publish_run() {
  [[ "$#" == 7 ]] || { _publish_err "usage: publish_run clone-dir repo branch base title body-text prs-file"; return 2; }
  local clone="$1" repo="$2" branch="$3" base="$4" title="$5" body="$6" prs="$7"
  local out url bodycopy lurl lrepo n checks_out checks_err checks_rc snap errf sha
  # gh must talk to github.com and never prompt, whatever the caller exported
  local -x GH_HOST=github.com GH_PROMPT_DISABLED=1

  [[ -d "$clone" ]] || { _publish_err "clone dir missing"; return 2; }
  clone="$(cd "$clone" && pwd -P)" || { _publish_err "clone dir missing"; return 2; }
  [[ "$repo" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ && ! "${repo%%/*}" =~ ^[.]+$ && ! "${repo##*/}" =~ ^[.]+$ \
     && "${repo##*/}" != *.git ]] \
    || { _publish_err "repo must be owner/name"; return 2; }
  [[ "$branch" =~ ^[A-Za-z0-9_][A-Za-z0-9_./-]*$ && "$branch" != *..* && "$branch" != */ && "$branch" != *//* \
     && "$branch" != */.* && "$branch" != *.lock && "$branch" != *.lock/* ]] \
    || { _publish_err "unsafe branch name"; return 2; }
  [[ "$base" =~ ^[A-Za-z0-9_][A-Za-z0-9_./-]*$ ]] \
    || { _publish_err "unsafe base branch name"; return 2; }
  [[ "$branch" != "$base" ]] || { _publish_err "branch and base are the same"; return 2; }
  [[ -n "$body" && "${#body}" -le 60000 ]] || { _publish_err "body text empty or over 60000 characters"; return 2; }
  [[ -n "$title" && "$title" != *[[:cntrl:]]* && "$prs" != "" ]] || { _publish_err "one-line title and prs-file required"; return 2; }
  # An unreadable ledger must stop us before anything is published.
  if [[ -e "$prs" && ! ( -f "$prs" && -r "$prs" ) ]]; then
    _publish_err "prs file is not readable"; return 1
  fi
  lrepo="$(printf '%s' "$repo" | tr '[:upper:]' '[:lower:]')"

  sha="$(_publish_push "$clone" "$repo" "$branch")" \
    || { _publish_err "push failed"; return 1; }
  [[ "$sha" =~ ^[0-9a-f]{40,64}$ ]] || { _publish_err "push failed"; return 1; }
  # From here the branch exists on the remote. Every failure says so, so a pushed
  # branch with no row is never silent; a rerun picks it up.
  _pf() { _publish_err "$1"; _publish_err "branch $branch is pushed at $sha but not recorded; a rerun resumes"; return 1; }

  # Reuse only our own PR: same-repo head (not a fork's), a draft, and the
  # same base. A failed lookup is a failure, never "no PR".
  out="$(timeout -k 5 "${PUBLISH_NET_TIMEOUT:-120}" gh pr list -R "$repo" --state open --head "$branch" \
           --json url,isCrossRepository,isDraft,baseRefName \
           --jq "[.[] | select((.isCrossRepository|not) and .isDraft and .baseRefName == \"$base\")][0].url // empty")" \
    || { _pf "pr list failed"; return 1; }
  if [[ -z "$out" ]]; then
    bodycopy="$(mktemp)" || return 1
    printf '%s\n' "$body" > "$bodycopy" || { rm -f "$bodycopy"; return 1; }
    out="$(timeout -k 5 "${PUBLISH_NET_TIMEOUT:-120}" gh pr create -R "$repo" --draft --base "$base" --head "$branch" \
             --title "$title" --body-file "$bodycopy")" \
      || { rm -f "$bodycopy"; _pf "pr create failed"; return 1; }
    rm -f "$bodycopy"
  fi
  url="${out##*$'\n'}"
  lurl="$(printf '%s' "$url" | tr '[:upper:]' '[:lower:]')"
  [[ "$lurl" =~ ^https://github\.com/${lrepo//./\\.}/pull/([0-9]+)$ ]] \
    || { _pf "no PR url for $repo (got: $url)"; return 1; }
  n="${BASH_REMATCH[1]}"

  # The PR must be ours at our commit BEFORE its checks are read, and again after:
  # a head that is still our commit at both reads did not move in between, so the
  # snapshot belongs to the commit that is recorded.
  _publish_readback "$repo" "$n" "$sha" "$branch" "$base" "$lurl" \
    || { _pf "$url is not an open draft of ours at $sha (before the checks); not recorded"; return 1; }

  errf="$(mktemp)" || { _pf "could not read the checks of $url; PR left open, not recorded"; return 1; }
  if checks_out="$(timeout -k 5 "${PUBLISH_NET_TIMEOUT:-120}" gh pr checks -R "$repo" "$n" 2>"$errf")"; then checks_rc=0; else checks_rc=$?; fi
  checks_err="$(cat "$errf")"; rm -f "$errf"
  if ! snap="$(printf '%s\n' "$checks_out" | publish_classify_checks "$checks_rc" "$checks_err")"; then
    _pf "could not read the checks of $url (status $checks_rc); PR left open, not recorded"
    return 1
  fi

  _publish_readback "$repo" "$n" "$sha" "$branch" "$base" "$lurl" \
    || { _pf "$url is not an open draft of ours at $sha (after the checks); not recorded"; return 1; }

  kv_set_row "$prs" "${lrepo}:${branch}" "$url" "$snap" "$sha" \
    || { _pf "could not write $prs; PR $url is open"; return 1; }
  printf '%s\n' "$url"
  if [[ "$snap" == none ]]; then
    printf 'checks: none - no CI - not mergeable (no checks reported yet)\n'
  else
    printf 'checks: %s\n' "$snap"
  fi
}

# One publish at a time per ledger: the PR lookup and the create are not atomic
# on GitHub, so two concurrent runs could open two PRs. A busy lock fails closed.
publish_run() {
  local rc lock fd
  [[ "$#" == 7 && -n "$7" ]] || { _publish_run "$@"; return; }
  lock="$7.publish.lock"
  mkdir -p "$(dirname "$7")" && exec {fd}>>"$lock" || { _publish_err "could not open the publish lock"; return 1; }
  flock -n "$fd" || { exec {fd}>&-; _publish_err "another publish is running; nothing done"; return 1; }
  _publish_run "$@"; rc=$?
  exec {fd}>&-
  return "$rc"
}
