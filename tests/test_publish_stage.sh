# PRP-004 phase 5 wiring: the publish stage run by bin/run.sh, which calls
# lib/publish.sh (tested apart in tests/test_publish.sh). Sourced from
# tests/test_meute.sh, which supplies REPO, FIXTURE, the ok/bad/is/has/hasnt
# helpers, and (from tests/test_review_dispatch.sh) review_fixture, review_msg,
# review_row_stage and review_last_log.
#
# Nothing here touches the network or a real repository. `git` is a wrapper that
# hands everything to the real git EXCEPT that an explicit https://github.com/
# URL is rewritten to a local bare repo (the fake remote), so a real push lands
# somewhere harmless and the URL the runner asked for is recorded. `gh` is a stub
# that records its argv and whether it was handed the expected token.

PUB_TOKEN=tok_TESTSECRETabcdefghij12345

# $1 root. Stubs, a fake remote per repo, a good token file.
pubstage_stubs() {
  local root="$1"
  mkdir -p "$root/remotes/owner" "$root/remotes/other" "$root/stublog"
  git init -q --bare "$root/remotes/owner/name.git"
  git init -q --bare "$root/remotes/other/secret.git"
  cat > "$root/stub/git" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_LOG/git-calls"
args=()
for a in "$@"; do
  if [[ "$a" =~ ^https://github\.com/(.+)\.git$ ]]; then
    printf '%s\n' "$a" >> "$STUB_LOG/git-urls"
    a="$STUB_REMOTES/${BASH_REMATCH[1]}.git"
  fi
  args+=("$a")
done
exec "$STUB_REAL_GIT" "${args[@]}"
SH
  cat > "$root/stub/gh" <<'SH'
#!/usr/bin/env bash
L="$STUB_LOG"
printf '%s\n' "$*" >> "$L/gh-calls"
if [[ -n "${GH_TOKEN-}" && "${GH_TOKEN-}" == "$STUB_TOKEN" ]]; then echo match >> "$L/gh-token"; else echo "nomatch" >> "$L/gh-token"; fi
filter() { local f=""; while [[ $# -gt 0 ]]; do [[ "$1" == --jq ]] && f="$2"; shift; done; jq -r "$f"; }
url=https://github.com/owner/name/pull/7
case "$1 $2" in
  "pr list")
    if [[ -f "$L/pr-url" ]]; then echo '[{"url":"'"$url"'","isCrossRepository":false,"isDraft":true,"baseRefName":"main"}]' | filter "$@"
    else echo '[]' | filter "$@"; fi ;;
  "pr create")
    if [[ -f "$L/create-fails" ]]; then echo "HTTP 401 bad credentials: $STUB_TOKEN" >&2; exit 1; fi
    h=""; p=""; for a in "$@"; do [[ "$p" == --head ]] && h="$a"; p="$a"; done
    echo "$h" > "$L/pr-head"; echo "$url" > "$L/pr-url"; echo "$url" ;;
  "pr checks")
    if [[ -f "$L/no-ci" ]]; then echo "no checks reported on the 'x' branch" >&2; exit 1; fi
    printf 'build\tpass\t1m\thttps://example.invalid/1\n' ;;
  "pr view")
    br="$(cat "$L/pr-head")"
    sha="$("$STUB_REAL_GIT" --git-dir="$STUB_REMOTES/owner/name.git" rev-parse "refs/heads/$br")"
    echo '{"headRefOid":"'"$sha"'","headRefName":"'"$br"'","baseRefName":"main","state":"OPEN","isDraft":true,"isCrossRepository":false,"url":"'"$url"'"}' | filter "$@" ;;
  *) echo "unexpected gh $*" >&2; exit 99 ;;
esac
SH
  chmod +x "$root/stub/git" "$root/stub/gh"
  printf '%s\n' "$PUB_TOKEN" > "$root/token"; chmod 600 "$root/token"
}

# One fire with the stubs in front. $1 root, the rest are extra env assignments
# and, last, run.sh arguments are fixed to `weekly`.
pubstage_fire() {
  local root="$1"; shift
  env PATH="$root/stub:$PATH" MEUTE_QUOTA_STUB=100 MEUTE_CODEX_QUOTA_CMD='echo 100' \
      STUB_LOG="$root/stublog" STUB_REMOTES="$root/remotes" STUB_REAL_GIT="$(command -v git)" STUB_TOKEN="$PUB_TOKEN" \
      MEUTE_PUBLISH_TOKEN_FILE="$root/token" "$@" "$root/bin/run.sh" weekly 2>&1
}

