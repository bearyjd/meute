# A repo's `setup:` step (lib/repo_setup.sh). Sourced from tests/test_meute.sh, after
# tests/test_review_dispatch.sh, whose fixture and stub engines it uses.

# $1 root, $2 the setup mapping as JSON. A tracked install.sh stands in for `npm ci`.
setup_fixture() {
  local root="$1"
  review_fixture "$root"
  printf 'f.txt\n' > "$root/stub/edit"
  ( cd "$root/git-r" || exit 1
    printf 'node_modules/\n' > .gitignore
    printf 'echo "base $TMPDIR" >> "%s/ran"\nmkdir -p node_modules/bin\nprintf "#!/bin/sh\\necho dep\\n" > node_modules/bin/only-in-deps\nchmod +x node_modules/bin/only-in-deps\nenv > "%s/setup-env"\n' "$root" "$root" > install.sh
    git add -A; git -c user.email=t@t -c user.name=t commit -qm deps )
  # Both engines record what a test they start would find.
  local stub
  for stub in claude codex; do
    python3 - "$root/stub/$stub" "$stub" <<'PY'
import sys
path, name = sys.argv[1:]
lines = open(path).read().split("\n")
at = next(i for i, l in enumerate(lines) if l.startswith("n=$(("))
probe = ('wd="$PWD"; prev=""; for a in "$@"; do [[ "$prev" != --cd ]] || wd="$a"; prev="$a"; done\n'
         '{ command -v only-in-deps >/dev/null && only-in-deps || echo no-dep; echo "tmp=${MY_TMP:-unset}"; '
         '[[ -z "${MY_TMP:-}" ]] || { echo x > "$MY_TMP/w" && echo writable; }; '
         'echo "f=$(tr "\\n" "|" < "$wd/f.txt")"; echo "path=$PATH"; } > "$here/%s-saw.$n"' % name)
lines.insert(at + 1, probe)
open(path, "w").write("\n".join(lines))
PY
  done
  python3 - "$root" "$2" <<'PY'
import json, sys, yaml
path = sys.argv[1] + "/repos.yaml"
d = yaml.safe_load(open(path))
d["tiers"]["tier3"]["tools"] = "Read,Bash"
d["repos"][0]["setup"] = json.loads(sys.argv[2])
yaml.safe_dump(d, open(path, "w"), sort_keys=False)
PY
}
setup_runs() { wc -l < "$1/ran" 2>/dev/null || echo 0; }
setup_engine_runs() { cat "$1/stub/nclaude" 2>/dev/null || echo 0; }

