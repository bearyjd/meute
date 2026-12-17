# PRP-004 phase 4, piece R2: the opt-in `review:` key and the state/stages row
# a tier-3 build leaves behind. Sourced from tests/test_meute.sh, which
# supplies REPO, FIXTURE, the ok/bad/is/has helpers, validate() and p4_*.
# Nothing reads the row yet; these tests only pin what is written and when.

# One repo, one tier-3 task over a hand-written ticket, a stub claude that
# edits f.txt (or nothing). $2 is the repo's `review:` setting: true, false or
# absent. $3 is the ticket source: hand (repos.yaml, the default), machine
# (state/tickets.yaml, as `meute promote` writes it) or candidate (a
# requires_candidate_ticket task on a write-enabled tier).
stages_write_fixture() {
  local root="$1" review="$2" source="${3:-hand}"
  mkdir -p "$root"/{state,tasks,stub,git-r}
  ln -sfn "$REPO/lib" "$root/lib"; ln -sfn "$REPO/bin" "$root/bin"; ln -sfn "$REPO/contrib" "$root/contrib"
  printf 'Task {{REPO_NAME}} {{REPO_PATH}} {{FILE_BUDGET}} {{LENS}} {{REPORT_PATH}} {{DATE}} {{BRANCH}} {{TASK}} {{TIER}} {{REPO_SPEC}} {{ALLOWED_COMMANDS}} {{DEFAULT_BRANCH}} {{UPSTREAM}} {{ETIQUETTE}} {{ETIQUETTE_CONTENT}} {{TICKET_ID}} {{TICKET_TITLE}} {{TICKET_NOTES}}\n' > "$root/tasks/t.md"
  ( export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
    git init -q -b main "$root/git-r"; cd "$root/git-r" || exit 1
    echo x > f.txt; git add -A; git -c user.email=t@t -c user.name=t commit -qm init )
  cat > "$root/stub/claude" <<'STUB'
#!/usr/bin/env bash
if [[ "$1" == "auth" ]]; then printf '{"loggedIn":true,"subscriptionType":"max","authMethod":"stub"}\n'; exit 0; fi
here="$(dirname "${BASH_SOURCE[0]}")"
edit="$(cat "$here/edit")"
mode="$(cat "$here/mode" 2>/dev/null)"
if [[ "$mode" == commit-detach ]]; then
  printf 'committed by the stub\n' >> "$edit"
  git -c user.email=s@s -c user.name=s commit -qam 'the engine commits itself'
fi
[[ "$mode" != *detach ]] || git checkout -q --detach
[[ -z "$edit" ]] || printf 'changed by the stub\n' >> "$edit"
if [[ "$mode" == fail ]]; then
  jq -n '{is_error:true,result:"engine failed",total_cost_usd:0.01,num_turns:1}'; exit 1
fi
jq -n '{is_error:false,result:"## Summary\nstub ran",total_cost_usd:0.01,num_turns:1}'
STUB
  chmod +x "$root/stub/claude"
  python3 - "$root" "$review" "$source" <<'PY'
import sys, pathlib, yaml
root, review, source = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
repo = {"name": "r", "path": str(root / "git-r"), "spec": "fixture", "tasks": ["t"],
        "tickets": [{"id": "T-1", "title": "a ticket", "specced": True}]}
if review != "absent":
    repo["review"] = (review == "true")
task = {"tier": "tier3", "template": "tasks/t.md", "slots": ["weekly"],
        "requires_specced_ticket": True}
if source == "candidate":
    repo["tickets"][0]["specced"] = False
    task = {"tier": "tier3", "template": "tasks/t.md", "slots": ["weekly"],
            "requires_candidate_ticket": True}
if source == "machine":
    repo["tickets"] = []
    yaml.safe_dump({"tickets": {"r": [{"id": "T-1", "title": "a ticket", "specced": True}]}},
                   open(root / "state" / "tickets.yaml", "w"))
yaml.safe_dump({
    "version": 1,
    "defaults": {"engine": "claude", "model": "sonnet", "file_budget": 5, "timeout_seconds": 60},
    "policy": {"quota_floor_percent": 30, "community_share": 0.20,
               "tier3_max_in_flight": 3, "branch_prefix": "meute"},
    "tiers": {"tier3": {"tools": "Read", "permission_mode": "acceptEdits",
                        "writes_code": True, "network": "proxied"},
              "tier3-review": {"tools": "Read", "permission_mode": "dontAsk",
                               "writes_code": False, "network": "proxied"}},
    "tasks": {"t": task},
    "repos": [repo],
    "community": [],
}, open(root / "repos.yaml", "w"), sort_keys=False)
PY
}