# $1 root, $2 push. Builds, reviews and approves: the row is left at publish
# (push true) or done (push false).
pubstage_approved() {
  local root="$1" push="${2:-true}"
  review_fixture "$root" "$push" claude
  python3 - "$root" <<'PY'
import sys, pathlib, yaml
p = pathlib.Path(sys.argv[1]) / "repos.yaml"
d = yaml.safe_load(p.read_text()); d["repos"][0]["default_branch"] = "main"
p.write_text(yaml.safe_dump(d, sort_keys=False))
PY
  pubstage_stubs "$root"
  printf 'f.txt\n' > "$root/stub/edit"
  pubstage_fire "$root" >/dev/null
  review_msg approve good > "$root/stub/msg"
  pubstage_fire "$root" >/dev/null
}

pubstage_gh_calls() { cat "$1/stublog/gh-calls" 2>/dev/null || true; }
pubstage_pushes()   { grep -c ' push ' "$1/stublog/git-calls" 2>/dev/null || true; }
pubstage_set_repo_key() { # $1 root, $2 key, $3 value ("" deletes)
  python3 - "$1" "$2" "$3" <<'PY'
import sys, pathlib, yaml
p = pathlib.Path(sys.argv[1]) / "repos.yaml"
d = yaml.safe_load(p.read_text())
if sys.argv[3] == "": d["repos"][0].pop(sys.argv[2], None)
elif sys.argv[3] == "true": d["repos"][0][sys.argv[2]] = True
else: d["repos"][0][sys.argv[2]] = sys.argv[3]
p.write_text(yaml.safe_dump(d, sort_keys=False))
PY
}
pubstage_nothing_published() { # $1 root, $2 label
  local n; n="$(pubstage_pushes "$1")"
  if [[ -z "$(pubstage_gh_calls "$1")" && "${n:-0}" == 0 && ! -s "$1/state/prs" \
        && -z "$(git --git-dir="$1/remotes/owner/name.git" for-each-ref)" ]]; then
    ok "$2: nothing was pushed, no gh call, no ledger row"
  else
    bad "$2: nothing was pushed, no gh call, no ledger row" "pushes=$n gh=$(pubstage_gh_calls "$1")"
  fi
}

