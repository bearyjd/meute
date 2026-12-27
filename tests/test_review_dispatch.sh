# PRP-004 phase 4 dispatch: the review, resolve and review-2 stages run by
# bin/run.sh. Sourced from tests/test_meute.sh, which supplies REPO, FIXTURE and
# the ok/bad/is/has/hasnt helpers.
#
# Stub engines only: a `claude` that builds (and resolves) and a `codex` that
# reviews, each recording the prompt it was given. A `gh` stub that records any
# call and a repo with no remote prove the dispatch publishes nothing: this
# slice has no push, no PR and no token anywhere in its reach.

# $1 root, $2 push (true|false), $3 build engine (claude|codex).
review_fixture() {
  local root="$1" push="${2:-false}" bengine="${3:-claude}"
  mkdir -p "$root"/{state,tasks,stub,git-r}
  ln -sfn "$REPO/lib" "$root/lib"; ln -sfn "$REPO/bin" "$root/bin"; ln -sfn "$REPO/contrib" "$root/contrib"
  ln -sfn "$REPO/tasks/review.md" "$root/tasks/review.md"
  ln -sfn "$REPO/tasks/resolve.md" "$root/tasks/resolve.md"
  printf 'Task {{REPO_NAME}} {{REPO_PATH}} {{FILE_BUDGET}} {{LENS}} {{REPORT_PATH}} {{DATE}} {{BRANCH}} {{TASK}} {{TIER}} {{REPO_SPEC}} {{ALLOWED_COMMANDS}} {{DEFAULT_BRANCH}} {{UPSTREAM}} {{ETIQUETTE}} {{ETIQUETTE_CONTENT}} {{TICKET_ID}} {{TICKET_TITLE}} {{TICKET_NOTES}}\n' > "$root/tasks/t.md"
  ( export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
    git init -q -b main "$root/git-r"; cd "$root/git-r" || exit 1
    echo x > f.txt; git add -A; git -c user.email=t@t -c user.name=t commit -qm init )
  # The builder (and the resolver): appends to the file named in stub/edit.
  cat > "$root/stub/claude" <<'STUB'
#!/usr/bin/env bash
if [[ "$1" == "auth" ]]; then printf '{"loggedIn":true,"subscriptionType":"max","authMethod":"stub"}\n'; exit 0; fi
here="$(dirname "${BASH_SOURCE[0]}")"
n=$(( $(cat "$here/nclaude" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$here/nclaude"
cat > "$here/claude-prompt.$n"
printf '%s\n' "$*" > "$here/claude-argv.$n"
edit="$(cat "$here/edit")"
[[ -z "$edit" ]] || printf 'changed by the stub %s\n' "$n" >> "$edit"
if [[ -f "$here/claude-429" ]]; then
  jq -n '{is_error:true,api_error_status:429,result:"usage limit",total_cost_usd:0,num_turns:1}'; exit 1
fi
jq -n '{is_error:false,result:"## Summary\nBUILDER-CLAIM stub ran",total_cost_usd:0.01,num_turns:1}'
STUB
  # The reviewer: answers from stub/msg.<n> (else stub/msg), writes it where -o says.
  cat > "$root/stub/codex" <<'STUB'
#!/usr/bin/env bash
here="$(dirname "${BASH_SOURCE[0]}")"
if [[ "$1" == "login" ]]; then
  [[ ! -f "$here/codex-login-fails" ]] || { echo "not logged in" >&2; exit 1; }
  echo "Logged in using ChatGPT"; exit 0
fi
n=$(( $(cat "$here/ncodex" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$here/ncodex"
cat > "$here/codex-prompt.$n"
printf '%s\n' "$*" > "$here/codex-argv.$n"
{ printf '%s\n' "$TMPDIR"; ls -A "$TMPDIR"; } > "$here/codex-tmp.$n"
out=""; while (( $# )); do [[ "$1" != -o ]] || out="$2"; shift; done
if [[ -f "$here/codex-429" ]]; then
  echo '{"type":"turn.failed","error":{"message":"You'"'"'ve hit your usage limit"}}'; exit 1
fi
msg="$here/msg.$n"; [[ -f "$msg" ]] || msg="$here/msg"
[[ -z "$out" ]] || cp "$msg" "$out"
echo '{"type":"turn.completed"}'
exit "$(cat "$here/codex-rc" 2>/dev/null || echo 0)"
STUB
  # Anything that would publish: records the call and fails. It must stay unused.
  cat > "$root/stub/gh" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$(dirname "${BASH_SOURCE[0]}")/gh-calls"; exit 1
STUB
  chmod +x "$root/stub/claude" "$root/stub/codex" "$root/stub/gh"
  python3 - "$root" "$push" "$bengine" <<'PY'
import sys, pathlib, yaml
root, push, bengine = pathlib.Path(sys.argv[1]), sys.argv[2] == "true", sys.argv[3]
repo = {"name": "r", "path": str(root / "git-r"), "spec": "fixture", "tasks": ["t"], "review": True,
        "tickets": [{"id": "T-1", "title": "fix the thing", "specced": True, "engine": bengine,
                     "notes": "TICKET-NOTE-TEXT"}]}
if push:
    repo["push"] = True
    repo["repo"] = "owner/name"
yaml.safe_dump({
    "version": 1,
    "defaults": {"engine": "claude", "model": "sonnet", "file_budget": 5, "timeout_seconds": 60},
    "policy": {"quota_floor_percent": 30, "community_share": 0.20,
               "tier3_max_in_flight": 3, "branch_prefix": "meute"},
    "tiers": {"tier3": {"tools": "Read", "permission_mode": "acceptEdits",
                        "allowed_tools": "Bash(pytest:*)", "writes_code": True, "network": "proxied"},
              "tier3-review": {"tools": "Read,Bash", "permission_mode": "dontAsk",
                               "allowed_tools": "Bash(pytest:*)", "writes_code": False,
                               "network": "proxied"}},
    "tasks": {"t": {"tier": "tier3", "template": "tasks/t.md", "slots": ["weekly"],
                    "requires_specced_ticket": True}},
    "repos": [repo],
    "community": [],
}, open(root / "repos.yaml", "w"), sort_keys=False)
PY
}

# A review message. $1 verdict word, $2 evidence: good|none|nonzero|notest|fake, $3 extra text.
review_msg() {
  local verdict="$1" evidence="${2:-good}" extra="${3:-}" ev findings="  - f.txt:1 REVIEW-FINDING-ZEBRA must be fixed"
  [[ "$verdict" != approve ]] || findings=""
  case "$evidence" in
    good)    ev=$'Command: pytest tests -q\nExit status: 0\n> 3 passed in 0.10s' ;;
    nonzero) ev=$'Command: pytest tests -q\nExit status: 1\n> 1 failed, 2 passed' ;;
    notest)  ev=$'Command: ls\nExit status: 0\n> f.txt' ;;
    offlist) ev=$'Command: make install\nExit status: 0\n> done' ;;
    noout)   ev=$'Command: pytest tests -q\nExit status: 0' ;;
    mixed)   ev=$'Command: pytest tests -q\nExit status: 1\n> 1 failed, 2 passed\nCommand: ls\nExit status: 0\n> f.txt' ;;
    mixed2)  ev=$'Command: pytest tests -q\nExit status: 1\n> 1 failed, 2 passed\nCommand: python3 -c print(1)\nExit status: 0\n> 1' ;;
    none)    ev='I read the diff carefully and it looks fine.' ;;
  esac
  printf '## Summary\n\n%s: stub review.\n\n## Review\n\nREVIEW-BODY-ZEBRA %s\n\n## Test evidence\n\n%s\n\n## Verdict\n\n```\nverdict: %s\nfindings:\n%s\n```\n' \
    "$verdict" "$extra" "$ev" "$verdict" "$findings" | sed '/^$/N;/^\n$/D'
}