stages_write_run() { # root edit-file-or-empty [mode]
  local root="$1"
  printf '%s\n' "$2" > "$root/stub/edit"
  printf '%s\n' "${3:-}" > "$root/stub/mode"
  env PATH="$root/stub:$PATH" MEUTE_QUOTA_STUB=100 "$root/bin/run.sh" weekly --repo r --task t 2>&1
}

# The log line minus what differs between two runs of the same build: the
# timestamp, the week and date, the commit hash and the duration.
stages_write_normal_log() {
  tail -1 "$1/state/log" | sed -E 's/^[^\t]+\t//; s/week=[0-9-]+/week=W/; s/[0-9]{4}-[0-9]{2}-[0-9]{2}/DATE/g; s/commit=[0-9a-f]+/commit=SHA/; s/dur=[0-9a-z]+/dur=D/'
}
# What origin/main (36a3f62) logs, prints and leaves in state/ for this
# fixture's build with no `review:` key, taken by running stages_write_fixture
# and stages_write_run against a checkout of that commit. Review off must
# reproduce all three.
STAGES_WRITE_MAIN_LOG="$(printf '%s\t' week=W slot=weekly status=ok kind=personal repo=r task=t tier=tier3 \
  lens=none engine=claude auth=stub/max branch=meute/t-DATE quota=100:stub quota_age=- budget=- \
  commit=SHA report=reports/r/t-DATE.md cost=0.01 turns=1 code=ok dur=D runtime=host image=- stage=-)pr=-"
STAGES_WRITE_MAIN_OUT="meute: ticket T-1 delivered on meute/t-DATE; retired from the queue"
STAGES_WRITE_MAIN_STATE=".lock,cursor,cursor.lock,lock-info,log,tmp"