test_publish_stage() {
  local base="$FIXTURE/publish-stage" root out head branch t=$'\t'

  # ---- push: true, approve, then the publish fire -----------------------------
  root="$base/pos"; pubstage_approved "$root" true
  is  "approve with push on: the row moves to publish" "$(review_row_stage "$root")" "publish"
  head="$(cut -f7 "$root/state/stages")"; branch="$(cut -f3 "$root/state/stages")"
  is  "approve with push on: same reviewed head" "$(git -C "$root/git-r" rev-parse "$branch")" "$head"
  has "approve with push on: the log says it moves to publish" "$(review_last_log "$root")" "ticket moves to publish"
  [[ -z "$(pubstage_gh_calls "$root")" ]] && ok "approve with push on: the review fire called no gh" || bad "approve with push on: the review fire called no gh" "called"
  is  "approve with push on: and pushed nothing" "$(pubstage_pushes "$root")" "0"
  out="$(pubstage_fire "$root")"
  has "publish: logged ok" "$(review_last_log "$root")" "status=ok"
  has "publish: the log names the stage" "$(review_last_log "$root")" "stage=publish"
  has "publish: the PR url is in the log" "$(review_last_log "$root")" "pr=https://github.com/owner/name/pull/7"
  is  "publish: the ticket is done" "$(review_row_stage "$root")" "done"
  is  "publish: the remote branch is the reviewed head" \
      "$(git --git-dir="$root/remotes/owner/name.git" rev-parse "refs/heads/$branch")" "$head"
  is  "publish: the only URL pushed to or read is the manifest's repo" \
      "$(sort -u "$root/stublog/git-urls")" "https://github.com/owner/name.git"
  is  "publish: the other fake remote is untouched" "$(git --git-dir="$root/remotes/other/secret.git" for-each-ref | wc -l)" "0"
  is  "publish: state/prs holds one row, repo:branch url snapshot head" "$(cat "$root/state/prs")" \
      "owner/name:${branch}${t}https://github.com/owner/name/pull/7${t}pass${t}${head}"
  has "publish: the PR is a draft" "$(pubstage_gh_calls "$root")" "pr create -R owner/name --draft --base main --head ${branch}"
  hasnt "publish: gh never merges" "$(pubstage_gh_calls "$root")" "merge"
  hasnt "publish: git never merges" "$(grep -v 'merge-base' "$root/stublog/git-calls")" "merge"
  hasnt "publish: no force push (only the lease)" "$(grep ' push ' "$root/stublog/git-calls" | sed 's/--force-with-lease//')" "--force"
  hasnt "publish: no -f push" "$(grep ' push ' "$root/stublog/git-calls")" " -f "
  is  "publish: every gh call was handed the token through the environment" \
      "$(sort -u "$root/stublog/gh-token")" "match"
  has "publish: the report has a Checks section" "$(cat "$root"/reports/r/t-publish-*.md)" "## Checks"
  has "publish: the report says the snapshot" "$(cat "$root"/reports/r/t-publish-*.md)" "pass (one snapshot"
  local leaks; leaks="$(grep -rlF "$PUB_TOKEN" "$root" 2>/dev/null | grep -vF "$root/token" || true)"
  is  "publish: the token is in no log, report, ledger or recorded argv" "$leaks" ""
  is  "publish: the ticket is retired" "$(MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" queue "$root/repos.yaml" weekly | jq -r .stage_entry)" "false"

  # ---- no CI is reported as such, never as green ------------------------------
  root="$base/noci"; pubstage_approved "$root" true
  : > "$root/stublog/no-ci"
  pubstage_fire "$root" >/dev/null
  is  "no CI: the snapshot is none" "$(cut -f3 "$root/state/prs")" "none"
  has "no CI: the report does not call it green" "$(cat "$root"/reports/r/t-publish-*.md)" "no CI - not mergeable"

  # ---- push: false never reaches publish --------------------------------------
  root="$base/off"; pubstage_approved "$root" false
  is  "push off: approve ends in done" "$(review_row_stage "$root")" "done"
  pubstage_nothing_published "$root" "push off"
  # ...and even a hand-made publish row on a push-off repo publishes nothing.
  printf 'r/T-1\tpublish\t%s\t%s\treports/r/t.md\tclaude\t%s\n' "$(cut -f3 "$root/state/stages")" "$(cut -f4 "$root/state/stages")" "$(cut -f7 "$root/state/stages")" > "$root/state/stages"
  pubstage_fire "$root" >/dev/null
  has "push off, forced row: Blocked" "$(review_last_log "$root")" "push is off for this repo"
  is  "push off, forced row: done" "$(review_row_stage "$root")" "done"
  pubstage_nothing_published "$root" "push off, forced row"

  # ---- the branch moved after the review --------------------------------------
  root="$base/moved"; pubstage_approved "$root" true
  branch="$(cut -f3 "$root/state/stages")"
  local moved
  moved="$(GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t \
    git -C "$root/git-r" commit-tree "$branch^{tree}" -p "$branch" -m "after the review")"
  git -C "$root/git-r" update-ref "refs/heads/$branch" "$moved"
  pubstage_fire "$root" >/dev/null
  has "moved head: Blocked" "$(review_last_log "$root")" "the branch moved since it was reviewed"
  is  "moved head: done, not published" "$(review_row_stage "$root")" "done"
  pubstage_nothing_published "$root" "moved head"

  # ---- the repo comes from the manifest, never from the clone's remotes -------
  root="$base/remote"; pubstage_approved "$root" true
  git -C "$root/git-r" remote add origin "$root/remotes/other/secret.git"
  git -C "$root/git-r" config url."$root/remotes/other/secret.git".insteadOf "https://github.com/owner/name.git"
  pubstage_fire "$root" >/dev/null
  is  "origin and insteadOf in the clone are ignored: the other remote is untouched" \
      "$(git --git-dir="$root/remotes/other/secret.git" for-each-ref | wc -l)" "0"
  is  "origin and insteadOf in the clone are ignored: the manifest's repo got the branch" \
      "$(git --git-dir="$root/remotes/owner/name.git" for-each-ref | wc -l)" "1"

  # A repo that is not owner/name in the manifest cannot be published at all.
  root="$base/unlisted"; pubstage_approved "$root" true
  pubstage_set_repo_key "$root" repo "not a repo"
  out="$(pubstage_fire "$root" || true)"
  has "unlisted repo: the manifest is refused" "$out" "must be owner/name"
  pubstage_nothing_published "$root" "unlisted repo"
  root="$base/norepo"; pubstage_approved "$root" true
  pubstage_set_repo_key "$root" repo ""
  out="$(pubstage_fire "$root" || true)"
  has "push true with no repo: refused" "$out" "required (owner/name) when push is true"
  pubstage_nothing_published "$root" "push true with no repo"
  root="$base/automerge"; pubstage_approved "$root" true
  pubstage_set_repo_key "$root" auto_merge true
  out="$(pubstage_fire "$root" || true)"
  has "auto_merge true: still rejected" "$out" "auto_merge: true is not supported"
  pubstage_nothing_published "$root" "auto_merge true"

  # ---- branch names ------------------------------------------------------------
  local bad_branch
  for bad_branch in "refs/heads/x" "meute/../x" "-x" "other/x" "meute/x.lock"; do
    root="$base/branch-$(printf '%s' "$bad_branch" | tr -c 'A-Za-z0-9' _)"; pubstage_approved "$root" true
    printf 'r/T-1\tpublish\t%s\t%s\treports/r/t.md\tclaude\t%s\n' "$bad_branch" "$(cut -f4 "$root/state/stages")" "$(cut -f7 "$root/state/stages")" > "$root/state/stages"
    pubstage_fire "$root" >/dev/null
    has "branch '$bad_branch': refused" "$(review_last_log "$root")" "scratch branch"
    pubstage_nothing_published "$root" "branch '$bad_branch'"
  done

  # ---- the token ---------------------------------------------------------------
  root="$base/notoken"; pubstage_approved "$root" true
  rm -f "$root/token"
  out="$(pubstage_fire "$root" || true)"
  has "no token file: refused, not a fallback to ambient gh" "$(review_last_log "$root")" "no publish token file"
  is  "no token file: the row waits at publish" "$(review_row_stage "$root")" "publish"
  pubstage_nothing_published "$root" "no token file"
  printf '%s\n' "$PUB_TOKEN" > "$root/token"; chmod 644 "$root/token"
  pubstage_fire "$root" >/dev/null
  has "token file readable by others: refused" "$(review_last_log "$root")" "readable by group or others"
  pubstage_nothing_published "$root" "loose token file"
  chmod 600 "$root/token"; mv "$root/token" "$root/real-token"; ln -s "$root/real-token" "$root/token"
  pubstage_fire "$root" >/dev/null
  has "token file a symlink: refused" "$(review_last_log "$root")" "not a regular file"
  pubstage_nothing_published "$root" "symlinked token file"
  rm -f "$root/token" "$root/real-token"; printf 'short\n' > "$root/token"; chmod 600 "$root/token"
  pubstage_fire "$root" >/dev/null
  has "not a token: refused, value not shown" "$(review_last_log "$root")" "does not hold a token (value not shown)"
  hasnt "not a token: the value is not echoed" "$(review_last_log "$root")" "short"
  printf '%s\nsecond line\n' "$PUB_TOKEN" > "$root/token"
  pubstage_fire "$root" >/dev/null
  has "two-line token file: refused" "$(review_last_log "$root")" "must be one line"
  # A good file, then a gh that fails with the token in its message, then a rerun.
  printf '%s\n' "$PUB_TOKEN" > "$root/token"
  : > "$root/stublog/create-fails"
  rm -f "$root/state/cursor"
  out="$(pubstage_fire "$root" || true)"
  has "gh failure: logged as an error" "$(review_last_log "$root")" "status=error"
  has "gh failure: the real reason is logged" "$(review_last_log "$root")" "detail=publish failed"
  hasnt "gh failure: not an unexpected death" "$(review_last_log "$root")" "code=died"
  hasnt "gh failure: no unbound variable" "$out" "unbound variable"
  has "gh failure: the log line names the branch" "$(review_last_log "$root")" "branch="
  [[ -s "$root/state/cursor" ]] \
    && ok "gh failure: the cursor advances past the entry" || bad "gh failure: the cursor advances past the entry" "no cursor written"
  has "gh failure: the scrubbed marker shows the scrub ran" "$(review_last_log "$root")" "[token]"
  is  "gh failure: the row stays at publish for the rerun" "$(review_row_stage "$root")" "publish"
  hasnt "gh failure: the token is scrubbed from the log" "$(cat "$root/state/log")" "$PUB_TOKEN"
  hasnt "gh failure: and from what the fire printed" "$out" "$PUB_TOKEN"
  is    "gh failure: no ledger row" "$(wc -c < "$root/state/prs" 2>/dev/null || echo 0)" "0"
  rm -f "$root/stublog/create-fails"
  pubstage_fire "$root" >/dev/null
  is  "rerun: the pushed branch is found and the PR opened" "$(review_row_stage "$root")" "done"
  is  "rerun: one ledger row" "$(wc -l < "$root/state/prs")" "1"

  # ---- dry run ------------------------------------------------------------------
  root="$base/dry"; pubstage_approved "$root" true
  out="$(env PATH="$root/stub:$PATH" MEUTE_QUOTA_STUB=100 MEUTE_CODEX_QUOTA_CMD='echo 100' STUB_LOG="$root/stublog" \
         STUB_REMOTES="$root/remotes" STUB_REAL_GIT="$(command -v git)" STUB_TOKEN="$PUB_TOKEN" \
         MEUTE_PUBLISH_TOKEN_FILE="$root/token" "$root/bin/run.sh" weekly --dry-run 2>&1)"
  has "dry run: says what it would do" "$out" "would publish"
  is  "dry run: the row is untouched" "$(review_row_stage "$root")" "publish"
  pubstage_nothing_published "$root" "dry run"

  # ---- meute prs / branches --prune read the PR state --------------------------
  root="$base/prune"; pubstage_approved "$root" true
  pubstage_fire "$root" >/dev/null
  branch="$(cut -f3 "$root/state/stages")"
  cat > "$root/stub/gh" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_LOG/gh-calls"
