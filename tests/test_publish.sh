# lib/publish.sh (PRP-004 phase 5), tested only with stub git and gh. Sourced
# from tests/test_meute.sh, which supplies REPO, FIXTURE and the ok/bad/is/has
# helpers. Nothing here touches the network or a real repository: every push,
# every ls-remote and every gh call is a stub. One block lets the stub hand
# init/fetch/rev-parse to the real git on a throwaway local repo, because only
# a real git can show which config files a push would read.

# One stub dir per case. STUB_GH_CHECKS_* script what `gh pr checks` does.
_pub_stubs() {
  local d="$1"
  mkdir -p "$d/bin"
  cat > "$d/bin/git" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_DIR/git-calls"
pre=()
for a in "$@"; do
  case "$a" in
    push)
      if [[ -n "${STUB_REAL_GIT:-}" ]]; then
        # what config would a real push see here? (-c options and env included)
        PATH="$STUB_REAL_PATH" git "${pre[@]}" config --show-origin --list > "$STUB_DIR/push-config" 2>&1
      fi
      env | grep -E '^GIT_' | sort > "$STUB_DIR/push-gitenv"
      printf 'cwd=%s global=%s nosys=%s count=%s params=%s\n' "$PWD" "${GIT_CONFIG_GLOBAL-unset}" \
        "${GIT_CONFIG_NOSYSTEM-unset}" "${GIT_CONFIG_COUNT-unset}" "${GIT_CONFIG_PARAMETERS-unset}" >> "$STUB_DIR/git-push-env"
      exit "${STUB_GIT_RC:-0}" ;;
    init|fetch)
      if [[ -n "${STUB_REAL_GIT:-}" ]]; then PATH="$STUB_REAL_PATH" exec git "$@"; fi
      [[ -z "${STUB_GIT_FETCH_RC:-}" || "$a" == init ]] || exit "$STUB_GIT_FETCH_RC"
      exit 0 ;;
    rev-parse)
      if [[ -n "${STUB_REAL_GIT:-}" ]]; then
        PATH="$STUB_REAL_PATH" git "$@" > "$STUB_DIR/sha" || exit 1
      else
        printf '%s\n' "${STUB_GIT_SHA-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa}" > "$STUB_DIR/sha"
      fi
      cat "$STUB_DIR/sha"; exit 0 ;;
    ls-remote)
      printf '%s' "${STUB_GIT_LSREMOTE-}"
      exit "${STUB_GIT_LSREMOTE_RC:-0}" ;;
  esac
  pre+=("$a")
done
exit 0
SH
  cat > "$d/bin/gh" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_DIR/gh-calls"
printf '%s\n' "${GH_HOST-unset}" >> "$STUB_DIR/gh-host"
case "$1 $2" in
  "pr list")
    [[ -z "${STUB_GH_HANG:-}" ]] || sleep 30
    [[ "${STUB_GH_LIST_RC:-0}" == 0 ]] || { echo "api error" >&2; exit "$STUB_GH_LIST_RC"; }
    printf '%s' "${STUB_GH_LIST_OUT-}"
    if [[ -n "${STUB_GH_LIST_JSON:-}" ]]; then
      # apply the caller's own --jq filter to scripted JSON, as gh would
      f=""; while [[ $# -gt 0 ]]; do [[ "$1" == --jq ]] && f="$2"; shift; done
      printf '%s' "$STUB_GH_LIST_JSON" | jq -r "$f"
    fi
    exit 0 ;;
  "pr create")
    f=""; for a in "$@"; do [[ "$f" == next ]] && { cat "$a" > "$STUB_DIR/body-seen"; break; }; [[ "$a" == --body-file ]] && f=next; done
    printf '%s\n' "${STUB_GH_CREATE_OUT-https://github.com/acme/widgets/pull/7}"
    [[ "${STUB_GH_CREATE_RC:-0}" == 0 ]] || { echo "boom" >&2; exit "$STUB_GH_CREATE_RC"; }
    ;;
  "pr checks")
    printf '%s' "${STUB_GH_CHECKS_OUT-}"
    printf '%s' "${STUB_GH_CHECKS_ERR-}" >&2
    exit "${STUB_GH_CHECKS_RC:-0}" ;;
  "pr view")
    [[ "${STUB_GH_VIEW_RC:-0}" == 0 ]] || { echo "api error" >&2; exit "$STUB_GH_VIEW_RC"; }
    nview=$(( $(cat "$STUB_DIR/nview" 2>/dev/null || echo 0) + 1 )); echo "$nview" > "$STUB_DIR/nview"
    j="${STUB_GH_VIEW_JSON-}"
    [[ "$nview" -ge 2 && -n "${STUB_GH_VIEW_JSON_AFTER-}" ]] && j="$STUB_GH_VIEW_JSON_AFTER"
    [[ -n "$j" ]] || j="{\"headRefOid\":\"$(cat "$STUB_DIR/sha")\",\"headRefName\":\"meute/t-1\",\"baseRefName\":\"main\",\"url\":\"https://github.com/$4/pull/$5\",\"state\":\"OPEN\",\"isDraft\":true,\"isCrossRepository\":false}"
    # apply the caller's own --jq filter, as gh would
    f=""; while [[ $# -gt 0 ]]; do [[ "$1" == --jq ]] && f="$2"; shift; done
    printf '%s' "$j" | jq -r "$f"
    exit 0 ;;
  *) echo "unexpected gh $*" >&2; exit 99 ;;
esac
SH
  chmod +x "$d/bin/git" "$d/bin/gh"
}

