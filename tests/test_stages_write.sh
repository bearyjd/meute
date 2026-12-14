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
[[ "$mode" != detach ]] || git checkout -q --detach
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
# commit hash and the duration.
stages_write_normal_log() { tail -1 "$1/state/log" | sed -E 's/^[^ \t]+[ \t]//; s/commit=[0-9a-f]+/commit=SHA/; s/(report|branch)=[^ \t]*/\1=X/; s/dur=[0-9a-z]+/dur=D/'; }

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

  # review: true + a commit -> exactly one row, five filled columns.
  root="$base/on"; stages_write_fixture "$root" true
  out="$(stages_write_run "$root" f.txt)"
  has "stages write: the build committed" "$(tail -1 "$root/state/log")" "status=ok"
  is  "stages write: one row" "$(wc -l < "$root/state/stages")" "1"
  row="$(cat "$root/state/stages")"
  is  "stages write: six tab-separated fields" "$(awk -F'\t' '{print NF}' <<< "$row")" "6"
  is  "stages write: key is repo/ticket" "$(cut -f1 <<< "$row")" "r/T-1"
  is  "stages write: stage" "$(cut -f2 <<< "$row")" "review"
  has "stages write: branch" "$(cut -f3 <<< "$row")" "meute/t-"
  is  "stages write: base is the commit the branch was cut from" \
      "$(cut -f4 <<< "$row")" "$(git -C "$root/git-r" rev-parse main)"
  has "stages write: build report" "$(cut -f5 <<< "$row")" "reports/r/t-"
  [[ -f "$root/$(cut -f5 <<< "$row")" ]] && ok "stages write: ...which exists" || bad "stages write: ...which exists" "$(cut -f5 <<< "$row")"
  is  "stages write: engine is the build engine" "$(cut -f6 <<< "$row")" "claude"
  is  "stages write: the branch exists in the repo" \
      "$(git -C "$root/git-r" rev-parse --verify -q "$(cut -f3 <<< "$row")" >/dev/null && echo yes)" "yes"
  is  "stages write: the row loads for the queue builder" \
      "$(MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" list-stages "$root/repos.yaml" | jq -r .stage)" "review"

  # review: true + nothing committed -> no row.
  root="$base/none"; stages_write_fixture "$root" true
  out="$(stages_write_run "$root" "")"
  has "stages write: a no-commit build is logged ok" "$(tail -1 "$root/state/log")" "commit=none"
  [[ -e "$root/state/stages" ]] && bad "stages write: commit=none writes no row" "$(cat "$root/state/stages")" \
    || ok "stages write: commit=none writes no row"

  # review false / absent -> no stages file, and the log line is the same.
  local off="$base/off" absent="$base/absent"
  stages_write_fixture "$off" false; stages_write_fixture "$absent" absent
  stages_write_run "$off" f.txt >/dev/null; stages_write_run "$absent" f.txt >/dev/null
  [[ -e "$off/state/stages" ]] && bad "stages write: review false creates no state/stages" "exists" \
    || ok "stages write: review false creates no state/stages"
  [[ -e "$absent/state/stages" ]] && bad "stages write: review absent creates no state/stages" "exists" \
    || ok "stages write: review absent creates no state/stages"
  has "stages write: the review-off build committed" "$(tail -1 "$off/state/log")" "status=ok"
  is  "stages write: review false and absent log the same line" \
      "$(stages_write_normal_log "$off")" "$(stages_write_normal_log "$absent")"
  hasnt "stages write: the log line never mentions review" "$(tail -1 "$off/state/log")" "review"
  # Main's field set, pinned: a new field on this line is a behaviour change.
  local fields
  for fields in "$off" "$absent"; do
    is  "stages write: review-off log line carries main's exact fields" \
        "$(tail -1 "$fields/state/log" | tr '\t ' '\n\n' | sed -n 's/^\([a-z_]*\)=.*/\1/p' | paste -sd,)" \
        "week,slot,status,kind,repo,task,tier,lens,engine,auth,branch,quota,quota_age,budget,commit,report,cost,turns,code,dur,runtime,image,stage,pr"
  done
  is  "stages write: review off leaves only the files main creates in state/" \
      "$(ls "$off/state" | grep -v '^\(log\|cursor\|.*\.lock\)$' | sort | paste -sd,)" \
      "$(ls "$absent/state" | grep -v '^\(log\|cursor\|.*\.lock\)$' | sort | paste -sd,)"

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
  root="$base/detached"; stages_write_fixture "$root" true
  stages_write_run "$root" f.txt detach >/dev/null
  [[ -e "$root/state/stages" ]] && bad "stages write: a branch without the commit leaves no row" "$(cat "$root/state/stages")" \
    || ok "stages write: a branch without the commit leaves no row"

  # A community entry that shares a repo's name never reads that repo's row.
  root="$base/val"
  mkdir -p "$root/state"
  printf 'netlens/NL-14\treview\tmeute/x\tabc\treports/x.md\tclaude\n' > "$root/state/stages"
  yaml_edit "$root/repos.yaml" "$root/same.yaml" \
    'c = d["community"][0]; c["name"] = "netlens"; c["tasks"] = ["draft-ticket"]; c["tickets"] = [{"id": "NL-14", "title": "t", "specced": True}]'
  is  "stages write: a same-named community entry is not turned into a review stage" \
      "$(MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" queue "$root/same.yaml" weekly 2>&1 | jq -sr 'map(select(.kind=="community" and .ticket_id=="NL-14"))[0].stage_entry')" "false"
}
