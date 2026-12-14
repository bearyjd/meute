# lib/publish.sh (PRP-004 phase 5), tested only with stub git and gh. Sourced
# from tests/test_meute.sh, which supplies REPO, FIXTURE and the ok/bad/is/has
# helpers. Nothing here touches the network or a real repository.

# One stub dir per case. STUB_GH_CHECKS_* script what `gh pr checks` does.
_pub_stubs() {
  local d="$1"
  mkdir -p "$d/bin"
  cat > "$d/bin/git" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_DIR/git-calls"
for a in "$@"; do
  case "$a" in
    push)
      printf 'cwd=%s global=%s nosys=%s count=%s params=%s\n' "$PWD" "${GIT_CONFIG_GLOBAL-unset}" \
        "${GIT_CONFIG_NOSYSTEM-unset}" "${GIT_CONFIG_COUNT-unset}" "${GIT_CONFIG_PARAMETERS-unset}" >> "$STUB_DIR/git-push-env"
      exit "${STUB_GIT_RC:-0}" ;;
    init|fetch)
      if [[ -n "${STUB_REAL_GIT:-}" ]]; then PATH="$STUB_REAL_PATH" exec git "$@"; fi
      [[ -z "${STUB_GIT_FETCH_RC:-}" || "$a" == init ]] || exit "$STUB_GIT_FETCH_RC"
      exit 0 ;;
  esac
done
exit 0
SH
  cat > "$d/bin/gh" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_DIR/gh-calls"
case "$1 $2" in
  "pr list")
    printf '%s' "${STUB_GH_LIST_OUT-}"; exit "${STUB_GH_LIST_RC:-0}" ;;
  "pr create")
    printf '%s\n' "${STUB_GH_CREATE_OUT-https://github.com/acme/widgets/pull/7}"
    [[ "${STUB_GH_CREATE_RC:-0}" == 0 ]] || { echo "boom" >&2; exit "$STUB_GH_CREATE_RC"; }
    ;;
  "pr checks")
    printf '%s' "${STUB_GH_CHECKS_OUT-}"
    printf '%s' "${STUB_GH_CHECKS_ERR-}" >&2
    exit "${STUB_GH_CHECKS_RC:-0}" ;;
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
  mkdir -p "$d/state"; printf 'body\n' > "$d/body.md"
  # bash -e: a caller under errexit must still get the exit codes classified.
  PUB_OUT="$(env "$@" STUB_DIR="$d" STUB_REAL_PATH="$PATH" PATH="$d/bin:$PATH" bash -e -c '
    source "$1"; shift
    publish_run "$1" acme/widgets meute/t-1 main "A title" "$2" "$3"' _ \
    "$REPO/lib/publish.sh" "${PUB_CLONE:-$d/clone}" "$d/body.md" "$d/state/prs" 2>"$d/err")"
  PUB_RC=$?
}

