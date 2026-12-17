# The README's credential-free stdin passthrough check (#51) is a command a
# person pastes, so it is run here exactly as written: the fenced block between
# the stdin-passthrough markers, against stand-in podman wrappers. Sourced from
# tests/test_meute.sh, which supplies REPO, FIXTURE and the ok/bad/is/has/hasnt
# helpers; nothing here runs on its own. No real podman or image is used.

test_stdin_passthrough_check() {
  local root="$FIXTURE/stdin-check"; mkdir -p "$root"
  local block
  block="$(awk '/stdin-passthrough:begin/{on=1; next} /stdin-passthrough:end/{on=0}
                on && !/^```/' "$REPO/README.md")"
  [[ -n "$block" ]] && ok "stdin check: the README carries the command" \
                    || bad "stdin check: the README carries the command" "no block between the markers"
  hasnt "stdin check: the README does not claim argv coverage" "$(cat "$REPO/README.md")" "too large for argv"

  # A stand-in for `podman run`: finds the image's command (`-c SCRIPT` after
  # --entrypoint sh IMAGE), records the flags before it, and runs SCRIPT with
  # the stdin it was given -- whole, cut short, or closed, by MODE. `cd /tmp`
  # is pointed at a scratch directory so the test never writes to /tmp.
  cat > "$root/podman" <<STUB
#!/usr/bin/env bash
printf '%s\n' "\$@" > "$root/argv"
[[ "\$1" == run ]] || exit 64
shift
while [[ \$# -gt 0 && "\$1" != -c ]]; do shift; done
script="\${2//cd \/tm?/cd $root}"
case "\${MODE:-whole}" in
  podmanfail) echo "Error: image not known" >&2; exit 125 ;;
  whole)  exec sh -c "\$script" ;;
  cut)    head -c 40000 | sh -c "\$script" ;;
  closed) exec sh -c "\$script" < /dev/null ;;
  eaten)  head -c 1 > /dev/null; exec sh -c "\$script" ;;
esac
STUB
  chmod +x "$root/podman"

  local out rc
  run_check() {  # MODE -> out, rc
    rc=0
    out="$( cd "$REPO" && MEUTE_PODMAN="$root/podman" MODE="$1" IMAGE="${2-img-example:t0}" bash -c "$block" 2>&1 )" || rc=$?
  }

  run_check whole
  is  "stdin check: a wrapper that passes stdin through succeeds" "$rc" "0"
  has "stdin check: ...and says so, in these words" "$out" "wrapper passthrough ok"
  hasnt "stdin check: ...never claiming the engine was verified" "$out" "stdin verified"
  is  "stdin check: the local and image lines agree" \
      "$(sed -n 's/^local: //p' <<< "$out")" "$(sed -n 's/^image: //p' <<< "$out")"
  has "stdin check: ...at the documented size" "$out" "local: 70066 bytes sha256 "
  local argv; argv="$(cat "$root/argv")"
  is  "stdin check: podman run is given -i" "$(grep -cx -- '-i' <<< "$argv")" "1"
  is  "stdin check: ...with the network off and no pull" \
      "$(grep -cx -e '--network=none' -e '--pull=never' <<< "$argv")" "2"
  hasnt "stdin check: no prompt text on the podman command" "$argv" "LAST-LINE-OF-PROMPT"

  is  "stdin check: the IMAGE from the environment is the image run" \
      "$(grep -cx -- 'img-example:t0' <<< "$argv")" "1"

  run_check whole other-example:t1
  is  "stdin check: ...whatever IMAGE is set to" \
      "$(grep -cx -- 'other-example:t1' "$root/argv")" "1"

  rm -f "$root/argv"
  run_check whole ""
  is  "stdin check: an unset or empty IMAGE stops the command" "$rc" "1"
  has "stdin check: ...naming IMAGE" "$out" "IMAGE"
  [[ ! -e "$root/argv" ]] && ok "stdin check: ...before podman is run" \
                          || bad "stdin check: ...before podman is run" "podman was called"

  run_check podmanfail
  is  "stdin check: a podman failure is a failure" "$rc" "1"
  has "stdin check: ...reported as podman's, with its exit code" "$out" "podman run failed (exit 125)"
  hasnt "stdin check: ...and not blamed on the wrapper" "$out" "wrapper passthrough FAILED"
  hasnt "stdin check: ...nor reported ok" "$out" "wrapper passthrough ok"

  run_check cut
  is  "stdin check: a wrapper that cuts the prompt short fails" "$rc" "1"
  has "stdin check: ...and says FAILED, not ok" "$out" "wrapper passthrough FAILED"
  hasnt "stdin check: ...without the ok line" "$out" "wrapper passthrough ok"
  has "stdin check: ...showing the shorter count" "$out" "image: 40000 bytes"

  run_check closed
  is  "stdin check: a wrapper that closes stdin fails" "$rc" "1"
  has "stdin check: ...with an empty count" "$out" "image: 0 bytes"

  run_check eaten
  is  "stdin check: a wrapper that reads part of stdin first fails" "$rc" "1"
  has "stdin check: ...and says FAILED" "$out" "wrapper passthrough FAILED"
}

# Step 2 of the README's check enrolls a throwaway canary task. The queue only
# holds a task that is both defined under the top-level `tasks:` mapping and
# named in the repo's own `tasks:` list, so the README must say both, and the
# claim it makes (defined-only queues nothing) must be true of the real queue.
test_stdin_canary_enrollment() {
  local root="$FIXTURE/stdin-canary"; mkdir -p "$root/tasks"
  local step2
  step2="$(awk '/^\*\*Step 2:/{on=1} on&&/^Closing #51/{on=0} on' "$REPO/README.md")"
  has "canary enrollment: the README names the top-level tasks mapping" "$step2" "top-level \`tasks:\` mapping"
  has "canary enrollment: ...and the repo's own tasks list" "$step2" "\`YOUR_REPO\`'s own \`tasks:\` list"
  has "canary enrollment: ...and says an unlisted task is never queued" "$step2" "never queued"

  printf 'canary-example\n' > "$root/tasks/canary-example.md"
  # Write a manifest whose repo lists CANARY (a task name) or nothing.
  mk() {  # LISTED(yes|no) -> manifest path
    python3 - "$REPO/repos.yaml" "$root" "$1" <<'PY'
import sys, pathlib, yaml
d = yaml.safe_load(open(sys.argv[1]))
root = pathlib.Path(sys.argv[2])
d["tasks"] = {"canary-example": {"tier": "tier2", "template": "tasks/canary-example.md",
                                 "slots": ["daily"]}}
repo = {"name": "canary-repo", "path": str(root), "spec": "fixture canary"}
if sys.argv[3] == "yes":
    repo["tasks"] = ["canary-example"]
d["repos"] = [repo]
out = root / f"repos-{sys.argv[3]}.yaml"
yaml.safe_dump(d, open(out, "w"), sort_keys=False)
print(out)
PY
  }
  local unlisted listed q
  unlisted="$(mk no)"; listed="$(mk yes)"
  q="$(MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" queue "$unlisted" daily 2>&1)"
  is "canary enrollment: defined but not listed under the repo, nothing is queued" "$q" ""
  q="$(MEUTE_ROOT="$root" python3 "$REPO/lib/manifest.py" queue "$listed" daily 2>&1)"
  is "canary enrollment: defined and listed, the task is queued for the repo" \
     "$(jq -r '"\(.repo) \(.task)"' <<< "$q")" "canary-repo canary-example"
}