[[ "$1 $2" == "pr view" ]] || { echo "unexpected gh $*" >&2; exit 99; }
f=""; while [[ $# -gt 0 ]]; do [[ "$1" == --jq ]] && f="$2"; shift; done
echo '{"state":"'"${STUB_PR_STATE:-OPEN}"'","headRefOid":"'"$STUB_PR_HEAD"'"}' | jq -r "$f"
SH
  local penv=(env PATH="$root/stub:$PATH" STUB_LOG="$root/stublog" STUB_REAL_GIT="$(command -v git)" STUB_REMOTES="$root/remotes" STUB_PR_HEAD="$(cut -f4 "$root/state/prs")")
  out="$("${penv[@]}" STUB_PR_STATE=OPEN "$root/bin/meute" prs --refresh 2>&1)"
  has "meute prs: lists the PR" "$out" "owner/name:${branch}"
  has "meute prs --refresh: shows the state gh gave" "$out" "OPEN"
  out="$("${penv[@]}" STUB_PR_STATE=OPEN "$root/bin/meute" branches --prune 2>&1)"
  git -C "$root/git-r" rev-parse --verify -q "refs/heads/$branch" >/dev/null && ok "prune: an open PR keeps its branch" || bad "prune: an open PR keeps its branch" "deleted"
  # CLOSED (unmerged) never deletes; a branch that moved after publish survives even when MERGED.
  out="$("${penv[@]}" STUB_PR_STATE=CLOSED "$root/bin/meute" branches --prune 2>&1)"
  hasnt "prune: a closed-unmerged PR is not pruned" "$out" "its pull request is"
  git -C "$root/git-r" rev-parse --verify -q "refs/heads/$branch" >/dev/null && ok "prune: a closed-unmerged PR keeps its branch" || bad "prune: a closed-unmerged PR keeps its branch" "deleted"
  local orig_tip; orig_tip="$(git -C "$root/git-r" rev-parse "refs/heads/$branch")"
  # A fresh HOME has no Git identity. Fail here if the fixture cannot move
  # the branch, before asking prune to decide whether to keep it.
  if ! moved="$(git -C "$root/git-r" -c user.name=Fixture -c user.email=fixture@example.invalid \
      commit-tree -p "$orig_tip" -m "later local work" "${orig_tip}^{tree}")" ||
      ! git -C "$root/git-r" update-ref "refs/heads/$branch" "$moved" "$orig_tip"; then
    bad "prune: prepare moved branch" "could not create or install fixture commit"
    return 1
  fi
  out="$("${penv[@]}" STUB_PR_STATE=MERGED "$root/bin/meute" branches --prune 2>&1)"
  hasnt "prune: a moved branch is not named as pruned" "$out" "its pull request is"
  git -C "$root/git-r" rev-parse --verify -q "refs/heads/$branch" >/dev/null && ok "prune: a branch that moved after publish survives" || bad "prune: a branch that moved after publish survives" "deleted"
  git -C "$root/git-r" update-ref "refs/heads/$branch" "$orig_tip"
  out="$("${penv[@]}" STUB_PR_STATE=MERGED "$root/bin/meute" branches --prune 2>&1)"
  has "prune: a merged PR is named" "$out" "its pull request is MERGED"
  if git -C "$root/git-r" rev-parse --verify -q "refs/heads/$branch" >/dev/null; then
    bad "prune: a merged PR's branch is deleted" "still there"
  else
    ok "prune: a merged PR's branch is deleted"
  fi
}