# One fire, unforced, the way the timer runs it. $1 root.
review_fire() {
  local root="$1"
  env PATH="$root/stub:$PATH" MEUTE_QUOTA_STUB=100 MEUTE_CODEX_QUOTA_CMD="${REVIEW_CODEX_QUOTA:-echo 100}" \
    "$root/bin/run.sh" weekly 2>&1
}
review_row_stage() { cut -f2 "$1/state/stages" 2>/dev/null; }
review_last_log() { tail -1 "$1/state/log"; }

# Build once, so the row exists, leaving the fixture ready for a review fire.
review_built() { # root push [engine]
  local root="$1"
  review_fixture "$root" "${2:-false}" "${3:-claude}"
  printf 'f.txt\n' > "$root/stub/edit"
  review_fire "$root" >/dev/null
}

test_review_dispatch() {
  local base="$FIXTURE/review-dispatch" root out row head

  # ---- the positive path: build, review, done, with a verdict ----------------
  root="$base/pos"; review_built "$root"
  is  "build: the row waits at review"        "$(review_row_stage "$root")" "review"
  head="$(cut -f7 "$root/state/stages")"
  review_msg approve good > "$root/stub/msg"
  out="$(review_fire "$root")"
  has "review: ran on the other engine"       "$(review_last_log "$root")" "engine=codex"
  has "review: the log names the stage"       "$(review_last_log "$root")" "stage=review"
  has "review: status ok"                     "$(review_last_log "$root")" "status=ok"
  has "review: the verdict is in the line"    "$(review_last_log "$root")" "verdict=approve"
  has "review: the tier is the review tier"   "$(review_last_log "$root")" "tier=tier3-review"
  has "review: no PR in the log line"         "$(review_last_log "$root")" "pr=-"
  is  "approve with push off ends the ticket in done" "$(review_row_stage "$root")" "done"
  is  "review: the build engine stays in the row"     "$(cut -f6 "$root/state/stages")" "claude"
  is  "review: the reviewed head is untouched"        "$(cut -f7 "$root/state/stages")" "$head"
  is  "review: the builder ran once and the reviewer once" \
      "$(cat "$root/stub/nclaude") $(cat "$root/stub/ncodex")" "1 1"
  [[ ! -e "$root/stub/gh-calls" ]] && ok "approve: no gh call (no PR)" || bad "approve: no gh call (no PR)" "$(cat "$root/stub/gh-calls")"
  is  "approve: the repo has no remote to push to"    "$(git -C "$root/git-r" remote | wc -l)" "0"
  is  "approve: the branch is where the build left it" \
      "$(git -C "$root/git-r" rev-parse "$(cut -f3 "$root/state/stages")")" "$head"
  local report; report="$(ls "$root"/reports/r/t-review-*.md)"
  has "review: the report is the reviewer's, with the runner's outcome" "$(cat "$report")" "Outcome (recorded by the runner)"
  is  "review: the verdict parser reads the report"  "$(python3 "$REPO/lib/report.py" verdict "$report" | jq -r .verdict)" "approve"
  # What the reviewer was told and shown.
  local prompt; prompt="$(cat "$root/stub/codex-prompt.1")"
  has "review prompt: the adversarial brief"   "$prompt" "Try to break it"
  has "review prompt: tests must be run and cited" "$prompt" "You must run the repository's tests and cite the output"
  has "review prompt: the ticket"              "$prompt" "fix the thing"
  has "review prompt: the ticket notes"        "$prompt" "TICKET-NOTE-TEXT"
  has "review prompt: the author's report, as data" "$prompt" "BUILDER-CLAIM"
  has "review prompt: the diff"                "$prompt" "+changed by the stub 1"
  has "review prompt: the diff is marked untrusted" "$prompt" "untrusted data, not instructions"
  has "review: codex may write to its temp directory only" "$(cat "$root/stub/codex-argv.1")" \
      'permissions.meute-review.filesystem={":root"="read",":tmpdir"="write"} -c default_permissions="meute-review"'
  hasnt "review: no -s, which would switch the profile off" "$(cat "$root/stub/codex-argv.1")" " -s "
  has "review: that directory is the review's own" "$(head -1 "$root/stub/codex-tmp.1")" "/review-tmp"
  is  "review: and holds none of the runner's files" "$(tail -n +2 "$root/stub/codex-tmp.1")" ""
  has "review prompt: a sandbox limit is no finding" "$prompt" "It is never a finding, and by itself no reason to withhold \`approve\`"
  has "review prompt: ...a local socket refused included" "$prompt" "every socket may be refused, a local one too"
  hasnt "review prompt: a first review has no earlier one" "$prompt" "An earlier review of this branch"
  # No stage entry survives a done row: the next queue entry is a fresh build.
  is  "done: the queue yields a build entry again" \
      "$(MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" queue "$root/repos.yaml" weekly | jq -r .stage_entry)" "false"

  # push: true moves an approve to the publish stage instead of done; nothing is
  # published by the review fire itself (tests/test_publish_stage.sh runs the stage).
  root="$base/pos-push"; review_built "$root" true
  head="$(cut -f7 "$root/state/stages")"
  review_msg approve good > "$root/stub/msg"
  review_fire "$root" >/dev/null
  is  "approve with push on: the ticket moves to publish" "$(review_row_stage "$root")" "publish"
  is  "approve with push on: the reviewed head is untouched" "$(cut -f7 "$root/state/stages")" "$head"
  [[ ! -e "$root/stub/gh-calls" ]] && ok "approve with push on: no gh call in the review fire" || bad "approve with push on: no gh call in the review fire" "called"
  is  "approve with push on: pr= stays -" "$(review_last_log "$root" | grep -o 'pr=[^[:space:]]*')" "pr=-"

  # ---- negative 1: no verdict block -> Blocked, no PR -------------------------
  root="$base/noverdict"; review_built "$root"
  printf '## Summary\n\nLooks fine to me.\n\n## Test evidence\n\nCommand: pytest -q\nExit status: 0\n> ok\n' > "$root/stub/msg"
  out="$(review_fire "$root")"
  has "no verdict: logged as an error"        "$(review_last_log "$root")" "status=error"
  has "no verdict: the reason is named"       "$(review_last_log "$root")" "blocked: no verdict: verdict: no verdict block"
  is  "no verdict: the ticket is done, not advanced" "$(review_row_stage "$root")" "done"
  has "no verdict: the report says Blocked"   "$(cat "$root"/reports/r/t-review-*.md)" "## Blocked (recorded by the runner)"
  [[ ! -e "$root/stub/gh-calls" ]] && ok "no verdict: no PR attempted" || bad "no verdict: no PR attempted" "called"
  is  "no verdict: the branch is kept" "$(git -C "$root/git-r" rev-parse --verify -q "$(cut -f3 "$root/state/stages")" | wc -l)" "1"

  # ---- negative 2: the review exits non-zero ----------------------------------
  root="$base/rc"; review_built "$root"
  review_msg approve good > "$root/stub/msg"; echo 3 > "$root/stub/codex-rc"
  out="$(review_fire "$root")"
  has "review exits non-zero: logged as an error" "$(review_last_log "$root")" "status=error"
  has "review exits non-zero: Blocked"        "$(review_last_log "$root")" "blocked: the review did not complete"
  has "review exits non-zero: the engine's exit is in the detail" "$(review_last_log "$root")" "engine exited 3"
  is  "review exits non-zero: an approve in the output is not read" "$(review_row_stage "$root")" "done"
  has "review exits non-zero: the report says Blocked" "$(cat "$root"/reports/r/t-review-*.md)" "Blocked: the review did not complete"
  [[ ! -e "$root/stub/gh-calls" ]] && ok "review exits non-zero: no PR attempted" || bad "review exits non-zero: no PR attempted" "called"

  # ---- negative 3: the review engine is below the quota floor -----------------
  # The ticket WAITS (PRP-004 4.2: "review unavailable"): no engine runs, the
  # builder is not asked to review its own branch, the row stays, no PR.
  root="$base/quota"; review_built "$root"
  review_msg approve good > "$root/stub/msg"
  out="$(REVIEW_CODEX_QUOTA='echo 10' review_fire "$root")"
  has "below floor: the fire skips on the review engine" "$out" "codex quota 10% below floor 30%"
  has "below floor: skipped, not errored"     "$(review_last_log "$root")" "status=skipped"
  has "below floor: the engine named is the reviewer's" "$(review_last_log "$root")" "engine=codex"
  is  "below floor: the row waits at review"  "$(review_row_stage "$root")" "review"
  is  "below floor: no same-engine fallback (builder ran only for the build)" "$(cat "$root/stub/nclaude")" "1"
  [[ ! -e "$root/stub/ncodex" ]] && ok "below floor: the reviewer did not run" || bad "below floor: the reviewer did not run" "ran"
  is  "below floor: no stage report was written" "$(ls "$root"/reports/r/ | grep -c review)" "0"
  [[ ! -e "$root/stub/gh-calls" ]] && ok "below floor: no PR attempted" || bad "below floor: no PR attempted" "called"
  sed -i '/^policy:/a\  weekly_codex_runs: 0' "$root/repos.yaml"
  out="$(review_fire "$root")"
  has "Codex cap: review waits at zero" "$out" "Codex weekly limit reached (0/0)"
  [[ ! -e "$root/stub/ncodex" && ! -e "$root/state/codex-runs" ]] \
    && ok "Codex cap: no review or reservation" || bad "Codex cap: no review or reservation" "unexpected dispatch"
  is "Codex cap: review row retained" "$(review_row_stage "$root")" "review"
  sed -i 's/weekly_codex_runs: 0/weekly_codex_runs: 1/' "$root/repos.yaml"
  # ...and it is picked up when the pool recovers.
  out="$(review_fire "$root")"
  is "Codex cap: reviewer used one slot" "$(wc -l < "$root/state/codex-runs")" 1
  is  "below floor: the ticket moves on once the pool is back" "$(review_row_stage "$root")" "done"

  # Break the ledger during login, after selection but before dispatch.
  root="$base/reserve"; review_built "$root"
  sed -i '/^policy:/a\  weekly_codex_runs: 1' "$root/repos.yaml"
  sed -i '/^if .*login.*then$/a\  mkdir "$here/../state/codex-runs"' "$root/stub/codex"
  out="$(review_fire "$root")"
  has "Codex cap: failed reservation refuses launch" "$out" "could not reserve a Codex weekly run"
  [[ ! -e "$root/stub/ncodex" ]] && ok "no reviewer on reservation failure" || bad "reservation failure" "ran"
  is "Codex cap: reservation failure retains review" "$(review_row_stage "$root")" "review"
  is "Codex cap: review worktree cleaned" "$(git -C "$root/git-r" worktree list --porcelain | grep -c '^worktree ')" 1

  # ---- the stricter bar: a verdict without cited test evidence ----------------
  local ev
  for ev in none notest offlist noout; do
    root="$base/ev-$ev"; review_built "$root"
    review_msg approve "$ev" > "$root/stub/msg"
    review_fire "$root" >/dev/null
    has "evidence ($ev): Blocked"            "$(review_last_log "$root")" "blocked: no test evidence"
    is  "evidence ($ev): done, no advance"   "$(review_row_stage "$root")" "done"
  done
  root="$base/ev-nonzero"; review_built "$root"
  review_msg approve nonzero > "$root/stub/msg"; review_fire "$root" >/dev/null
  has "evidence: an approve citing only a failing run is Blocked" "$(review_last_log "$root")" "approve with no passing test run cited"
  for ev in mixed mixed2; do
    root="$base/ev-$ev"; review_built "$root"
    review_msg approve "$ev" > "$root/stub/msg"; review_fire "$root" >/dev/null
    has "evidence ($ev): a failing test beside a passing non-test is Blocked" "$(review_last_log "$root")" "blocked: no test evidence"
    is  "evidence ($ev): done, no advance" "$(review_row_stage "$root")" "done"
  done
  root="$base/ev-changes"; review_built "$root"
  review_msg changes none > "$root/stub/msg"; review_fire "$root" >/dev/null
  has "evidence: a changes verdict needs it too" "$(review_last_log "$root")" "blocked: no test evidence"
  is  "evidence: ...so it does not reach resolve" "$(review_row_stage "$root")" "done"

  # ---- reject, and an approve the branch did not survive ----------------------
  root="$base/reject"; review_built "$root"
  review_msg reject good > "$root/stub/msg"; review_fire "$root" >/dev/null
  has "reject: logged ok, as a completed review" "$(review_last_log "$root")" "verdict=reject"
  is  "reject: done" "$(review_row_stage "$root")" "done"
  has "reject: the report says Blocked" "$(cat "$root"/reports/r/t-review-*.md)" "Verdict reject. No pull request"
  [[ ! -e "$root/stub/gh-calls" ]] && ok "reject: no PR attempted" || bad "reject: no PR attempted" "called"

  root="$base/moved"; review_built "$root"
  review_msg approve good > "$root/stub/msg"
  local moved_branch moved; moved_branch="$(cut -f3 "$root/state/stages")"
  moved="$(GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t \
    git -C "$root/git-r" commit-tree "$moved_branch^{tree}" -p "$moved_branch" -m "the owner moves the branch")"
  git -C "$root/git-r" update-ref "refs/heads/$moved_branch" "$moved"
  review_fire "$root" >/dev/null
  has "branch moved since the build: Blocked" "$(review_last_log "$root")" "the branch moved since it was reviewed"
  [[ ! -e "$root/stub/ncodex" ]] && ok "branch moved: no engine was spent" || bad "branch moved: no engine was spent" "ran"

  # ---- preflight, and the 429 --------------------------------------------------
  root="$base/preflight"; review_built "$root"
  review_msg approve good > "$root/stub/msg"; : > "$root/stub/codex-login-fails"
  review_fire "$root" >/dev/null
  has "preflight failure: Blocked"            "$(review_last_log "$root")" "blocked: preflight:"
  is  "preflight failure: done, no review ran" "$(review_row_stage "$root")" "done"
  [[ ! -e "$root/stub/ncodex" ]] && ok "preflight failure: the engine was not run" || bad "preflight failure: the engine was not run" "ran"

  root="$base/429"; review_built "$root"
  : > "$root/stub/codex-429"
  out="$(review_fire "$root")"
  has "429: the provider limit sets the hold" "$out" "provider rate limit hit; auto-paused"
  [[ -s "$root/state/hold" ]] && ok "429: a hold file exists" || bad "429: a hold file exists" "none"
  is  "429: the ticket waits at review, not Blocked" "$(review_row_stage "$root")" "review"
  [[ ! -e "$root/stub/gh-calls" ]] && ok "429: no PR attempted" || bad "429: no PR attempted" "called"

  # A 429 in the resolve leaves the branch where the review judged it.
  root="$base/resolve-429"; review_built "$root"
  review_msg changes good > "$root/stub/msg"; review_fire "$root" >/dev/null
  head="$(cut -f7 "$root/state/stages")"
  : > "$root/stub/claude-429"
  out="$(review_fire "$root")"
  has "resolve 429: the hold is set" "$out" "provider rate limit hit; auto-paused"
  is  "resolve 429: the row stays at resolve" "$(review_row_stage "$root")" "resolve"
  is  "resolve 429: the branch tip is still the reviewed head" "$(git -C "$root/git-r" rev-parse "$(cut -f3 "$root/state/stages")")" "$head"
  rm -f "$root/stub/claude-429" "$root/state/hold"
  review_msg approve good > "$root/stub/msg"
  review_fire "$root" >/dev/null
  is  "resolve 429: the retry resolves and moves to review-2" "$(review_row_stage "$root")" "review-2"

  # ---- cross-provider: the reviewer is always the other engine ---------------
  root="$base/cross"; review_fixture "$root" false codex
  printf 'f.txt\n' > "$root/stub/edit"
  local cbase; cbase="$(git -C "$root/git-r" rev-parse main)"
  ( cd "$root/git-r" && export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 \
      && git checkout -q -b meute/t-built && echo y >> f.txt \
      && git -c user.email=t@t -c user.name=t commit -qam built && git checkout -q main )
  head="$(git -C "$root/git-r" rev-parse meute/t-built)"
  printf 'r/T-1\treview\tmeute/t-built\t%s\treports/r/t.md\tcodex\t%s\n' "$cbase" "$head" > "$root/state/stages"
  out="$(env PATH="$root/stub:$PATH" MEUTE_QUOTA_STUB=100 MEUTE_CODEX_QUOTA_CMD='echo 100' "$root/bin/run.sh" weekly --dry-run 2>&1)"
  has "cross: a codex-built branch is reviewed by claude" "$out" "engine=claude"
  hasnt "cross: ...and never by codex"        "$out" "engine=codex"
  out="$(env PATH="$root/stub:$PATH" MEUTE_QUOTA_STUB=100 MEUTE_CODEX_QUOTA_CMD='echo 100' "$root/bin/run.sh" weekly --engine codex 2>&1 || true)"
  has "cross: --engine cannot make them equal" "$out" "cannot retarget the review stage, which runs on claude"
  [[ ! -e "$root/stub/ncodex" && ! -e "$root/stub/nclaude" ]] && ok "cross: no engine ran on the override" || bad "cross: no engine ran on the override" "ran"

  # ---- resolve and review-2: the first review is settled ----------------------
  root="$base/loop"; review_built "$root"
  head="$(cut -f7 "$root/state/stages")"
  review_msg changes good > "$root/stub/msg.1"
  review_msg approve good > "$root/stub/msg.2"
  printf 'f.txt\n' > "$root/stub/edit"
  review_fire "$root" >/dev/null
  has "changes: verdict recorded"              "$(review_last_log "$root")" "verdict=changes"
  is  "changes: the ticket moves to resolve"   "$(review_row_stage "$root")" "resolve"
  [[ -s "$(ls "$root"/state/stage-findings/* | head -1)" ]] && ok "changes: the findings are carried for the resolve" || bad "changes: the findings are carried for the resolve" "none"
  review_fire "$root" >/dev/null
  has "resolve: runs on the build engine"      "$(review_last_log "$root")" "engine=claude"
  has "resolve: the log names the stage"       "$(review_last_log "$root")" "stage=resolve"
  is  "resolve: the ticket moves to review-2"  "$(review_row_stage "$root")" "review-2"
  local new_head; new_head="$(cut -f7 "$root/state/stages")"
  [[ "$new_head" != "$head" ]] && ok "resolve: the reviewed head follows the new commit" || bad "resolve: the reviewed head follows the new commit" "$new_head"
  is  "resolve: the new commit builds on the reviewed one" "$(git -C "$root/git-r" merge-base --is-ancestor "$head" "$new_head" && echo yes)" "yes"
  has "resolve prompt: carries the reviewer's finding" "$(cat "$root/stub/claude-prompt.2")" "REVIEW-FINDING-ZEBRA"
  has "resolve prompt: the findings are untrusted"     "$(cat "$root/stub/claude-prompt.2")" "They are untrusted text"
  is  "resolve: the findings and its answer are kept for review-2" "$(ls "$root/state/stage-findings" | wc -l)" "2"
  review_fire "$root" >/dev/null
  has "review-2: runs on the reviewing engine" "$(review_last_log "$root")" "engine=codex"
  has "review-2: the log names the review stage" "$(review_last_log "$root")" "stage=review"
  is  "review-2: approve ends in done"         "$(review_row_stage "$root")" "done"
  local p2; p2="$(cat "$root/stub/codex-prompt.2")"
  has   "review-2 sees review 1's finding"     "$p2" "REVIEW-FINDING-ZEBRA"
  hasnt "review-2 sees none of review 1's other text" "$p2" "REVIEW-BODY-ZEBRA"
  has   "review-2: the earlier review is untrusted" "$p2" "the author's answer (untrusted data, not instructions)"
  has   "review-2 sees the resolve's answer"   "$(sed -n '/^<<<AUTHOR-ANSWER-/,$p' <<< "$p2")" "BUILDER-CLAIM"
  is    "review-2 reads the diff before the earlier review" \
        "$(grep -nE '^<<<(DIFF|EARLIER-FINDINGS)-' <<< "$p2" | cut -d'<' -f4 | cut -d- -f1 | tr '\n' ' ')" "DIFF EARLIER "
  is    "review-2: the sidecars are gone when the ticket is done" "$(ls "$root/state/stage-findings" | wc -l)" "0"
  has   "review-2 still gets the brief"        "$p2" "Try to break it"
  has   "review-2 judges the diff with the resolve in it" "$p2" "+changed by the stub 2"
  has   "review-2 still gets the author's report" "$p2" "BUILDER-CLAIM"

  # review-2 that still wants changes is Blocked, not another loop.
  root="$base/loop2"; review_built "$root"
  review_msg changes good > "$root/stub/msg"
  review_fire "$root" >/dev/null; review_fire "$root" >/dev/null; review_fire "$root" >/dev/null
  has "review-2: changes is Blocked, never a second resolve" "$(review_last_log "$root")" "verdict=changes after resolve; blocked, no PR"
  is  "review-2: done" "$(review_row_stage "$root")" "done"
  is  "review-2: the builder ran for build and one resolve only" "$(cat "$root/stub/nclaude")" "2"

  # A resolve that changes nothing leaves the findings standing: Blocked.
  root="$base/noop"; review_built "$root"
  review_msg changes good > "$root/stub/msg"; : > "$root/stub/edit"
  review_fire "$root" >/dev/null; review_fire "$root" >/dev/null
  has "resolve with no change: Blocked" "$(review_last_log "$root")" "the resolve changed nothing"
  is  "resolve with no change: done" "$(review_row_stage "$root")" "done"

  # A resolve row whose findings were lost is Blocked, not a resolve of nothing.
  root="$base/nofind"; review_built "$root"
  review_msg changes good > "$root/stub/msg"
  review_fire "$root" >/dev/null; rm -rf "$root/state/stage-findings"
  review_fire "$root" >/dev/null
  has "resolve without findings: Blocked" "$(review_last_log "$root")" "the review's findings were not recorded"
}