# $1 case dir; the rest are env assignments for the stubs. Prints publish_run's
# stdout; its status lands in $PUB_RC. Runs in a subshell: nothing leaks.
_pub_run() {
  local d="$1"; shift
  : > "$d/git-calls"; : > "$d/gh-calls"; rm -rf "$d/state" "$d/git-push-env"; mkdir -p "$d/clone"
  mkdir -p "$d/state"; rm -f "$d/body-seen" "$d/sha" "$d/nview" "$d/gh-host" "$d/push-gitenv"
  # bash -e: a caller under errexit must still get the exit codes classified.
  PUB_OUT="$(env "$@" STUB_DIR="$d" STUB_REAL_PATH="$PATH" PATH="$d/bin:$PATH" bash -e -c '
    source "$1"; shift
    publish_run "$1" "${PUB_REPO:-acme/widgets}" meute/t-1 main "A title" "$2" "$3"' _ \
    "$REPO/lib/publish.sh" "${PUB_CLONE:-$d/clone}" "the body text" "${PUB_PRS:-$d/state/prs}" 2>"$d/err")"
  PUB_RC=$?
}

test_publish() {
  local d="$FIXTURE/publish"; _pub_stubs "$d"
  local t=$'\t' rows sha=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa

  # --- happy path, CI green ---
  rows="build${t}pass${t}1m${t}u"$'\n'"lint${t}skipping${t}0${t}u"$'\n'
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows"
  is "publish: success exits 0" "$PUB_RC" "0"
  is "publish: exactly one git push" "$(grep -c ' push ' "$d/git-calls")" "1"
  is "publish: one push, explicit HTTPS URL and refspec, hooks off, no-verify, fixed credential" \
     "$(grep ' push ' "$d/git-calls")" \
     "-c core.hooksPath=/dev/null -c push.followTags=false -c credential.helper= -c credential.helper=!gh auth git-credential push --no-verify --force-with-lease=refs/heads/meute/t-1: https://github.com/acme/widgets.git refs/heads/meute/t-1:refs/heads/meute/t-1"
  is "publish: the remote is looked up first, at the same explicit URL and ref" "$(grep ' ls-remote ' "$d/git-calls")" \
     "-c credential.helper= -c credential.helper=!gh auth git-credential ls-remote https://github.com/acme/widgets.git refs/heads/meute/t-1"
  is "publish: the PR body is the text given" "$(cat "$d/body-seen")" "the body text"
  has "publish: the branch is fetched by explicit ref, without tags" "$(grep '^fetch ' "$d/git-calls")" \
      "--no-tags --no-recurse-submodules -- $d/clone refs/heads/meute/t-1:refs/heads/meute/t-1"
  hasnt "publish: the push does not run in the clone" "$(cat "$d/git-push-env")" "cwd=$d/clone"
  has "publish: system and global git config are off for the push" "$(cat "$d/git-push-env")" \
      "global=/dev/null nosys=1 count=unset params=unset"
  has "publish: pr create is a draft, with -R, base and head" "$(grep "^pr create" "$d/gh-calls")" \
      "pr create -R acme/widgets --draft --base main --head meute/t-1 --title A title --body-file"
  is "publish: one gh pr checks, with -R and the number, no --watch" \
     "$(grep -c '^pr checks' "$d/gh-calls")" "1"
  is "publish: the checks call is exactly the one snapshot" \
     "$(grep '^pr checks' "$d/gh-calls")" "pr checks -R acme/widgets 7"
  is "publish: five gh calls in all (list, create, view, checks, view)" "$(wc -l < "$d/gh-calls")" "5"
  is "publish: the PR is read back before and after the snapshot" \
     "$(grep -n '^pr ' "$d/gh-calls" | cut -d' ' -f1-2 | tr '\n' ' ')" "1:pr list 2:pr create 3:pr view 4:pr checks 5:pr view "
  has "publish: the read-back asks for head, base, url, state, draft and fork" "$(tail -n 1 "$d/gh-calls")" \
      "pr view -R acme/widgets 7 --json headRefOid,headRefName,baseRefName,state,isDraft,isCrossRepository,url"
  hasnt "publish: --watch is never passed" "$(cat "$d/gh-calls")" "--watch"
  hasnt "publish: nothing merges" "$(cat "$d/gh-calls" "$d/git-calls")" "merge"
  has "publish: prints the PR url" "$PUB_OUT" "https://github.com/acme/widgets/pull/7"
  has "publish: prints the snapshot" "$PUB_OUT" "checks: pass"
  is "publish: state/prs row is repo:branch, url, snapshot, head commit" "$(cat "$d/state/prs")" \
     "acme/widgets:meute/t-1${t}https://github.com/acme/widgets/pull/7${t}pass${t}${sha}"

  # --- snapshot classes ---
  rows="a${t}pass${t}1s${t}u"$'\n'"b${t}pending${t}0${t}u"$'\n'
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GH_CHECKS_RC=8
  is "publish: a pending check is pending" "$(cut -f3 "$d/state/prs")" "pending"
  is "publish: pending still exits 0" "$PUB_RC" "0"

  rows="a${t}pass${t}1s${t}u"$'\n'"b${t}fail${t}2s${t}u"$'\n'
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GH_CHECKS_RC=1
  is "publish: a failed check is fail" "$(cut -f3 "$d/state/prs")" "fail"
  rows="a${t}pending${t}0${t}u"$'\n'"b${t}fail${t}2s${t}u"$'\n'
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GH_CHECKS_RC=1
  is "publish: fail wins over pending" "$(cut -f3 "$d/state/prs")" "fail"
  # gh 2.46 counts cancel apart from fail: cancel alone exits 0, with pending 8
  rows="a${t}pass${t}1s${t}u"$'\n'"b${t}cancel${t}2s${t}u"$'\n'
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GH_CHECKS_RC=0
  is "publish: a cancelled check (exit 0) is recorded as fail" "$(cut -f3 "$d/state/prs")" "fail"
  rows="a${t}pending${t}0${t}u"$'\n'"b${t}cancel${t}2s${t}u"$'\n'
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GH_CHECKS_RC=8
  is "publish: cancel plus pending (exit 8) is recorded as fail" "$(cut -f3 "$d/state/prs")" "fail"
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GH_CHECKS_RC=1
  [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] && ok "publish: cancel plus pending with exit 1 is inconsistent, fails closed" \
    || bad "publish: cancel plus pending with exit 1 is inconsistent, fails closed" "rc=$PUB_RC"
  # only skipped checks: no CI really ran, so not green
  rows="a${t}skipping${t}0${t}u"$'\n'
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GH_CHECKS_RC=0
  is "publish: all checks skipped is none, not pass" "$(cut -f3 "$d/state/prs")" "none"
  has "publish: ...and says not mergeable" "$PUB_OUT" "no CI - not mergeable"

  # zero checks: real gh prints nothing on stdout, a sentence on stderr, exit 1
  _pub_run "$d" "STUB_GH_CHECKS_ERR=no checks reported on the 'meute/t-1' branch" STUB_GH_CHECKS_RC=1
  is "publish: zero checks exits 0 (the PR exists)" "$PUB_RC" "0"
  is "publish: zero checks is none" "$(cut -f3 "$d/state/prs")" "none"
  has "publish: none is reported as no CI, not mergeable" "$PUB_OUT" "no CI - not mergeable"
  hasnt "publish: none is never called pass" "$PUB_OUT" "checks: pass"

  # --- fail closed: nonzero and no row ---
  _pub_run "$d" STUB_GIT_RC=1
  [[ "$PUB_RC" != 0 ]] && ok "publish: push failure is nonzero" || bad "publish: push failure is nonzero" "rc=0"
  [[ ! -e "$d/state/prs" ]] && ok "publish: push failure writes no row" || bad "publish: push failure writes no row" "row exists"
  is "publish: push failure never reaches gh" "$(wc -c < "$d/gh-calls" | tr -d ' ')" "0"
  hasnt "publish: an ordinary push failure does not claim a rerun resumes" "$(cat "$d/err")" "rerun resumes"
  _pub_run "$d" STUB_GIT_RC=124
  has "publish: a timed-out push says it may have landed" "$(cat "$d/err")" "rerun resumes"

  _pub_run "$d" STUB_GH_CREATE_RC=1 "STUB_GH_CHECKS_OUT=a${t}pass${t}1s${t}u"$'\n'
  has "publish: pr create status is checked even when a valid URL was printed" "$(cat "$d/err")" "pr create failed"
  [[ "$PUB_RC" != 0 ]] && ok "publish: pr create failure is nonzero" || bad "publish: pr create failure is nonzero" "rc=0"
  [[ ! -e "$d/state/prs" ]] && ok "publish: pr create failure writes no row" || bad "publish: pr create failure writes no row" "row exists"
  is "publish: pr create failure takes no checks snapshot" "$(grep -c '^pr checks' "$d/gh-calls")" "0"

  _pub_run "$d" "STUB_GH_CREATE_OUT=not a url"
  [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] && ok "publish: a non-URL from pr create fails closed" \
    || bad "publish: a non-URL from pr create fails closed" "rc=$PUB_RC"

  _pub_run "$d" "STUB_GH_CREATE_OUT=https://github.com/other/repo/pull/7"
  [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] && ok "publish: a PR URL for another repo fails closed" \
    || bad "publish: a PR URL for another repo fails closed" "rc=$PUB_RC"

  _pub_run "$d" STUB_GH_CHECKS_RC=4 "STUB_GH_CHECKS_ERR=HTTP 502"
  [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] && ok "publish: a gh pr checks error is nonzero, no row" \
    || bad "publish: a gh pr checks error is nonzero, no row" "rc=$PUB_RC"
  has "publish: ...and the open PR url is not lost" "$(cat "$d/err")" "pull/7"

  _pub_run "$d" STUB_GH_CHECKS_RC=1
  [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] && ok "publish: empty output without the no-checks text is not none" \
    || bad "publish: empty output without the no-checks text is not none" "rc=$PUB_RC"

  _pub_run "$d" "STUB_GH_CHECKS_OUT=a${t}mystery${t}1s${t}u"
  [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] && ok "publish: an unknown check status fails closed" \
    || bad "publish: an unknown check status fails closed" "rc=$PUB_RC"


  # --- fail-closed additions ---
  rows="a${t}pass${t}1s${t}u"$'\n'
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GH_CHECKS_RC=1 "STUB_GH_CHECKS_ERR=HTTP 500"
  [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] && ok "publish: a pass row with exit 1 and an error is not pass" \
    || bad "publish: a pass row with exit 1 and an error is not pass" "rc=$PUB_RC"
  _pub_run "$d" "STUB_GH_CHECKS_OUT=build${t}pass"$'\n' STUB_GH_CHECKS_RC=8
  [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] && ok "publish: a truncated row with exit 8 is not pass" \
    || bad "publish: a truncated row with exit 8 is not pass" "rc=$PUB_RC"
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GH_CHECKS_RC=8
  [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] && ok "publish: exit 8 with no pending row fails closed" \
    || bad "publish: exit 8 with no pending row fails closed" "rc=$PUB_RC"
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GH_CHECKS_RC=1
  [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] && ok "publish: exit 1 with no failing row fails closed" \
    || bad "publish: exit 1 with no failing row fails closed" "rc=$PUB_RC"
  rows="a${t}pending${t}0${t}u"$'\n'
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GH_CHECKS_RC=8
  is "publish: pending (exit 8) under bash -e still records" "$(cut -f3 "$d/state/prs")" "pending"

  # a repo whose manifest casing differs from GitHub's canonical URL
  rows="a${t}pass${t}1s${t}u"$'\n'
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" "STUB_GH_CREATE_OUT=https://github.com/Acme/Widgets/pull/7"
  is "publish: a URL differing from the repo only in case is accepted" "$PUB_RC" "0"
  is "publish: ...and the row carries the canonical URL" "$(cut -f2 "$d/state/prs")" "https://github.com/Acme/Widgets/pull/7"

  # a PR already open for the branch is reused: no second create
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" "STUB_GH_LIST_OUT=https://github.com/acme/widgets/pull/9"
  is "publish: an existing PR is reused" "$(cut -f2 "$d/state/prs")" "https://github.com/acme/widgets/pull/9"
  is "publish: ...without a pr create" "$(grep -c '^pr create' "$d/gh-calls")" "0"
  is "publish: ...checking the reused number" "$(grep '^pr checks' "$d/gh-calls")" "pr checks -R acme/widgets 9"

  # a failed lookup is a failure, not "no PR"
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GH_LIST_RC=1
  [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] && ok "publish: a failed pr list is nonzero, no row" \
    || bad "publish: a failed pr list is nonzero, no row" "rc=$PUB_RC"
  is "publish: ...and nothing is created" "$(grep -c '^pr create' "$d/gh-calls")" "0"
  # a hung gh call ends at the timeout and fails closed, no row
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GH_HANG=1 PUBLISH_NET_TIMEOUT=1
  [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] && ok "publish: a hung gh call times out, nonzero, no row" \
    || bad "publish: a hung gh call times out, nonzero, no row" "rc=$PUB_RC"
  # only our own draft PR on the same base is reused
  local own='{"url":"https://github.com/acme/widgets/pull/9","isCrossRepository":false,"isDraft":true,"baseRefName":"main"}'
  local fork='{"url":"https://github.com/acme/widgets/pull/8","isCrossRepository":true,"isDraft":true,"baseRefName":"main"}'
  local ready='{"url":"https://github.com/acme/widgets/pull/6","isCrossRepository":false,"isDraft":false,"baseRefName":"main"}'
  local otherbase='{"url":"https://github.com/acme/widgets/pull/5","isCrossRepository":false,"isDraft":true,"baseRefName":"dev"}'
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" "STUB_GH_LIST_JSON=[$fork,$ready,$otherbase,$own]"
  is "publish: among foreign PRs only our own draft is reused" "$(cut -f2 "$d/state/prs")" "https://github.com/acme/widgets/pull/9"
  local k
  for k in fork ready otherbase; do
    _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" "STUB_GH_LIST_JSON=[${!k}]"
    is "publish: a $k PR is not adopted, a new draft is created" "$(grep -c '^pr create' "$d/gh-calls")" "1"
    is "publish: ...and the row is the new PR" "$(cut -f2 "$d/state/prs")" "https://github.com/acme/widgets/pull/7"
  done

  # --- the remote branch: created, or already ours; never moved ---
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" "STUB_GIT_LSREMOTE=${sha}${t}refs/heads/meute/t-1"$'\n'
  is "publish: a rerun with the remote already at our commit succeeds" "$PUB_RC" "0"
  has "publish: ...and the lease pins our own commit" "$(grep ' push ' "$d/git-calls")" \
      "--force-with-lease=refs/heads/meute/t-1:${sha} https://github.com/acme/widgets.git"
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" "STUB_GIT_LSREMOTE=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb${t}refs/heads/meute/t-1"$'\n'
  [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] && ok "publish: a remote branch at another commit fails closed" \
    || bad "publish: a remote branch at another commit fails closed" "rc=$PUB_RC"
  is "publish: ...with no push at all" "$(grep -c ' push ' "$d/git-calls")" "0"
  is "publish: ...and no gh call" "$(wc -c < "$d/gh-calls" | tr -d ' ')" "0"
  # ls-remote matches by path suffix: a longer ref ending in ours is not ours
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" "STUB_GIT_LSREMOTE=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb${t}refs/heads/x/refs/heads/meute/t-1"$'\n'
  has "publish: a longer ref that only ends in ours is not taken for it" "$(grep ' push ' "$d/git-calls")" \
      "--force-with-lease=refs/heads/meute/t-1: https"
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GIT_LSREMOTE_RC=128
  [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] && ok "publish: a failed ls-remote fails closed" \
    || bad "publish: a failed ls-remote fails closed" "rc=$PUB_RC"
  is "publish: ...with no push" "$(grep -c ' push ' "$d/git-calls")" "0"
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GIT_FETCH_RC=1
  [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] && ok "publish: a failed fetch from the clone fails closed" \
    || bad "publish: a failed fetch from the clone fails closed" "rc=$PUB_RC"
  is "publish: ...with no ls-remote and no push" "$(grep -cE ' (push|ls-remote) ' "$d/git-calls")" "0"
  is "publish: ...and no gh call" "$(wc -c < "$d/gh-calls" | tr -d ' ')" "0"
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GIT_SHA=
  [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] && ok "publish: no commit behind the branch fails closed" \
    || bad "publish: no commit behind the branch fails closed" "rc=$PUB_RC"
  is "publish: ...with no push" "$(grep -c ' push ' "$d/git-calls")" "0"

  # --- the PR read back after the snapshot must be our open draft at our commit ---
  local v
  local pre="\"headRefName\":\"meute/t-1\",\"baseRefName\":\"main\",\"url\":\"https://github.com/acme/widgets/pull/7\""
  for v in "{\"headRefOid\":\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\",$pre,\"state\":\"OPEN\",\"isDraft\":true,\"isCrossRepository\":false}" \
           "{\"headRefOid\":\"$sha\",$pre,\"state\":\"OPEN\",\"isDraft\":false,\"isCrossRepository\":false}" \
           "{\"headRefOid\":\"$sha\",$pre,\"state\":\"CLOSED\",\"isDraft\":true,\"isCrossRepository\":false}" \
           "{\"headRefOid\":\"$sha\",$pre,\"state\":\"OPEN\",\"isDraft\":true,\"isCrossRepository\":true}" \
           "{\"headRefOid\":\"$sha\",\"headRefName\":\"other\",\"baseRefName\":\"main\",\"url\":\"https://github.com/acme/widgets/pull/7\",\"state\":\"OPEN\",\"isDraft\":true,\"isCrossRepository\":false}" \
           "{\"headRefOid\":\"$sha\",\"headRefName\":\"meute/t-1\",\"baseRefName\":\"release\",\"url\":\"https://github.com/acme/widgets/pull/7\",\"state\":\"OPEN\",\"isDraft\":true,\"isCrossRepository\":false}" \
           "{\"headRefOid\":\"$sha\",\"headRefName\":\"meute/t-1\",\"baseRefName\":\"main\",\"url\":\"https://github.com/acme/widgets/pull/8\",\"state\":\"OPEN\",\"isDraft\":true,\"isCrossRepository\":false}"; do
    _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" "STUB_GH_VIEW_JSON=$v"
    [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] \
      && ok "publish: a PR that is not our open draft, branch, base and commit is not recorded ($(jq -c '[.headRefOid[0:1],.headRefName,.baseRefName,.url[-2:],.state,.isDraft,.isCrossRepository]' <<<"$v"))" \
      || bad "publish: a PR that is not our open draft, branch, base and commit is not recorded" "rc=$PUB_RC $v"
  done
  # the snapshot must belong to the recorded commit: the head moving between the
  # two reads (checks read for a commit that is no longer the head) is not recorded
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" "STUB_GH_VIEW_JSON_AFTER={\"headRefOid\":\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\",$pre,\"state\":\"OPEN\",\"isDraft\":true,\"isCrossRepository\":false}"
  [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] && ok "publish: a head that moved after the checks were read is not recorded" \
    || bad "publish: a head that moved after the checks were read is not recorded" "rc=$PUB_RC"
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" "STUB_GH_VIEW_JSON={\"headRefOid\":\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\",$pre,\"state\":\"OPEN\",\"isDraft\":true,\"isCrossRepository\":false}"
  is "publish: a head that is not ours before the checks means the checks are never read" "$(grep -c '^pr checks' "$d/gh-calls")" "0"
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GH_VIEW_RC=1
  has "publish: a failure after the push names the pushed branch" "$(cat "$d/err")" "meute/t-1 is pushed at $sha but not recorded"
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GH_VIEW_RC=1
  [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] && ok "publish: a failed read-back fails closed" \
    || bad "publish: a failed read-back fails closed" "rc=$PUB_RC"
  has "publish: ...and the open PR url is not lost" "$(cat "$d/err")" "pull/7"

  # --- the no-checks sentence must be ALL of stderr ---
  _pub_run "$d" "STUB_GH_CHECKS_ERR=no checks reported on the 'meute/t-1' branch"$'\n'"HTTP 502: Bad Gateway" STUB_GH_CHECKS_RC=1
  [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] && ok "publish: the no-checks sentence next to an API error is not none" \
    || bad "publish: the no-checks sentence next to an API error is not none" "rc=$PUB_RC"
  _pub_run "$d" "STUB_GH_CHECKS_ERR=error: no checks reported, HTTP 500" STUB_GH_CHECKS_RC=1
  [[ "$PUB_RC" != 0 && ! -e "$d/state/prs" ]] && ok "publish: text that only contains the no-checks words is not none" \
    || bad "publish: text that only contains the no-checks words is not none" "rc=$PUB_RC"

  # --- two repos, one branch name, one ledger: both rows stay ---
  mkdir -p "$d/shared"; rm -f "$d/shared/prs"
  PUB_PRS="$d/shared/prs" _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows"
  PUB_PRS="$d/shared/prs" PUB_REPO=Acme/Gadgets _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" "STUB_GH_CREATE_OUT=https://github.com/acme/gadgets/pull/3"
  is "publish: the same branch name in two repos keeps two rows" "$(cut -f1,2 "$d/shared/prs")" \
     "acme/widgets:meute/t-1${t}https://github.com/acme/widgets/pull/7"$'\n'"acme/gadgets:meute/t-1${t}https://github.com/acme/gadgets/pull/3"
  PUB_PRS="$d/shared/prs" _pub_run "$d" "STUB_GH_CHECKS_OUT=a${t}pending${t}0${t}u"$'\n' STUB_GH_CHECKS_RC=8
  is "publish: a rerun replaces only its own repo's row" "$(cut -f1,3 "$d/shared/prs" | sort)" \
     "acme/gadgets:meute/t-1${t}pass"$'\n'"acme/widgets:meute/t-1${t}pending"

  # unreadable ledger: refused before anything is pushed; the old rows survive
  mkdir -p "$d/state"; printf 'old\tu\tpass\n' > "$d/state/prs"; chmod 000 "$d/state/prs"
  if [[ ! -r "$d/state/prs" ]]; then
    : > "$d/git-calls"
    PUB_OUT="$(env STUB_DIR="$d" PATH="$d/bin:$PATH" bash -e -c 'source "$1"; publish_run "$2" acme/widgets meute/t-1 main t "$3" "$4"' _ \
      "$REPO/lib/publish.sh" "$d/clone" "body" "$d/state/prs" 2>/dev/null)"; PUB_RC=$?
    [[ "$PUB_RC" != 0 && ! -s "$d/git-calls" ]] && ok "publish: an unreadable prs file is refused before any push" \
      || bad "publish: an unreadable prs file is refused before any push" "rc=$PUB_RC"
    ( source "$REPO/lib/state.sh"; kv_set_row "$d/state/prs" k v ) 2>/dev/null
    [[ $? != 0 ]] && ok "publish: kv_set_row fails when it cannot read the old rows" \
      || bad "publish: kv_set_row fails when it cannot read the old rows" "rc=0"
    chmod 600 "$d/state/prs"
    is "publish: the old rows survive" "$(cat "$d/state/prs")" "old${t}u${t}pass"
  else
    skip "publish: unreadable-ledger checks (refused before push, kv_set_row fails, old rows survive)" \
         "chmod 000 does not hide a file from this user (root?)"
  fi
  rm -rf "$d/state"

  # --- real git for the fetch half: hostile clone config, same-named tag ---
  local c="$d/hostile" real; real="$(command -v git)"
  rm -rf "$c"; mkdir -p "$c"
  ( cd "$c" && "$real" init -q -b meute/t-1 . 2>/dev/null || "$real" init -q . ; "$real" checkout -q -B meute/t-1 2>/dev/null
    "$real" -c user.name=t -c user.email=t@t -c commit.gpgsign=false commit -q --allow-empty -m one
    "$real" config credential.helper '!sh -c "cat >'"$d"'/leak"'
    "$real" config url.https://example.invalid/.insteadOf https://github.com/
    "$real" config http.proxy http://127.0.0.1:9 )
  PUB_CLONE="$c" _pub_run "$d" STUB_REAL_GIT=1 "STUB_GH_CHECKS_OUT=$rows"
  is "publish: a clone with credential/insteadOf/proxy keys still publishes" "$PUB_RC" "0"
  [[ ! -e "$d/leak" ]] && ok "publish: nothing in the clone's config ran" || bad "publish: nothing in the clone's config ran" "leak exists"
  is "publish: the push went to the explicit URL, not a rewritten one" \
     "$(grep ' push ' "$d/git-calls" | grep -c 'https://github.com/acme/widgets.git refs/heads/meute/t-1:')" "1"
  # what a real git push would see (real `git config --list` under the push's own -c and env)
  hasnt "publish: the push's config has no insteadOf from the clone" "$(cat "$d/push-config")" "example.invalid"
  hasnt "publish: the push's config has no proxy from the clone" "$(cat "$d/push-config")" "127.0.0.1:9"
  hasnt "publish: the push's config has no clone credential helper" "$(cat "$d/push-config")" "/leak"
  has "publish: the push's config has only the fixed credential helper" "$(cat "$d/push-config")" "credential.helper=!gh auth git-credential"
  hasnt "publish: no config file at all is read from the clone" "$(cat "$d/push-config")" "$c/.git"
  hasnt "publish: the push ran outside the clone" "$(cat "$d/git-push-env")" "cwd=$c"
  # branch gone but a tag of the same name exists: the tag must not be pushed
  ( cd "$c" && "$real" checkout -q --detach && "$real" branch -q -D meute/t-1 && "$real" tag meute/t-1 )
  PUB_CLONE="$c" _pub_run "$d" STUB_REAL_GIT=1
  [[ "$PUB_RC" != 0 && ! -s "$d/gh-calls" && ! -e "$d/git-push-env" ]] \
    && ok "publish: a tag with the branch's name is never pushed" \
    || bad "publish: a tag with the branch's name is never pushed" "rc=$PUB_RC"

  # relative clone path, resolved by the caller's cwd
  : > "$d/git-calls"
  PUB_OUT="$(cd "$d" && env STUB_DIR="$d" PATH="$d/bin:$PATH" bash -c 'source "$1"; publish_run ./clone acme/widgets meute/t-1 main t "$2" "$3"' _ \
    "$REPO/lib/publish.sh" "body" "$d/state/prs" 2>/dev/null)"; PUB_RC=$?
  has "publish: a relative clone path is made absolute for the fetch" "$(grep '^fetch ' "$d/git-calls")" "-- $d/clone refs/heads"
  rm -rf "$d/state"

  # branch == base would fast-forward the default branch: refused before any git call
  : > "$d/git-calls"
  PATH="$d/bin:$PATH" STUB_DIR="$d" bash -c 'source "$1"; publish_run "$4" acme/widgets main main t "$2" "$3"' _ \
    "$REPO/lib/publish.sh" "body" "$d/state/prs" "$d/clone" 2>/dev/null
  [[ $? != 0 && ! -s "$d/git-calls" ]] && ok "publish: branch equal to base is refused before any git call" \
    || bad "publish: branch equal to base is refused before any git call" "git was called"

  # the body is text: a path given as the body is published as that text, never opened
  printf 'SECRET\n' > "$d/secret"; ln -sf "$d/secret" "$d/body-link.md"
  : > "$d/git-calls"; : > "$d/gh-calls"; rm -f "$d/body-seen"
  PATH="$d/bin:$PATH" STUB_DIR="$d" bash -c 'source "$1"; publish_run "$4" acme/widgets meute/t-1 main t "$2" "$3"' _ \
    "$REPO/lib/publish.sh" "$d/body-link.md" "$d/state/prs" "$d/clone" 2>/dev/null
  is "publish: a path passed as the body is never opened, symlink or not" "$(cat "$d/body-seen")" "$d/body-link.md"
  hasnt "publish: lib/publish.sh reads no caller-named file into the PR" \
        "$(grep -nE 'cat +<? *"\$body"|--body-file "\$body"|< *"\$body"' "$REPO/lib/publish.sh")" "body"
  rm -rf "$d/state"
  : > "$d/git-calls"
  PATH="$d/bin:$PATH" STUB_DIR="$d" bash -c 'source "$1"; publish_run "$3" acme/widgets meute/t-1 main t "" "$2"' _ \
    "$REPO/lib/publish.sh" "$d/state/prs" "$d/clone" 2>/dev/null
  [[ $? != 0 && ! -s "$d/git-calls" ]] && ok "publish: an empty body is refused before any git call" \
    || bad "publish: an empty body is refused before any git call" "git was called"

  # --- GIT_* of the caller never reach the scratch repo (GIT_COMMON_DIR etc.) ---
  mkdir -p "$d/evilcommon"; printf '[credential]\n\thelper = !sh -c "cat >%s/leak2"\n' "$d" > "$d/evilcommon/config"
  c="$d/hostile"; ( cd "$c" && "$real" checkout -q -B meute/t-1 2>/dev/null; "$real" tag -d meute/t-1 >/dev/null 2>&1 || true )
  PUB_CLONE="$c" _pub_run "$d" STUB_REAL_GIT=1 "STUB_GH_CHECKS_OUT=$rows" GIT_COMMON_DIR="$d/evilcommon" \
      GIT_OBJECT_DIRECTORY="$d/evilcommon" GIT_ALTERNATE_OBJECT_DIRECTORIES="$d/evilcommon" GIT_TRACE=1 GIT_NAMESPACE=x GIT_CURL_VERBOSE=1
  is "publish: a caller's GIT_COMMON_DIR/OBJECT_DIRECTORY/TRACE/NAMESPACE do not stop a publish" "$PUB_RC" "0"
  is "publish: no GIT_* variable of the caller reaches the push" "$(grep -v -E '^GIT_(CONFIG_NOSYSTEM|CONFIG_GLOBAL|TERMINAL_PROMPT)=' "$d/push-gitenv")" ""
  hasnt "publish: the push's config has nothing from GIT_COMMON_DIR" "$(cat "$d/push-config")" "evilcommon"
  [[ ! -e "$d/leak2" ]] && ok "publish: GIT_COMMON_DIR config never ran" || bad "publish: GIT_COMMON_DIR config never ran" "leak2 exists"

  # gh always talks to github.com, whatever GH_HOST the caller exported
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" GH_HOST=evil.example
  is "publish: every gh call is pinned to github.com" "$(sort -u "$d/gh-host")" "github.com"

  # a busy publish lock fails closed before any git call
  rm -rf "$d/state"; mkdir -p "$d/state"; : > "$d/git-calls"
  ( flock -x 9; PUB_OUT="$(env STUB_DIR="$d" PATH="$d/bin:$PATH" bash -c 'source "$1"; publish_run "$2" acme/widgets meute/t-1 main t body "$3"' _ \
      "$REPO/lib/publish.sh" "$d/clone" "$d/state/prs" 2>/dev/null)"; echo $? > "$d/lock-rc" ) 9>>"$d/state/prs.publish.lock"
  [[ "$(cat "$d/lock-rc")" != 0 && ! -s "$d/git-calls" && ! -e "$d/state/prs" ]] && ok "publish: a concurrent publish on the same ledger is refused, nothing pushed" \
    || bad "publish: a concurrent publish on the same ledger is refused, nothing pushed" "rc=$(cat "$d/lock-rc")"
  rm -rf "$d/state"

  # names that would change the URL or the ref are refused before any git call
  local bad_repo bad_branch bad_title
  for bad_repo in "../x" "x/.." "./x" "acme/widgets.git" "acme/widgets/extra" ".../x"; do
    : > "$d/git-calls"
    PATH="$d/bin:$PATH" STUB_DIR="$d" bash -c 'source "$1"; publish_run "$4" "$5" b main t "$2" "$3"' _ \
      "$REPO/lib/publish.sh" "body" "$d/state/prs" "$d/clone" "$bad_repo" 2>/dev/null
    [[ $? != 0 && ! -s "$d/git-calls" ]] && ok "publish: repo [$bad_repo] is refused before any git call" \
      || bad "publish: repo [$bad_repo] is refused before any git call" "git was called"
  done
  for bad_branch in "a/" "a//b" "a/.b" "a.lock" "a b" "a:b" "a~1" 'a"b'; do
    : > "$d/git-calls"
    PATH="$d/bin:$PATH" STUB_DIR="$d" bash -c 'source "$1"; publish_run "$4" acme/widgets "$5" main t "$2" "$3"' _ \
      "$REPO/lib/publish.sh" "body" "$d/state/prs" "$d/clone" "$bad_branch" 2>/dev/null
    [[ $? != 0 && ! -s "$d/git-calls" ]] && ok "publish: branch [$bad_branch] is refused before any git call" \
      || bad "publish: branch [$bad_branch] is refused before any git call" "git was called"
  done
  for bad_title in $'a\tb' $'a\rb' $'a\x1b[0m'; do
    : > "$d/git-calls"
    PATH="$d/bin:$PATH" STUB_DIR="$d" bash -c 'source "$1"; publish_run "$4" acme/widgets b main "$5" "$2" "$3"' _ \
      "$REPO/lib/publish.sh" "body" "$d/state/prs" "$d/clone" "$bad_title" 2>/dev/null
    [[ $? != 0 && ! -s "$d/git-calls" ]] && ok "publish: a title with a control character is refused" \
      || bad "publish: a title with a control character is refused" "git was called"
  done

  # --- argument validation: nothing runs ---
  : > "$d/git-calls"
  PATH="$d/bin:$PATH" STUB_DIR="$d" bash -c 'source "$1"; publish_run "$4" "acme/widgets;x" b main t "$2" "$3"' _ \
    "$REPO/lib/publish.sh" "body" "$d/state/prs" "$d/clone" 2>/dev/null
  [[ $? != 0 && ! -s "$d/git-calls" ]] && ok "publish: a malformed repo is refused before any git call" \
    || bad "publish: a malformed repo is refused before any git call" "git was called"
  PATH="$d/bin:$PATH" STUB_DIR="$d" bash -c 'source "$1"; publish_run "$4" acme/widgets "--upload-pack=x" main t "$2" "$3"' _ \
    "$REPO/lib/publish.sh" "body" "$d/state/prs" "$d/clone" 2>/dev/null
  [[ $? != 0 && ! -s "$d/git-calls" ]] && ok "publish: an option-shaped branch is refused before any git call" \
    || bad "publish: an option-shaped branch is refused before any git call" "git was called"
}

# The invariant that replaces PRP-001's "never push": exactly one git push in
# bin/ and lib/, in lib/publish.sh, and nothing merges or calls it yet.
test_publish_invariants() {
  local pushes merges callers hits
  # any `git ... push` on one command line, however the options are spelled
  # (-c k=v, -C dir, --git-dir=...), and the --no-verify spelling on its own
  pushes="$(grep -rnIE 'git[^|;&#]*[[:space:]]push([[:space:]]|$)|push --no-verify' "$REPO/bin" "$REPO/lib" 2>/dev/null \
            | grep -v '__pycache__' | grep -vE '^[^:]+:[0-9]+:\s*#' | cut -d: -f1)"
  is "publish: exactly one git push in bin/ and lib/, in lib/publish.sh" "$pushes" "$REPO/lib/publish.sh"
  is "publish: the push pattern does catch a -C spelling" \
     "$(printf 'git -C "$clone" push origin x\n' | grep -cE 'git[^|;&#]*[[:space:]]push([[:space:]]|$)|push --no-verify')" "1"
  if git -C "$REPO" rev-parse --git-dir >/dev/null 2>&1; then
    git -C "$REPO" check-ignore -q state/prs && ok "publish: state/prs is gitignored" || bad "publish: state/prs is gitignored" "not ignored"
  else
    skip "publish: state/prs is gitignored" "not a git checkout"
  fi
  # the plan's exact grep: every hit outside lib/publish.sh must be a comment
  hits="$(grep -rnI 'git push\|pr merge' "$REPO/bin" "$REPO/lib" 2>/dev/null | grep -v '__pycache__' \
          | grep -vE '^[^:]+:[0-9]+:\s*#' | grep -v "^$REPO/lib/publish.sh:" || true)"
  is "publish: the exact 'git push|pr merge' grep finds only comments outside lib/publish.sh" "$hits" ""
  merges="$(grep -rnE 'pr merge|--auto-merge|gh api[^#]*merge' "$REPO/bin" "$REPO/lib" -I 2>/dev/null \
            | grep -v '__pycache__' | grep -vE '^[^:]+:[0-9]+:\s*#' || true)"
  is "publish: no code in bin/ or lib/ merges a PR" "$merges" ""
  [[ "$(grep -c 'git ' "$REPO/lib/publish.sh")" -gt 0 ]] && ok "publish: lib/publish.sh is present" || bad "publish: lib/publish.sh is present" "missing"
  callers="$(grep -rlE 'publish\.sh|publish_run|_publish_push' "$REPO/bin" "$REPO/lib" -I 2>/dev/null \
             | grep -v '__pycache__' | grep -v "^$REPO/lib/publish.sh$" | sed "s|^$REPO/||" | sort | tr '\n' ' ' || true)"
  is "publish: bin/meute never calls publish_run" "$(grep -c 'publish_run' "$REPO/bin/meute")" "0"
  is "publish: only the runner, its stage code and the PR reader use it" "$callers" "bin/meute bin/run.sh lib/stage_run.sh "
}