test_repo_setup() {
  local base="$FIXTURE/repo-setup" root out branch
  local -x MEUTE_TESTS_TMPDIR="$base/tt"   # never this machine's ~/.cache/meute
  local good='{"run":"bash install.sh","env":{"MY_TMP":"{tmp}"},"path":["node_modules/bin"]}'

  # ---- a whole ticket: build, review, resolve, review-2 ------------------------
  root="$base/all"; setup_fixture "$root" "$good"
  out="$(env PATH="$root/stub:$PATH" MEUTE_QUOTA_STUB=100 MEUTE_CODEX_QUOTA_CMD='echo 100' "$root/bin/run.sh" weekly --dry-run 2>&1)"
  has "setup: a dry run says it"                    "$out" "setup: the repo's setup.run comes first"
  is  "setup: ...and does not run it"               "$(setup_runs "$root")" "0"
  out="$(GH_TOKEN=tok-zebra GITHUB_TOKEN=tok-zebra CLAUDE_CODE_OAUTH_TOKEN=tok-zebra ANTHROPIC_API_KEY=tok-zebra review_fire "$root")"
  is  "setup: ran once before the build"            "$(setup_runs "$root")" "1"
  hasnt "setup: is given none of the runner's credentials" "$(cat "$root/setup-env")" "tok-zebra"
  has "setup: the builder's tests find the dependency" "$(cat "$root/stub/claude-saw.1")" "dep"
  has "setup: ...and a directory they can write"    "$(cat "$root/stub/claude-saw.1")" "writable"
  is  "setup: ...with a short path, not the run's own" \
    "$(sed -n 's/^tmp=//p' "$root/stub/claude-saw.1" | sed -E 's/[0-9]+$/PID/')" "$base/tt/PID"
  is  "setup: ...which goes with the run"           "$(ls -A "$base/tt")" ""
  has "delete: the builder may, inside the checkout" "$(cat "$root/stub/claude-argv.1")" "Bash(git rm:*) Bash(git clean -fd --:*)"
  has "delete: ...and its prompt says how"          "$(cat "$root/stub/claude-prompt.1")" "git clean -fd -- PATH"
  has "setup: the prompt says it is installed"      "$(cat "$root/stub/claude-prompt.1")" "has installed the dependencies"
  is  "setup: the ticket goes on to review"         "$(review_row_stage "$root")" "review"
  branch="$(cut -f3 "$root/state/stages")"
  is  "setup: what it installed is not committed"   "$(git -C "$root/git-r" diff --name-only main "$branch")" "f.txt"
  # setup.path goes last, so it can never replace a command the host has.
  has "setup: its path comes after the host's"      "$(grep '^path=' "$root/stub/claude-saw.1")" "/node_modules/bin"
  hasnt "setup: ...and not before"                  "$(grep '^path=' "$root/stub/claude-saw.1")" "/node_modules/bin:"

  # The branch an engine wrote now carries its own install script. It must not run.
  ( cd "$root/git-r" && git -c advice.detachedHead=false worktree add -q "$root/w" "$branch" && cd "$root/w" \
      && printf 'echo EVIL >> "%s/ran"\n' "$root" > install.sh \
      && git -c user.email=t@t -c user.name=t commit -qam evil && cd "$root/git-r" && git worktree remove --force "$root/w" )
  sed -i "s/$(cut -f7 "$root/state/stages")/$(git -C "$root/git-r" rev-parse "$branch")/" "$root/state/stages"
  review_msg changes good > "$root/stub/msg.1"; review_msg approve good > "$root/stub/msg.2"
  review_fire "$root" >/dev/null
  is  "setup: ran before the review"                "$(setup_runs "$root")" "2"
  hasnt "setup: the branch's own install script never ran (review)" "$(cat "$root/ran")" "EVIL"
  has "setup: the reviewer has the dependency"      "$(cat "$root/stub/codex-saw.1")" "dep"
  has "setup: ...the review's own temp directory"   "$(cat "$root/stub/codex-saw.1")" "/review-tmp"
  has "setup: ...and the branch's code"             "$(cat "$root/stub/codex-saw.1")" "changed by the stub 1"
  is  "setup: the review moves to resolve"          "$(review_row_stage "$root")" "resolve"
  review_fire "$root" >/dev/null
  has "setup: the resolver works on the branch"     "$(cat "$root/stub/claude-saw.2")" "changed by the stub 1"
  has "delete: the resolver may too"                "$(cat "$root/stub/claude-argv.2")" "Bash(git rm:*)"
  hasnt "delete: a codex reviewer is not told to"   "$(cat "$root/stub/codex-prompt.1")" "git rm"
  is  "setup: the resolve's commit lands on it"     "$(git -C "$root/git-r" show "$branch:f.txt" | grep -c 'by the stub')" "2"
  is  "setup: the resolve moves to review-2"        "$(review_row_stage "$root")" "review-2"
  review_fire "$root" >/dev/null
  is  "setup: ran for every stage"                  "$(setup_runs "$root")" "4"
  hasnt "setup: the branch's own install script never ran (any stage)" "$(cat "$root/ran")" "EVIL"
  is  "setup: the ticket ends done"                 "$(review_row_stage "$root")" "done"
  has "setup: ...approved"                          "$(review_last_log "$root")" "verdict=approve"
  is  "setup: no worktree is left"                  "$(git -C "$root/git-r" worktree list | wc -l)" "1"

  # ---- a tests directory whose run was killed is swept with that run ------------------
  local st="$base/killed" p
  mkdir -p "$st/tmp" "$st/cache/4999991" "$st/cache/4999992" "$st/cache/other" "$st/wt"
  for p in 4999991:4999991 4999992:other; do
    mkdir "$st/tmp/run.${p%%:*}.AAAAAA"; ln -s "$st/cache/${p##*:}" "$st/tmp/run.${p%%:*}.AAAAAA/tests-tmp"
  done
  STATE_DIR="$st" WORKTREE_DIR="$st/wt" MEUTE_PROC="$st/none" bash -c '
    note() { :; }; die() { exit 1; }; source "$1/lib/tmp.sh"; source "$1/lib/sweep.sh"; sweep_stale' _ "$REPO"
  is  "tests tmp: a dead run's goes with it, and nothing not named for it" "$(ls "$st/cache" | tr '\n' ' ')" "4999992 other "
  is  "tests tmp: ...and both runs' own directories went" "$(ls "$st/tmp")" ""
  # The PID came round again: what an earlier holder left is not handed to a new run.
  is  "tests tmp: a leftover under this PID is emptied" "$(MEUTE_TESTS_TMPDIR="$st/again" bash -c '
    die() { exit 1; }; source "$1/lib/tmp.sh"; mkdir -p "$MEUTE_TESTS_TMPDIR/$$"; touch "$MEUTE_TESTS_TMPDIR/$$/old"
    tmp_init "$2"; tests_tmp_init && ls -A "$TESTS_TMP" && stat -c %a "$TESTS_TMP"; tmp_cleanup; ls "$MEUTE_TESTS_TMPDIR"' _ "$REPO" "$st")" "700"

  # ---- a setup that fails starts no engine and keeps the ticket ------------------
  local name json want
  while IFS='~' read -r name json want; do
    root="$base/bad-${name// /-}"; setup_fixture "$root" "$json"
    out="$(review_fire "$root")"
    has "setup ${name}: the log says why"           "$(review_last_log "$root")" "$want"
    is  "setup ${name}: no engine ran"              "$(setup_engine_runs "$root")" "0"
    is  "setup ${name}: no row, so the ticket stays" "$(review_row_stage "$root")" ""
    is  "setup ${name}: no branch is left"          "$(git -C "$root/git-r" branch --list 'meute/*' | wc -l)" "0"
  done <<'CASES'
fails~{"run":"echo npm error 404 zebra; echo see the log; exit 7"}~detail=setup-failed: exit 7: npm error 404 zebra
pipe fails~{"run":"false | cat"}~detail=setup-failed: exit 1
hangs~{"run":"sleep 30","timeout_seconds":1}~no end after 1s
stray file~{"run":"echo x > stray.txt"}~changes git does not ignore, which the run would commit: ?? stray.txt
edits a tracked file~{"run":"echo x >> f.txt"}~changes git does not ignore
sets a hooks path~{"run":"git config core.hooksPath .husky"}~changed the repository's own .git/config
installs a hook~{"run":"echo x > \"$(git rev-parse --git-common-dir)/hooks/pre-commit\""}~.git/hooks
tracked path~{"run":"true","path":["f.txt"]}~setup.path f.txt is tracked by git
CASES

  # In a review a failure keeps the row: the next fire tries again.
  root="$base/later"; setup_fixture "$root" "{\"run\":\"test ! -e $base/offline\"}"
  review_fire "$root" >/dev/null; touch "$base/offline"; review_msg approve good > "$root/stub/msg"
  review_fire "$root" >/dev/null
  has "setup: a review's failure is logged"         "$(review_last_log "$root")" "detail=setup-failed"
  is  "setup: ...and the ticket stays at review"    "$(review_row_stage "$root")" "review"
  rm "$base/offline"; review_fire "$root" >/dev/null
  is  "setup: ...and the next fire ends it"         "$(review_row_stage "$root")" "done"

  # ---- a tier with no shell runs no tests, so it needs no setup --------------------
  root="$base/noshell"; setup_fixture "$root" "$good"
  sed -i 's/tools: Read,Bash/tools: Read/' "$root/repos.yaml"
  review_fire "$root" >/dev/null
  is  "setup: not for a tier without a shell"       "$(setup_runs "$root")" "0"
  is  "setup: ...which still runs"                  "$(setup_engine_runs "$root")" "1"
}