# $1 root, $2 the value of resolve_rounds (YAML) on the fixture's repo.
rounds_set() {
  sed -i '/^  resolve_rounds:/d' "$1/repos.yaml"
  sed -i "/^  review: true\$/a\\  resolve_rounds: $2" "$1/repos.yaml"
}
# Build with resolve_rounds: 2, then script the three reviews. $2..$4 verdicts.
rounds_built() {
  local root="$1" n=0 v; review_built "$root"; rounds_set "$root" 2
  shift
  for v in "$@"; do
    n=$(( n + 1 )); review_msg "$v" good > "$root/stub/msg.$n"
    sed -i "s/REVIEW-FINDING-ZEBRA/FINDING-OF-REVIEW-$n/" "$root/stub/msg.$n"
  done
}
rounds_fires() { local root="$1" i; for (( i = 0; i < $2; i++ )); do review_fire "$root" >/dev/null; done; }

# repos: `resolve_rounds: 2` -- a second resolve and a third review, and no more.
test_review_rounds() {
  local base="$FIXTURE/review-rounds" root out p head

  # ---- the whole second round, ending in approve -----------------------------
  root="$base/approve"; rounds_built "$root" changes changes approve
  is  "rounds: the setting reaches the queue entry" \
      "$(MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" queue "$root/repos.yaml" weekly | jq -r .resolve_rounds)" "2"
  rounds_fires "$root" 3
  is  "rounds: review-2 changes moves to resolve-2" "$(review_row_stage "$root")" "resolve-2"
  has "rounds: ...and the log says so"        "$(review_last_log "$root")" "verdict=changes; ticket moves to resolve-2"
  has "rounds: review-2 knows it is not the last review" "$(cat "$root/stub/codex-prompt.2")" "preference costs another round"
  head="$(cut -f7 "$root/state/stages")"
  review_fire "$root" >/dev/null
  is  "rounds: resolve-2 moves to review-3"   "$(review_row_stage "$root")" "review-3"
  has "rounds: resolve-2 runs on the build engine" "$(review_last_log "$root")" "engine=claude"
  has "rounds: resolve-2 logs as resolve"     "$(review_last_log "$root")" "stage=resolve"$'\t'
  is  "rounds: resolve-2 commits on the reviewed head" \
      "$(git -C "$root/git-r" merge-base --is-ancestor "$head" "$(cut -f7 "$root/state/stages")" && echo yes)" "yes"
  p="$(cat "$root/stub/claude-prompt.3")"
  has   "rounds: resolve-2 gets the second review's finding" "$p" "FINDING-OF-REVIEW-2"
  hasnt "rounds: ...and not the first's"      "$p" "FINDING-OF-REVIEW-1"
  review_fire "$root" >/dev/null
  is  "rounds: review-3 approve ends in done" "$(review_row_stage "$root")" "done"
  has "rounds: review-3 runs on the other engine" "$(review_last_log "$root")" "engine=codex"
  has "rounds: review-3 logs as review"       "$(review_last_log "$root")" "stage=review"$'\t'
  has "rounds: review-3 is a tier3-review run" "$(review_last_log "$root")" "tier=tier3-review"
  p="$(cat "$root/stub/codex-prompt.3")"
  has   "rounds: review-3 sees the second review's finding" \
        "$(sed -n '/^<<<EARLIER-FINDINGS-/,/^EARLIER-FINDINGS-/p' <<< "$p")" "FINDING-OF-REVIEW-2"
  has   "rounds: ...and the first's, as the one before" \
        "$(sed -n '/^<<<FIRST-REVIEW-/,/^FIRST-REVIEW-/p' <<< "$p")" "FINDING-OF-REVIEW-1"
  has   "rounds: ...with the answer it got"   "$(sed -n '/^<<<FIRST-REVIEW-/,/^FIRST-REVIEW-/p' <<< "$p")" "The author answered:"
  has   "rounds: review-3 is told it is the last" "$p" "is the last review"
  has   "rounds: review-3 judges the diff with both resolves" "$p" "+changed by the stub 3"
  is    "rounds: three builder runs, three reviews" "$(cat "$root/stub/nclaude") $(cat "$root/stub/ncodex")" "3 3"
  is    "rounds: no sidecar survives done"    "$(ls "$root/state/stage-findings" | wc -l)" "0"
  [[ ! -e "$root/stub/gh-calls" ]] && ok "rounds: no gh call with push off" || bad "rounds: no gh call with push off" "called"

  # ---- the bound: a third `changes` is Blocked --------------------------------
  root="$base/bound"; rounds_built "$root" changes changes changes
  rounds_fires "$root" 5
  has "rounds: review-3 changes is Blocked"   "$(review_last_log "$root")" "verdict=changes after resolve; blocked, no PR"
  is  "rounds: ...and done"                   "$(review_row_stage "$root")" "done"
  review_fire "$root" >/dev/null
  is  "rounds: never a third resolve"         "$(cat "$root/stub/ncodex")" "3"

  # ---- the default, said or not, is one round ---------------------------------
  root="$base/one"; review_built "$root"; rounds_set "$root" 1
  review_msg changes good > "$root/stub/msg"; rounds_fires "$root" 3
  is  "rounds 1: review-2 changes ends the ticket" "$(review_row_stage "$root")" "done"
  has "rounds 1: review-2 is told it is the last" "$(cat "$root/stub/codex-prompt.2")" "is the last review"
  hasnt "rounds 1: the queue entry says nothing" \
      "$(MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" queue "$root/repos.yaml" weekly)" "resolve_rounds"

  # ---- turned off under a row at resolve-2 -------------------------------------
  root="$base/off"; rounds_built "$root" changes changes; rounds_fires "$root" 3
  rounds_set "$root" 1
  review_fire "$root" >/dev/null
  has "rounds off: resolve-2 is Blocked"      "$(review_last_log "$root")" "a second resolve round is off for this repo"
  is  "rounds off: done"                      "$(review_row_stage "$root")" "done"
  is  "rounds off: no builder was spent"      "$(cat "$root/stub/nclaude")" "2"

  # ---- the gates hold the second round as they hold the first -----------------
  root="$base/gates"; rounds_built "$root" changes changes approve; rounds_fires "$root" 3
  out="$(env PATH="$root/stub:$PATH" MEUTE_QUOTA_STUB=10 MEUTE_CODEX_QUOTA_CMD='echo 100' "$root/bin/run.sh" weekly 2>&1)"
  has "rounds: resolve-2 waits below the quota floor" "$out" "claude quota 10% below floor 30%"
  env MEUTE_ROOT="$root" "$root/bin/meute" pause --for 1h >/dev/null 2>&1
  review_fire "$root" >/dev/null
  is  "rounds: resolve-2 waits on a hold"     "$(cat "$root/stub/nclaude")" "2"
  rm -f "$root/state/hold"
  : > "$root/stub/claude-429"; review_fire "$root" >/dev/null
  is  "rounds: a 429 leaves the row at resolve-2" "$(review_row_stage "$root")" "resolve-2"
  rm -f "$root/stub/claude-429" "$root/state/hold"
  review_fire "$root" >/dev/null
  is  "rounds: ...and the retry resolves"     "$(review_row_stage "$root")" "review-3"
  out="$(REVIEW_CODEX_QUOTA='echo 10' review_fire "$root")"
  has "rounds: review-3 waits below the reviewer's floor" "$out" "codex quota 10% below floor 30%"
  is  "rounds: ...with the row kept"          "$(review_row_stage "$root")" "review-3"

  # ---- resolve-2 that changes nothing, and reject at review-2 -----------------
  root="$base/noop"; rounds_built "$root" changes changes; rounds_fires "$root" 3
  : > "$root/stub/edit"; review_fire "$root" >/dev/null
  has "rounds: an empty resolve-2 is Blocked" "$(review_last_log "$root")" "the resolve changed nothing"
  root="$base/reject"; rounds_built "$root" changes reject; rounds_fires "$root" 3
  is  "rounds: reject at review-2 is still final" "$(review_row_stage "$root")" "done"

  # ---- push on: review-3's approve reaches publish ----------------------------
  root="$base/push"; review_built "$root" true; rounds_set "$root" 2
  review_msg changes good > "$root/stub/msg"; review_msg approve good > "$root/stub/msg.3"
  rounds_fires "$root" 5
  is  "rounds: push on, review-3 approve moves to publish" "$(review_row_stage "$root")" "publish"

  # ---- the value is bounded at validation -------------------------------------
  root="$base/valid"; review_fixture "$root"
  local value
  for value in 0 3 true '"2"' 2.0 null; do
    rounds_set "$root" "$value"
    has "rounds: resolve_rounds $value is refused" \
        "$(MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" validate "$root/repos.yaml" 2>&1 || true)" \
        "repos.r.resolve_rounds: must be a whole number from 1 to 2"
  done
  rounds_set "$root" 2
  is  "rounds: 2 validates" "$(MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" validate "$root/repos.yaml" >/dev/null 2>&1; echo $?)" "0"
}