test_stages_write() {
  local base="$FIXTURE/stages-write" out row

  # Validation: a repos: boolean, never fleet-wide, never community.
  local root="$base/val"; p4_fixture "$root"
  is  "review key: absent validates" "$(validate "$root/repos.yaml" "$root")" "ok: $root/repos.yaml"
  p4_reject "review key: must be a boolean" "$root" 'd["repos"][0]["review"] = "yes"' \
    "repos.netlens.review: must be true or false"
  p4_reject "review key: not a defaults key" "$root" 'd["defaults"]["review"] = True' \
    "defaults.review: set per repo, not in defaults"
  p4_reject "review key: community entries reject it" "$root" 'd["community"][0]["review"] = True' \
    "community.upstream.review: only repos: entries may set review"
  p4_reject "review key: community entries reject false too" "$root" 'd["community"][0]["review"] = False' \
    "community.upstream.review: only repos: entries may set review"
  yaml_edit "$root/repos.yaml" "$root/ok.yaml" 'd["repos"][0]["review"] = True'
  is  "review key: true validates on a repo" "$(validate "$root/ok.yaml" "$root")" "ok: $root/ok.yaml"
  is  "review key: resolves onto the entry" \
      "$(MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" queue "$root/ok.yaml" weekly | jq -sr 'map(select(.repo=="netlens" and .ticket_id=="NL-14"))[0].review')" "true"
  is  "review key: the queue entry carries no review field when absent (as on main)" \
      "$(MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" queue "$root/repos.yaml" weekly | jq -sr 'map(select(.repo=="netlens" and .ticket_id=="NL-14"))[0] | has("review")')" "false"
  yaml_edit "$root/repos.yaml" "$root/off.yaml" 'd["repos"][0]["review"] = False'
  is  "review key: ...nor when false" \
      "$(MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" queue "$root/off.yaml" weekly | jq -sr 'map(select(.repo=="netlens" and .ticket_id=="NL-14"))[0] | has("review")')" "false"
  p4_reject "review key: not a task key" "$root" 'd["tasks"][list(d["tasks"])[0]]["review"] = True' \
    ".review: set per repo, in a repos: entry"
  p4_reject "review key: not a tier key" "$root" 'd["tiers"]["tier3"]["review"] = True' \
    "tiers.tier3.review: set per repo, in a repos: entry"
  p4_reject "review key: true needs the review tier" "$root" \
    'd["repos"][0]["review"] = True; del d["tiers"]["tier3-review"]' \
    "tiers.tier3-review: required when a repos: entry sets review: true"
  yaml_edit "$root/repos.yaml" "$root/ok2.yaml" 'del d["tiers"]["tier3-review"]'
  is  "review key: absent needs no review tier" "$(validate "$root/ok2.yaml" "$root")" "ok: $root/ok2.yaml"
  # A row is keyed <repo>/<ticket> in a tab-separated file that lib/state.sh
  # rewrites through awk -v: with review on, an id that cannot be such a key
  # is refused before a build can write it. With review off nothing changes.
  p4_reject "review key: true refuses a tab in a ticket id" "$root" \
    'd["repos"][0]["review"] = True; d["repos"][0]["tickets"][0]["id"] = "NL\t14"' \
    "no control character or backslash when review is true"
  p4_reject "review key: true refuses a backslash in a ticket id" "$root" \
    'd["repos"][0]["review"] = True; d["repos"][0]["tickets"][0]["id"] = "NL\\05514"' \
    "no control character or backslash when review is true"
  yaml_edit "$root/repos.yaml" "$root/odd.yaml" 'd["repos"][0]["tickets"][0]["id"] = "NL\t\\14"'
  is  "review key: absent leaves such an id valid, as on main" "$(validate "$root/odd.yaml" "$root")" "ok: $root/odd.yaml"
  p4_reject "review key: true refuses a community entry of the same name" "$root" \
    'd["repos"][0]["review"] = True; d["community"][0]["name"] = "netlens"' \
    "repos.netlens.review: a community: entry is also named 'netlens'"
  yaml_edit "$root/repos.yaml" "$root/twin.yaml" 'd["community"][0]["name"] = "netlens"'
  is  "review key: absent leaves a same-named community entry valid, as on main" \
      "$(validate "$root/twin.yaml" "$root")" "ok: $root/twin.yaml"

  # review: true + a commit -> exactly one row, five filled columns.
  root="$base/on"; stages_write_fixture "$root" true
  out="$(stages_write_run "$root" f.txt)"
  has "stages write: the build committed" "$(tail -1 "$root/state/log")" "status=ok"
  is  "stages write: one row" "$(wc -l < "$root/state/stages")" "1"
  row="$(cat "$root/state/stages")"
  is  "stages write: seven tab-separated fields" "$(awk -F'\t' '{print NF}' <<< "$row")" "7"
  is  "stages write: key is repo/ticket" "$(cut -f1 <<< "$row")" "r/T-1"
  is  "stages write: stage" "$(cut -f2 <<< "$row")" "review"
  has "stages write: branch" "$(cut -f3 <<< "$row")" "meute/t-"
  is  "stages write: base is the commit the branch was cut from" \
      "$(cut -f4 <<< "$row")" "$(git -C "$root/git-r" rev-parse main)"
  has "stages write: build report" "$(cut -f5 <<< "$row")" "reports/r/t-"
  [[ -f "$root/$(cut -f5 <<< "$row")" ]] && ok "stages write: ...which exists" || bad "stages write: ...which exists" "$(cut -f5 <<< "$row")"
  is  "stages write: engine is the build engine" "$(cut -f6 <<< "$row")" "claude"
  is  "stages write: the branch tip is the commit the log line names" \
      "$(git -C "$root/git-r" rev-parse --short "$(cut -f3 <<< "$row")")" \
      "$(tail -1 "$root/state/log" | sed -E 's/.*\tcommit=([0-9a-f]+)\t.*/\1/')"
  is  "stages write: reviewed head is the branch tip" \
      "$(cut -f7 <<< "$row")" "$(git -C "$root/git-r" rev-parse "$(cut -f3 <<< "$row")")"
  is  "stages write: ...a full SHA, and the log line's commit is its prefix" \
      "$(cut -c1-7 <<< "$(cut -f7 <<< "$row")")" "$(tail -1 "$root/state/log" | sed -E 's/.*\tcommit=([0-9a-f]{7}).*/\1/')"
  is  "stages write: the row's reviewed_head loads" \
      "$(MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" list-stages "$root/repos.yaml" | jq -r .reviewed_head)" "$(cut -f7 <<< "$row")"
  hasnt "stages write: a ticket with a row is not retired" "$out" "retired from the queue"
  is  "stages write: the row loads for the queue builder" \
      "$(MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" list-stages "$root/repos.yaml" | jq -r .stage)" "review"

  # review: true + nothing committed -> no row.
  root="$base/none"; stages_write_fixture "$root" true
  out="$(stages_write_run "$root" "")"
  has "stages write: a no-commit build is logged ok" "$(tail -1 "$root/state/log")" "commit=none"
  [[ -e "$root/state/stages" ]] && bad "stages write: commit=none writes no row" "$(cat "$root/state/stages")" \
    || ok "stages write: commit=none writes no row"

  # review false / absent -> no stages file, and the run is main's: the same
  # log line, the same output, the same files in state/.
  local off out_off
  for off in false absent; do
    root="$base/$off"; stages_write_fixture "$root" "$off"
    # The run's last line of output is the log line, compared on its own.
    out_off="$(stages_write_run "$root" f.txt | sed -E '$d; s/[0-9]{4}-[0-9]{2}-[0-9]{2}/DATE/g')"
    [[ -e "$root/state/stages" ]] && bad "stages write: review $off creates no state/stages" "exists" \
      || ok "stages write: review $off creates no state/stages"
    is  "stages write: review $off logs main's line" "$(stages_write_normal_log "$root")" "$STAGES_WRITE_MAIN_LOG"
    is  "stages write: review $off prints what main prints" "$out_off" "$STAGES_WRITE_MAIN_OUT"
    is  "stages write: review $off leaves main's files in state/" \
        "$(ls -A "$root/state" | LC_ALL=C sort | paste -sd,)" "$STAGES_WRITE_MAIN_STATE"
  done

  # A machine-written ticket (meute promote): mark-delivered would clear
  # `specced` and strand the row, so the ticket is left queued instead.
  root="$base/machine"; stages_write_fixture "$root" true machine
  stages_write_run "$root" f.txt >/dev/null
  is  "stages write: machine ticket: one row" "$(wc -l < "$root/state/stages")" "1"
  is  "stages write: machine ticket: stays specced so the row is consumed" \
      "$(python3 -c "import yaml,sys; print(yaml.safe_load(open(sys.argv[1]))['tickets']['r'][0]['specced'])" "$root/state/tickets.yaml")" "True"
  hasnt "stages write: machine ticket: validation does not call the row stranded" \
      "$(MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" validate "$root/repos.yaml" 2>&1)" "no task consumes"
  # ...and with review off a machine ticket is retired exactly as on main.
  root="$base/machine-off"; stages_write_fixture "$root" false machine
  stages_write_run "$root" f.txt >/dev/null
  is  "stages write: machine ticket, review off: retired as before" \
      "$(python3 -c "import yaml,sys; print(yaml.safe_load(open(sys.argv[1]))['tickets']['r'][0]['specced'])" "$root/state/tickets.yaml")" "False"

  # Only a tier-3 ticket task writes the row.
  root="$base/candidate"; stages_write_fixture "$root" true candidate
  stages_write_run "$root" f.txt >/dev/null
  has "stages write: candidate task committed" "$(tail -1 "$root/state/log")" "status=ok"
  [[ "$(tail -1 "$root/state/log")" =~ commit=[0-9a-f]{7,} ]] \
    && ok "stages write: candidate task made a real commit" || bad "stages write: candidate task made a real commit" "$(tail -1 "$root/state/log")"
  [[ -e "$root/state/stages" ]] && bad "stages write: a non-tier-3 ticket task writes no row" "$(cat "$root/state/stages")" \
    || ok "stages write: a non-tier-3 ticket task writes no row"

  # An engine that failed after touching files: main keeps the ticket queued
  # to be rebuilt, so no row may send the broken branch to review.
  root="$base/failed"; stages_write_fixture "$root" true
  stages_write_run "$root" f.txt fail >/dev/null
  has "stages write: failed engine is logged as an error" "$(tail -1 "$root/state/log")" "status=error"
  [[ -e "$root/state/stages" ]] && bad "stages write: a failed build leaves no row" "$(cat "$root/state/stages")" \
    || ok "stages write: a failed build leaves no row"

  # An engine that detached HEAD: the scratch branch never got the commit.
  # No row, and the entry fails keeping its ticket (review is on).
  root="$base/detached"; stages_write_fixture "$root" true
  out="$(stages_write_run "$root" f.txt detach)"
  [[ -e "$root/state/stages" ]] && bad "stages write: a branch without the commit leaves no row" "$(cat "$root/state/stages")" \
    || ok "stages write: a branch without the commit leaves no row"
  has "stages write: ...and the log line says why" "$(tail -1 "$root/state/log")" "review-row-skipped:branch-is-not-the-commit"
  has "stages write: ...the entry is an error and the ticket is kept (see below)" "$(tail -1 "$root/state/log")" "kept queued"

  # An engine that committed on the branch, then detached and left more
  # edits: the branch tip is not the commit this run logs, so no row may send
  # half the work to review.
  root="$base/half"; stages_write_fixture "$root" true
  stages_write_run "$root" f.txt commit-detach >/dev/null
  [[ "$(tail -1 "$root/state/log")" =~ commit=[0-9a-f]{7,} ]] \
    && ok "stages write: half-detached build made a commit" || bad "stages write: half-detached build made a commit" "$(tail -1 "$root/state/log")"
  [[ -e "$root/state/stages" ]] && bad "stages write: a branch behind the logged commit leaves no row" "$(cat "$root/state/stages")" \
    || ok "stages write: a branch behind the logged commit leaves no row"

  # HIGH: with review on, a handoff that cannot be made (the branch is not
  # the commit) keeps the ticket queued and fails the entry; it is not retired.
  root="$base/detached"
  hasnt "stages write: a failed handoff does not retire the ticket" "$out" "retired from the queue"
  has "stages write: ...the entry is an error" "$(tail -1 "$root/state/log")" "status=error"
  has "stages write: ...and the ticket is still queued" \
      "$(MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" queue "$root/repos.yaml" weekly | jq -r .ticket_id)" "T-1"
  # A machine ticket stays specced on a failed handoff too.
  root="$base/machine-detached"; stages_write_fixture "$root" true machine
  stages_write_run "$root" f.txt detach >/dev/null
  is  "stages write: machine ticket kept on a failed handoff" \
      "$(python3 -c "import yaml,sys; print(yaml.safe_load(open(sys.argv[1]))['tickets']['r'][0]['specced'])" "$root/state/tickets.yaml")" "True"
  # ...and review off with the same detach keeps main's retire.
  root="$base/off-detached"; stages_write_fixture "$root" false
  out="$(stages_write_run "$root" f.txt detach)"
  has "stages write: review off, detached: retired as on main" "$out" "retired from the queue"

  # MEDIUM: the write is read back. A stages path that cannot take the row
  # (a directory) is a failed handoff, not a reported success.
  root="$base/unwritable"; stages_write_fixture "$root" true
  mkdir -p "$root/state/stages"
  out="$(stages_write_run "$root" f.txt)"
  has "stages write: an unwritable row is logged" "$(tail -1 "$root/state/log")" "review-row-failed"
  has "stages write: ...as an error" "$(tail -1 "$root/state/log")" "status=error"
  hasnt "stages write: ...and the ticket is not retired" "$out" "retired from the queue"

  # MEDIUM: mark-delivered moves the ticket's review row to done, so the
  # retired machine ticket does not strand it.
  root="$base/machine"
  MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" mark-delivered "$root/repos.yaml" r T-1 meute/x >/dev/null
  is  "stages write: mark-delivered moves the row to done" "$(cut -f2 "$root/state/stages")" "done"
  is  "stages write: ...keeping its other columns" "$(cut -f1,3- "$root/state/stages" | awk -F'\t' '{print NF}')" "6"
  hasnt "stages write: ...so the retired ticket's row is not stranded" \
      "$(MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" validate "$root/repos.yaml" 2>&1)" "no task consumes"
  # A hand-written ticket is not retired, so its row is left as it is.
  root="$base/on"
  MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" mark-delivered "$root/repos.yaml" r T-1 meute/x >/dev/null
  is  "stages write: mark-delivered leaves a hand-written ticket's row" "$(cut -f2 "$root/state/stages")" "review"

  # With no repo opted in, the queue reads state/stages exactly as on main:
  # a same-named community ticket still takes the row.
  root="$base/val"
  mkdir -p "$root/state"
  printf 'netlens/NL-14\treview\tmeute/x\tabc\treports/x.md\tclaude\t1111111111111111111111111111111111111111\n' > "$root/state/stages"
  yaml_edit "$root/repos.yaml" "$root/same.yaml" \
    'c = d["community"][0]; c["name"] = "netlens"; c["tasks"] = ["draft-ticket"]; c["tickets"] = [{"id": "NL-14", "title": "t", "specced": True}]'
  is  "stages write: review absent: a community entry reads rows as on main" \
      "$(MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" queue "$root/same.yaml" weekly 2>&1 | jq -sr 'map(select(.kind=="community" and .ticket_id=="NL-14"))[0].stage_entry')" "true"
}