test_publish() {
  local d="$FIXTURE/publish"; _pub_stubs "$d"
  local t=$'\t' rows

  # --- happy path, CI green ---
  rows="build${t}pass${t}1m${t}u"$'\n'"lint${t}skipping${t}0${t}u"$'\n'
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows"
  is "publish: success exits 0" "$PUB_RC" "0"
  is "publish: exactly one git push" "$(grep -c ' push ' "$d/git-calls")" "1"
  is "publish: one push, explicit HTTPS URL and refspec, hooks off, no-verify, fixed credential" \
     "$(grep ' push ' "$d/git-calls")" \
     "-c core.hooksPath=/dev/null -c push.followTags=false -c credential.helper= -c credential.helper=!gh auth git-credential push --no-verify https://github.com/acme/widgets.git refs/heads/meute/t-1:refs/heads/meute/t-1"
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
  is "publish: three gh calls in all (list, create, checks)" "$(wc -l < "$d/gh-calls")" "3"
  hasnt "publish: --watch is never passed" "$(cat "$d/gh-calls")" "--watch"
  hasnt "publish: nothing merges" "$(cat "$d/gh-calls" "$d/git-calls")" "merge"
  has "publish: prints the PR url" "$PUB_OUT" "https://github.com/acme/widgets/pull/7"
  has "publish: prints the snapshot" "$PUB_OUT" "checks: pass"
  is "publish: state/prs row is branch, url, snapshot" "$(cat "$d/state/prs")" \
     "meute/t-1${t}https://github.com/acme/widgets/pull/7${t}pass"

  # --- snapshot classes ---
  rows="a${t}pass${t}1s${t}u"$'\n'"b${t}pending${t}0${t}u"$'\n'
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GH_CHECKS_RC=8
  is "publish: a pending check is pending" "$(cut -f3 "$d/state/prs")" "pending"
  is "publish: pending still exits 0" "$PUB_RC" "0"

  rows="a${t}pass${t}1s${t}u"$'\n'"b${t}fail${t}2s${t}u"$'\n'
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GH_CHECKS_RC=1
  is "publish: a failed check is fail" "$(cut -f3 "$d/state/prs")" "fail"
  rows="a${t}pending${t}0${t}u"$'\n'"b${t}cancel${t}2s${t}u"$'\n'
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows" STUB_GH_CHECKS_RC=1
  is "publish: fail wins over pending" "$(cut -f3 "$d/state/prs")" "fail"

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

  # unreadable ledger: refused before anything is pushed; the old rows survive
  mkdir -p "$d/state"; printf 'old\tu\tpass\n' > "$d/state/prs"; chmod 000 "$d/state/prs"
  if [[ ! -r "$d/state/prs" ]]; then
    : > "$d/git-calls"
    PUB_OUT="$(env STUB_DIR="$d" PATH="$d/bin:$PATH" bash -e -c 'source "$1"; publish_run "$2" acme/widgets meute/t-1 main t "$3" "$4"' _ \
      "$REPO/lib/publish.sh" "$d/clone" "$d/body.md" "$d/state/prs" 2>/dev/null)"; PUB_RC=$?
    [[ "$PUB_RC" != 0 && ! -s "$d/git-calls" ]] && ok "publish: an unreadable prs file is refused before any push" \
      || bad "publish: an unreadable prs file is refused before any push" "rc=$PUB_RC"
    ( source "$REPO/lib/state.sh"; kv_set_row "$d/state/prs" k v ) 2>/dev/null
    [[ $? != 0 ]] && ok "publish: kv_set_row fails when it cannot read the old rows" \
      || bad "publish: kv_set_row fails when it cannot read the old rows" "rc=0"
    chmod 600 "$d/state/prs"
    is "publish: the old rows survive" "$(cat "$d/state/prs")" "old${t}u${t}pass"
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
  hasnt "publish: the push ran outside the clone" "$(cat "$d/git-push-env")" "cwd=$c"
  # branch gone but a tag of the same name exists: the tag must not be pushed
  ( cd "$c" && "$real" checkout -q --detach && "$real" branch -q -D meute/t-1 && "$real" tag meute/t-1 )
  PUB_CLONE="$c" _pub_run "$d" STUB_REAL_GIT=1
  [[ "$PUB_RC" != 0 && ! -s "$d/gh-calls" && ! -e "$d/git-push-env" ]] \
    && ok "publish: a tag with the branch's name is never pushed" \
    || bad "publish: a tag with the branch's name is never pushed" "rc=$PUB_RC"

  # --- argument validation: nothing runs ---
  : > "$d/git-calls"
  PATH="$d/bin:$PATH" STUB_DIR="$d" bash -c 'source "$1"; publish_run "$4" "acme/widgets;x" b main t "$2" "$3"' _ \
    "$REPO/lib/publish.sh" "$d/body.md" "$d/state/prs" "$d/clone" 2>/dev/null
  [[ $? != 0 && ! -s "$d/git-calls" ]] && ok "publish: a malformed repo is refused before any git call" \
    || bad "publish: a malformed repo is refused before any git call" "git was called"
  PATH="$d/bin:$PATH" STUB_DIR="$d" bash -c 'source "$1"; publish_run "$4" acme/widgets "--upload-pack=x" main t "$2" "$3"' _ \
    "$REPO/lib/publish.sh" "$d/body.md" "$d/state/prs" "$d/clone" 2>/dev/null
  [[ $? != 0 && ! -s "$d/git-calls" ]] && ok "publish: an option-shaped branch is refused before any git call" \
    || bad "publish: an option-shaped branch is refused before any git call" "git was called"
}

# The invariant that replaces PRP-001's "never push": exactly one git push in
# bin/ and lib/, in lib/publish.sh, and nothing merges or calls it yet.
test_publish_invariants() {
  local pushes merges callers
  pushes="$(grep -rnE 'git( -c [^ ]+)* push|push --no-verify' "$REPO/bin" "$REPO/lib" -I 2>/dev/null \
            | grep -v '__pycache__' | grep -vE '^[^:]+:[0-9]+:\s*#' | cut -d: -f1)"
  is "publish: exactly one git push in bin/ and lib/, in lib/publish.sh" "$pushes" "$REPO/lib/publish.sh"
  merges="$(grep -rnE 'pr merge|--auto-merge|gh api[^#]*merge' "$REPO/bin" "$REPO/lib" -I 2>/dev/null \
            | grep -v '__pycache__' | grep -vE '^[^:]+:[0-9]+:\s*#' || true)"
  is "publish: no code in bin/ or lib/ merges a PR" "$merges" ""
  [[ "$(grep -c 'git ' "$REPO/lib/publish.sh")" -gt 0 ]] && ok "publish: lib/publish.sh is present" || bad "publish: lib/publish.sh is present" "missing"
  callers="$(grep -rlE 'publish\.sh|publish_run|_publish_push' "$REPO/bin" "$REPO/lib" -I 2>/dev/null \
             | grep -v '__pycache__' | grep -v "^$REPO/lib/publish.sh$" || true)"
  is "publish: nothing in bin/ or lib/ sources or calls it yet (inert)" "$callers" ""
}
