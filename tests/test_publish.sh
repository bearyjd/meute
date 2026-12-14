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
exit "${STUB_GIT_RC:-0}"
SH
  cat > "$d/bin/gh" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_DIR/gh-calls"
case "$1 $2" in
  "pr create")
    [[ "${STUB_GH_CREATE_RC:-0}" == 0 ]] || { echo "boom" >&2; exit "$STUB_GH_CREATE_RC"; }
    printf '%s\n' "${STUB_GH_CREATE_OUT-https://github.com/acme/widgets/pull/7}" ;;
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
  : > "$d/git-calls"; : > "$d/gh-calls"; rm -f "$d/state/prs"
  mkdir -p "$d/state"; printf 'body\n' > "$d/body.md"
  PUB_OUT="$(env "$@" STUB_DIR="$d" PATH="$d/bin:$PATH" bash -c '
    source "$1"; shift
    publish_run acme/widgets meute/t-1 main "A title" "$1" "$2"' _ \
    "$REPO/lib/publish.sh" "$d/body.md" "$d/state/prs" 2>"$d/err")"
  PUB_RC=$?
}

test_publish() {
  local d="$FIXTURE/publish"; _pub_stubs "$d"
  local t=$'\t' rows

  # --- happy path, CI green ---
  rows="build${t}pass${t}1m${t}u"$'\n'"lint${t}skipping${t}0${t}u"$'\n'
  _pub_run "$d" "STUB_GH_CHECKS_OUT=$rows"
  is "publish: success exits 0" "$PUB_RC" "0"
  is "publish: exactly one git call" "$(wc -l < "$d/git-calls")" "1"
  is "publish: one push to the explicit HTTPS URL, hooks off, no-verify" \
     "$(cat "$d/git-calls")" \
     "-c core.hooksPath=/dev/null push --no-verify https://github.com/acme/widgets.git meute/t-1"
  has "publish: pr create is a draft, with -R, base and head" "$(sed -n 1p "$d/gh-calls")" \
      "pr create -R acme/widgets --draft --base main --head meute/t-1 --title A title --body-file"
  is "publish: one gh pr checks, with -R and the number, no --watch" \
     "$(grep -c '^pr checks' "$d/gh-calls")" "1"
  is "publish: the checks call is exactly the one snapshot" \
     "$(grep '^pr checks' "$d/gh-calls")" "pr checks -R acme/widgets 7"
  is "publish: two gh calls in all" "$(wc -l < "$d/gh-calls")" "2"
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

  _pub_run "$d" STUB_GH_CREATE_RC=1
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

  # --- argument validation: nothing runs ---
  : > "$d/git-calls"
  PATH="$d/bin:$PATH" STUB_DIR="$d" bash -c 'source "$1"; publish_run "acme/widgets;x" b main t "$2" "$3"' _ \
    "$REPO/lib/publish.sh" "$d/body.md" "$d/state/prs" 2>/dev/null
  [[ $? != 0 && ! -s "$d/git-calls" ]] && ok "publish: a malformed repo is refused before any git call" \
    || bad "publish: a malformed repo is refused before any git call" "git was called"
  PATH="$d/bin:$PATH" STUB_DIR="$d" bash -c 'source "$1"; publish_run acme/widgets "--upload-pack=x" main t "$2" "$3"' _ \
    "$REPO/lib/publish.sh" "$d/body.md" "$d/state/prs" 2>/dev/null
  [[ $? != 0 && ! -s "$d/git-calls" ]] && ok "publish: an option-shaped branch is refused before any git call" \
    || bad "publish: an option-shaped branch is refused before any git call" "git was called"
}

# The invariant that replaces PRP-001's "never push": git push appears in
# bin/ and lib/ only in lib/publish.sh, and nothing merges.
test_publish_invariants() {
  local pushes merges
  pushes="$(grep -rnE 'git( -c [^ ]+)* push|push --no-verify' "$REPO/bin" "$REPO/lib" --include='*' -I 2>/dev/null \
            | grep -v '__pycache__' | grep -vE '^[^:]+:[0-9]+:\s*#' | cut -d: -f1 | sort -u)"
  is "publish: git push appears only in lib/publish.sh" "$pushes" "$REPO/lib/publish.sh"
  merges="$(grep -rnE 'pr merge|--auto-merge|gh api[^#]*merge' "$REPO/bin" "$REPO/lib" -I 2>/dev/null \
            | grep -v '__pycache__' | grep -vE '^[^:]+:[0-9]+:\s*#' || true)"
  is "publish: no code in bin/ or lib/ merges a PR" "$merges" ""
  [[ "$(grep -c 'git ' "$REPO/lib/publish.sh")" -gt 0 ]] && ok "publish: lib/publish.sh is present" || bad "publish: lib/publish.sh is present" "missing"
  hasnt "publish: nothing in bin/ sources it yet (inert)" "$(grep -rl 'publish.sh' "$REPO/bin" 2>/dev/null || true)" "bin/"
}
