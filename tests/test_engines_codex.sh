# Codex adapter tests (extract_codex). Sourced by test_meute.sh, which supplies
# is/has/hasnt/ok/bad, $REPO and $FIXTURE. Fixtures are inline JSONL: the shapes
# are from codex's documented `exec --json` event stream, not a live failure.

# $1 name, $2 JSONL ('' = no stdout), $3 last message ('' = none), $4 stderr, $5 exit status
codex_case() {
  local d="$FIXTURE/codex-adapter/$1"
  mkdir -p "$d"
  printf '%s' "$2" > "$d/out"; printf '%s' "$3" > "$d/last"; printf '%s' "$4" > "$d/err"
  CODEX_LAST="$d/last"
  extract_codex "$d/out" "$d/err" "${5:-0}" || true
}

test_engines_codex() {
  local root="$FIXTURE/codex-adapter"
  mkdir -p "$root"
  source "$REPO/lib/engines.sh"
  set -o pipefail

  codex_case ok '{"type":"thread.started","thread_id":"t"}
{"type":"turn.completed","usage":{"input_tokens":10,"cached_input_tokens":0,"output_tokens":5}}
{"type":"turn.completed","usage":{"input_tokens":12,"cached_input_tokens":4,"output_tokens":7}}
' 'all clear' ''
  is "codex: ok run" "$ENGINE_STATUS:$ENGINE_DETAIL:$REPORT" "ok::all clear"
  is "codex: two turns counted" "$TURNS" "2"
  is "codex: cost stays '-' (no invented dollars)" "$COST" "-"
  is "codex: ok is not rate-limited" "$RATE_LIMITED" "0"

  codex_case ok-no-events '' 'fine' ''
  is "codex: no events, final message present is ok, turns '-'" "$ENGINE_STATUS:$TURNS" "ok:-"

  codex_case ok-stream-error '{"type":"error","message":"exceeded retry limit, last status: 429 Too Many Requests"}
{"type":"turn.completed","usage":{}}
' 'recovered' ''
  is "codex: a retried 429 stream error on a run that finished is ok, no hold" "$ENGINE_STATUS:$RATE_LIMITED" "ok:0"

  codex_case limit '{"type":"turn.started"}
{"type":"error","message":"You'\''ve hit your usage limit."}
{"type":"turn.failed","error":{"message":"You'\''ve hit your usage limit."}}
' '' ''
  is  "codex: usage limit is an error" "$ENGINE_STATUS" "error"
  is  "codex: usage limit sets the hold flag" "$RATE_LIMITED" "1"
  has "codex: detail starts rate-limited:" "$ENGINE_DETAIL" "rate-limited: You"
  has "codex: detail carries the CLI message" "$ENGINE_DETAIL" "hit your usage limit"

  codex_case limit-429 '{"type":"error","message":"exceeded retry limit, last status: 429 Too Many Requests"}
' '' ''
  is "codex: the retry-loop 429 wording is not proof of a spent pool: no hold" "$RATE_LIMITED" "0"
  has "codex: ...but it is logged as an error with its detail" "$ENGINE_DETAIL" "exceeded retry limit"

  codex_case limit-http '{"type":"error","message":"HTTP 429: quota exceeded"}
' '' ''
  is "codex: an HTTP 429 error event is no hold" "$RATE_LIMITED" "0"
  codex_case limit-code '{"type":"error","message":"usage_limit_reached"}
' '' '' 1
  is "codex: the usage_limit_reached code alone holds" "$RATE_LIMITED" "1"
  codex_case limit-code-rc0 '{"type":"error","message":"usage_limit_reached"}
' '' '' 0
  is "codex: a last error event on a run that exited 0 is no hold" "$ENGINE_STATUS:$RATE_LIMITED" "error:0"

  # The binary writes the apostrophe as U+2019, and the timer runs under C.
  codex_case limit-curly '{"type":"turn.failed","error":{"message":"You’ve hit your usage limit."}}
' '' '' 1
  is  "codex: the binary's U+2019 wording holds" "$RATE_LIMITED" "1"
  has "codex: ...and is the detail" "$ENGINE_DETAIL" "rate-limited: You’ve hit your usage limit."
  codex_case limit-curly-escaped '{"type":"turn.failed","error":{"message":"You\u2019ve hit your usage limit."}}
' '' '' 1
  is  "codex: the same wording as a JSON \\u2019 escape holds" "$RATE_LIMITED" "1"
  codex_case limit-upper '{"type":"turn.failed","error":{"message":"YOU'\''VE HIT YOUR USAGE LIMIT"}}
' '' '' 1
  is  "codex: a different-case message is no hold" "$RATE_LIMITED" "0"
  codex_case limit-nul '{"type":"turn.failed","error":{"message":"usage\u0000_limit_reached"}}
' '' '' 1
  is  "codex: a NUL inside the signature is no hold" "$RATE_LIMITED" "0"
  local big t0 took
  big="$(head -c 300000 /dev/zero | tr '\0' A)"
  t0=$SECONDS
  codex_case limit-huge "{\"type\":\"turn.failed\",\"error\":{\"message\":\"$big\"}}
" '' '' 1
  took=$(( SECONDS - t0 ))
  is  "codex: a huge message is bounded (fast, no hold)" "$RATE_LIMITED:$(( took < 10 ))" "0:1"
  local loc v
  for loc in C POSIX C.UTF-8; do
    v="$(LC_ALL="$loc" bash -c 'source "$1"; CODEX_LAST="$2/last"; extract_codex "$2/out" "$2/err" 1 || true; printf "%s" "$RATE_LIMITED"' _ "$REPO/lib/engines.sh" "$root/limit-curly" 2>&1)"
    is "codex: the U+2019 wording holds under LC_ALL=$loc" "$v" "1"
    v="$(LC_ALL="$loc" bash -c 'source "$1"; codex_is_rate_limit "$2" && echo held || echo free' _ "$REPO/lib/engines.sh" "You’ve hit your usage limit." 2>&1)"
    is "codex: the matcher takes the U+2019 wording under LC_ALL=$loc" "$v" "held"
    v="$(LC_ALL="$loc" bash -c 'source "$1"; codex_is_rate_limit "$2" && echo held || echo free' _ "$REPO/lib/engines.sh" "You’’ve hit your usage limit" 2>&1)"
    is "codex: a doubled apostrophe is no match under LC_ALL=$loc" "$v" "free"
  done
  codex_case limit-other-quote '{"type":"turn.failed","error":{"message":"You‘ve hit your usage limit."}}
' '' '' 1
  is "codex: another quote character (U+2018) is no hold" "$RATE_LIMITED" "0"

  # The hold is decided on the LAST failure event, and on all of its fields.
  codex_case stale-limit-then-401 '{"type":"turn.failed","error":{"message":"usage_limit_reached"}}
{"type":"error","message":"401 Unauthorized"}
' '' '' 1
  is  "codex: an older usage-limit turn.failed followed by a 401 is no hold" "$RATE_LIMITED" "0"
  has "codex: ...and the final 401 is the detail" "$ENGINE_DETAIL" "401 Unauthorized"
  hasnt "codex: ...not the stale quota text" "$ENGINE_DETAIL" "usage_limit_reached"
  codex_case stale-limit-then-turn '{"type":"turn.failed","error":{"message":"usage_limit_reached"}}
{"type":"turn.started"}
{"type":"turn.completed","usage":{}}
' '' '' 1
  is "codex: a usage-limit turn.failed followed by a later turn is no hold" "$RATE_LIMITED" "0"
  codex_case fields-503-nested-limit '{"type":"error","message":"503 Service Unavailable","error":{"message":"usage_limit_reached"}}
' '' '' 1
  is  "codex: a 503 event with a nested quota code is no hold" "$RATE_LIMITED" "0"
  has "codex: ...and the 503 is the detail" "$ENGINE_DETAIL" "503 Service Unavailable"
  codex_case fields-failed-503-top '{"type":"turn.failed","message":"503 Service Unavailable","error":{"message":"You'\''ve hit your usage limit."}}
' '' '' 1
  is "codex: a turn.failed whose fields disagree is no hold" "$RATE_LIMITED" "0"
  codex_case fields-agree '{"type":"turn.failed","message":"usage_limit_reached","error":{"message":"You'\''ve hit your usage limit."}}
' '' '' 1
  is "codex: a turn.failed whose fields all say usage limit holds" "$RATE_LIMITED" "1"
  codex_case error-then-failed '{"type":"error","message":"503 Service Unavailable"}
{"type":"turn.failed","error":{"message":"You'\''ve hit your usage limit."}}
{"type":"item.completed","item":{"type":"agent_message","text":"bye"}}
' '' '' 1
  is "codex: a usage-limit turn.failed as the last failure holds" "$RATE_LIMITED" "1"
  codex_case failed-killed '{"type":"turn.failed","error":{"message":"You'\''ve hit your usage limit."}}
' '' '' 124
  is "codex: a usage-limit turn.failed holds even on a killed run" "$RATE_LIMITED" "1"
  codex_case limit-have '{"type":"turn.failed","error":{"message":"You have hit your usage limit"}}
' '' ''
  is "codex: wording not in the binary does not hold" "$RATE_LIMITED" "0"
  local pre
  for pre in "exceeded retry limit, last status: 4290" "usage_limit_reachedness" "HTTP429 endpoint 401" "You've hit your usage limits"; do
    codex_case "boundary" "{\"type\":\"turn.failed\",\"error\":{\"message\":\"$pre\"}}
" '' ''
    is "codex: prefix lookalike '$pre' is no hold" "$RATE_LIMITED" "0"
  done
  codex_case timeout-limit '{"type":"error","message":"You'\''ve hit your usage limit."}
' '' '' 124
  is "codex: a killed run's last event (rc 124) is no hold source" "$RATE_LIMITED" "0"
  has "codex: ...but stays the detail" "$ENGINE_DETAIL" "usage limit"
  codex_case timeout-429 '{"type":"error","message":"HTTP 429: quota exceeded"}
' '' '' 124
  is "codex: a 429 cut off by the timeout is no hold" "$RATE_LIMITED" "0"
  codex_case limit-nested '{"type":"error","error":{"message":"You'\''ve hit your usage limit."}}
' '' '' 1
  is  "codex: a nested error.message is read" "$RATE_LIMITED" "1"
  codex_case nested-401 '{"type":"error","error":{"message":"401 Unauthorized"}}
' '' ''
  has "codex: nested error.message is the detail" "$ENGINE_DETAIL" "401 Unauthorized"
  is  "codex: ...and a 401 is no hold" "$RATE_LIMITED" "0"
  codex_case failed-empty-msg '{"type":"turn.failed","error":{"message":""},"message":"top level boom"}
' '' ''
  has "codex: an empty .error.message does not mask a top-level .message" "$ENGINE_DETAIL" "top level boom"

  # False-positive guards: the quota phrase must BEGIN the message.
  codex_case quote-503 '{"type":"turn.failed","error":{"message":"503 Service Unavailable: upstream body says 429 Too Many Requests"}}
' '' ''
  is "codex: a 503 quoting 429 Too Many Requests is no hold" "$RATE_LIMITED" "0"
  codex_case quote-401 '{"type":"turn.failed","error":{"message":"401 Unauthorized: usage_limit_reached"}}
' '' ''
  is "codex: a 401 quoting usage_limit_reached is no hold" "$RATE_LIMITED" "0"
  codex_case quote-hit '{"type":"error","message":"503 upstream: You'\''ve hit your usage limit"}
' '' ''
  is "codex: a 5xx quoting the usage-limit wording is no hold" "$RATE_LIMITED" "0"

  # The WHOLE message must be the signature: a signature followed by anything
  # that is not the signature's own full stop is no hold, so a terminal error
  # that merely starts with the quota code cannot stand the fleet down.
  local tail_msg
  for tail_msg in "usage_limit_reached: false; HTTP 503 Service Unavailable" \
                  "usage_limit_reached - upstream returned 503" \
                  "You've hit your usage limit. HTTP 503 Service Unavailable" \
                  "You've hit your usage limit; retrying" ; do
    codex_case "whole-$RANDOM" "{\"type\":\"turn.failed\",\"error\":{\"message\":\"$tail_msg\"}}
" '' '' 1
    is "codex: '$tail_msg' is no hold (whole message must be the signature)" "$RATE_LIMITED" "0"
    has "codex: ...and stays the detail" "$ENGINE_DETAIL" "${tail_msg:0:20}"
  done
  codex_case whole-503-error '{"type":"error","message":"usage_limit_reached: false; HTTP 503 Service Unavailable"}
' '' '' 1
  is "codex: a terminal error event that starts with the quota code and says 503 is no hold" "$RATE_LIMITED" "0"
  codex_case whole-long-wording '{"type":"turn.failed","error":{"message":"You'\''ve hit your usage limit. Upgrade to Plus to continue using Codex, or try again at 3:00 PM."}}
' '' '' 1
  is  "codex: the longer real-looking wording is a deliberate miss until a live failure is captured" "$RATE_LIMITED" "0"
  has "codex: ...and is still logged with its detail" "$ENGINE_DETAIL" "Upgrade to Plus"
  codex_case whole-exact-dot '{"type":"turn.failed","error":{"message":"You'\''ve hit your usage limit."}}
' '' '' 1
  is "codex: the signature with its own full stop is a hold" "$RATE_LIMITED" "1"
  codex_case whole-exact-ws '{"type":"turn.failed","error":{"message":"  usage_limit_reached \n"}}
' '' '' 1
  is "codex: surrounding whitespace does not defeat the exact match" "$RATE_LIMITED" "1"

  # A final message plus an error event: the event's message is the detail.
  codex_case final-401 '{"type":"turn.started"}
{"type":"error","message":"401 Unauthorized: token expired"}
{"type":"item.completed","item":{"type":"agent_message","text":"done"}}
' 'done' 'noisy stderr line' 1
  is  "codex: final message, rc 1 and an earlier error event is an error" "$ENGINE_STATUS:$REPORT" "error:done"
  has "codex: ...the event's message is in the detail" "$ENGINE_DETAIL" "401 Unauthorized: token expired"
  has "codex: ...with the exit status" "$ENGINE_DETAIL" "engine exited 1"
  is  "codex: ...and no hold" "$RATE_LIMITED" "0"
  codex_case final-401-last '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}
{"type":"error","message":"401 Unauthorized: token expired"}
' 'done' '' 1
  has "codex: final message, rc 1, error event last: the event is the detail" "$ENGINE_DETAIL" "401 Unauthorized: token expired"
  codex_case final-limit-mid '{"type":"error","message":"usage_limit_reached"}
{"type":"item.completed","item":{"type":"agent_message","text":"done"}}
' 'done' '' 1
  is "codex: a quota event followed by a later event on a run with a final message is no hold" "$RATE_LIMITED" "0"
  codex_case final-ok-error '{"type":"error","message":"stream hiccup"}
{"type":"item.completed","item":{"type":"agent_message","text":"done"}}
' 'done' '' 0
  is "codex: a survived error on a run that exited 0 stays ok with no detail" "$ENGINE_STATUS:$ENGINE_DETAIL" "ok:"

  # An old retried 429 is never the hold's source.
  codex_case early-429 '{"type":"error","message":"429 Too Many Requests"}
{"type":"turn.completed","usage":{}}
{"type":"turn.completed","usage":{}}
' '' ''
  is "codex: early recovered 429 then no final message (timeout): error" "$ENGINE_STATUS" "error"
  is "codex: ...but no hold" "$RATE_LIMITED" "0"
  codex_case early-429-failed '{"type":"error","message":"429 Too Many Requests"}
{"type":"turn.started"}
{"type":"turn.failed","error":{"message":""}}
' '' ''
  is  "codex: a turn.failed with no message does not borrow an older 429 for the hold" "$RATE_LIMITED" "0"
  has "codex: ...though the older text can serve as detail" "$ENGINE_DETAIL" "429 Too Many Requests"

  # Nonzero exit, partial final message, terminal error event, no turn.failed.
  codex_case rc-terminal '{"type":"turn.completed","usage":{}}
{"type":"error","message":"exceeded retry limit, last status: 429 Too Many Requests"}
' 'partial' '' 1
  is  "codex: rc!=0 with a terminal 429 error is an error" "$ENGINE_STATUS" "error"
  is  "codex: ...but a retry-loop 429 is no hold" "$RATE_LIMITED" "0"
  has "codex: ...with the CLI detail" "$ENGINE_DETAIL" "exceeded retry limit"
  codex_case rc-terminal-0 '{"type":"error","message":"exceeded retry limit, last status: 429 Too Many Requests"}
' 'fine' '' 0
  is "codex: the same terminal error with rc 0 and a final message stays ok" "$ENGINE_STATUS:$RATE_LIMITED" "ok:0"

  codex_case failed-with-message '{"type":"turn.failed","error":{"message":"boom"}}
' 'half done' ''
  is  "codex: turn.failed beats a written last message" "$ENGINE_STATUS" "error"
  has "codex: ...and its message is the detail" "$ENGINE_DETAIL" "boom"
  is  "codex: ...and is not a rate limit" "$RATE_LIMITED" "0"

  codex_case r401 '{"type":"turn.failed","error":{"message":"401 Unauthorized: token expired"}}
' '' ''
  is  "codex: 401 is an error" "$ENGINE_STATUS" "error"
  is  "codex: 401 is not a rate limit" "$RATE_LIMITED" "0"
  has "codex: 401 detail carries the message" "$ENGINE_DETAIL" "token expired"
  codex_case r503 '{"type":"error","message":"503 Service Unavailable: upstream"}
' '' ''
  is  "codex: 5xx is not a rate limit" "$RATE_LIMITED" "0"
  has "codex: 5xx detail carries the message" "$ENGINE_DETAIL" "503 Service Unavailable"
  codex_case loose '{"type":"error","message":"listening on port 4290, rate limit of the mcp tool, line 429"}
' '' ''
  is "codex: a bare 429 or a tool's own rate limit does not set the hold" "$RATE_LIMITED" "0"
  codex_case stderr-only '' '' 'warning: rate limit
HTTP 429: quota exceeded
You'\''ve hit your usage limit. (stderr is never trusted)'
  is  "codex: stderr text never sets the hold" "$RATE_LIMITED" "0"
  has "codex: ...but the last stderr line is the detail" "$ENGINE_DETAIL" "stderr is never trusted"
  codex_case stderr-429 '' '' 'HTTP 429: quota exceeded'
  is "codex: a matching-shape stderr line sets no hold" "$RATE_LIMITED" "0"
  codex_case stderr-limit '' '' 'You'\''ve hit your usage limit.'
  is "codex: even the exact usage-limit wording on stderr sets no hold" "$RATE_LIMITED" "0"
  codex_case ok-rc1 '{"type":"turn.completed","usage":{}}
' 'half' '401 Unauthorized' 1
  is  "codex: a final message with rc!=0 is an error that keeps the report" "$ENGINE_STATUS:$REPORT" "error:half"
  is  "codex: ...with the exit status and the stderr detail" "$ENGINE_DETAIL" "engine exited 1: 401 Unauthorized"
  is  "codex: ...and no hold" "$RATE_LIMITED" "0"
  codex_case ok-rc1-quiet '' 'half' '' 1
  is  "codex: ...and without stderr the detail is the exit status" "$ENGINE_STATUS:$ENGINE_DETAIL" "error:engine exited 1"
  codex_case ok-rc1-long '' 'half' "$(printf 'y%.0s' $(seq 1 600))" 1
  is  "codex: ...and a long stderr line keeps the whole detail within 300 chars" "${#ENGINE_DETAIL}" "300"
  has "codex: ...prefix included" "$ENGINE_DETAIL" "engine exited 1: yyy"
  codex_case ok-rc1-limit '' 'half' 'You'\''ve hit your usage limit.' 1
  is  "codex: ...and stderr never holds there either" "$RATE_LIMITED" "0"

  codex_case nothing '' '' ''
  is "codex: nothing at all keeps the old detail" "$ENGINE_STATUS:$ENGINE_DETAIL" "error:codex produced no final message"
  is "codex: ...and no hold" "$RATE_LIMITED" "0"

  local long; long="$(printf 'x%.0s' $(seq 1 600))"
  # CLI diagnostics reach the detail through engine_detail_clean: a JWT or a
  # Bearer header in a stderr line or an event must not be stored.
  local jwt='eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ1c2VyXzEyMyJ9.c2lnbmF0dXJlLXNpZ25hdHVyZQ'
  codex_case jwt-err '' 'half' "401 Unauthorized: Authorization: Bearer ${jwt}" 1
  hasnt "codex: a JWT in the stderr detail is redacted" "$ENGINE_DETAIL" "eyJhbGciOiJSUzI1NiJ9"
  hasnt "codex: ...whole, not only its head" "$ENGINE_DETAIL" "c2lnbmF0dXJl"
  codex_case jwt-event "{\"type\":\"error\",\"message\":\"refresh failed: Bearer abcDEF0123456789abcDEF0123456789 rejected\"}
" '' '' 1
  hasnt "codex: an opaque Bearer token in an event is redacted" "$ENGINE_DETAIL" "abcDEF0123456789"
  has   "codex: ...and the surrounding text is kept" "$ENGINE_DETAIL" "refresh failed"

  codex_case garbage "this is not json
{broken
{\"type\":\"error\",\"message\":\"bad\\nthing\\tsecret sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789 ${long}\"}
[1,2]
" '' ''
  is    "codex: garbage lines are tolerated" "$ENGINE_STATUS" "error"
  local probe
  # Called bare, so errexit is live inside the function: it returns 1 and the
  # shell exits there. The EXIT trap shows how far it got -- the detail is the
  # function's last assignment.
  probe="$(bash -c 'set -Eeuo pipefail; source "$1"; CODEX_LAST="$2/last"; ENGINE_STATUS=unset; ENGINE_DETAIL=unset
    trap '\''printf "exit:%s:%s:%s" "$ENGINE_STATUS" "$TURNS" "$ENGINE_DETAIL"'\'' EXIT
    extract_codex "$2/out" "$2/err" 0; echo not-reached' _ "$REPO/lib/engines.sh" "$root/garbage" 2>&1 || true)"
  has   "codex: garbage with errexit live inside the function runs to its end" "$probe" "exit:error:-:bad thing"
  hasnt "codex: ...and the bare call's return 1 ended the shell there" "$probe" "not-reached"
  for pre in ok limit limit-curly stale-limit-then-401 nothing ok-rc1 stderr-only; do
    probe="$(bash -c 'set -Eeuo pipefail; source "$1"; CODEX_LAST="$2/last"; ENGINE_DETAIL=unset
      trap '\''printf "exit:%s" "$ENGINE_DETAIL"'\'' EXIT
      extract_codex "$2/out" "$2/err" "$3"' _ "$REPO/lib/engines.sh" "$root/$pre" "$([[ "$pre" == ok-rc1 || "$pre" == limit-curly ]] && echo 1 || echo 0)" 2>&1 || true)"
    hasnt "codex: fixture '$pre' with errexit live reaches the detail" "$probe" "exit:unset"
  done
  has   "codex: ...and the real error still surfaces" "$ENGINE_DETAIL" "bad thing"
  is    "codex: detail is bounded to 300 chars" "$(( ${#ENGINE_DETAIL} <= 300 ))" "1"
  hasnt "codex: detail has no tab" "$ENGINE_DETAIL" "$(printf '\t')"
  is    "codex: detail has no newline" "$(printf '%s' "$ENGINE_DETAIL" | wc -l)" "0"
  hasnt "codex: a token-shaped string is redacted" "$ENGINE_DETAIL" "abcdefghijklmnopqrstuvwxyz0123456789"
  codex_case unreadable-out '' '' ''
  CODEX_LAST="$root/none"; extract_codex "$root/missing" "$root/missing2" || true
  is "codex: missing capture files are tolerated" "$ENGINE_STATUS" "error"
  test_engines_codex_hold
}

# End to end through run.sh with a stub codex that prints an event and exits 1.
test_engines_codex_hold() {
  local root="$FIXTURE/codex-hold" repo="$FIXTURE/codex-hold/git-c" msg out
  mkdir -p "$root"/{state,tasks,stub} "$repo"
  ln -sfn "$REPO/lib" "$root/lib"; ln -sfn "$REPO/bin" "$root/bin"; ln -sfn "$REPO/contrib" "$root/contrib"
  printf 'Task {{REPO_NAME}} {{REPO_PATH}} {{FILE_BUDGET}} {{LENS}} {{REPORT_PATH}} {{DATE}} {{BRANCH}} {{TASK}} {{TIER}} {{REPO_SPEC}} {{ALLOWED_COMMANDS}} {{DEFAULT_BRANCH}} {{UPSTREAM}} {{ETIQUETTE}} {{ETIQUETTE_CONTENT}} {{TICKET_ID}} {{TICKET_TITLE}} {{TICKET_NOTES}}\n' > "$root/tasks/t.md"
  git -C "$repo" init -q -b main
  echo x > "$repo/f.txt"; git -C "$repo" add -A
  git -C "$repo" -c user.email=t@t -c user.name=t commit -qm init
  cat > "$root/stub/codex" <<'STUB'
#!/usr/bin/env bash
if [[ "$1" == "login" ]]; then printf 'Logged in using ChatGPT\n'; exit 0; fi
echo call >> "$(dirname "$0")/calls"
cat "$(dirname "$0")/event"
exit 1
STUB
  chmod +x "$root/stub/codex"
  python3 - "$root" "$repo" <<'PY'
import sys, pathlib, yaml
root, repo = sys.argv[1], sys.argv[2]
yaml.safe_dump({
    "version": 1,
    "defaults": {"engine": "claude", "model": "sonnet", "file_budget": 5,
                 "timeout_seconds": 60, "runtime": "host"},
    "policy": {"quota_floor_percent": 30, "community_share": 0.20,
               "tier3_max_in_flight": 3, "branch_prefix": "meute"},
    "tiers": {"tier2": {"tools": "Read", "permission_mode": "dontAsk",
                        "writes_code": False, "network": "proxied"}},
    "tasks": {"t": {"tier": "tier2", "template": "tasks/t.md", "slots": ["daily"]}},
    "repos": [{"name": "c", "path": repo, "spec": "hold fixture", "tasks": ["t"]}],
    "community": [],
}, open(pathlib.Path(root) / "repos.yaml", "w"), sort_keys=False)
PY
  # LC_ALL=C: the locale the timer fires under.
  run() { LC_ALL=C PATH="$root/stub:$PATH" MEUTE_QUOTA_STUB=100 MEUTE_CODEX_QUOTA_CMD='echo 100' \
          "$root/bin/run.sh" daily --engine codex 2>&1; }

  printf '%s\n' '{"type":"turn.failed","error":{"message":"401 Unauthorized: token expired"}}' > "$root/stub/event"
  out="$(run)"
  has "codex hold e2e: a 401 run logs an error from the stub" "$(tail -n 1 "$root/state/log")" "token expired"
  has "codex hold e2e: ...with status=error" "$(tail -n 1 "$root/state/log")" "status=error"
  [[ ! -e "$root/state/hold" ]] && ok "codex hold e2e: a 401 leaves no hold" || bad "codex hold e2e: a 401 leaves no hold" "state/hold exists"

  : > "$root/state/cursor"
  printf '%s\n' '{"type":"error","message":"You’ve hit your usage limit."}' \
    '{"type":"turn.failed","error":{"message":"You’ve hit your usage limit."}}' > "$root/stub/event"
  local before; before="$(grep -c 'engine=codex' "$root/state/log")"
  out="$(run)"
  is  "codex hold e2e: exactly one new log line for the run" "$(( $(grep -c 'engine=codex' "$root/state/log") - before ))" "1"
  has "codex hold e2e: the 429 run logs status=error" "$(tail -n 1 "$root/state/log")" "status=error"
  has "codex hold e2e: ...with the CLI detail" "$(tail -n 1 "$root/state/log")" "rate-limited: You"
  [[ -e "$root/state/hold" ]] && ok "codex hold e2e: a usage limit creates state/hold" || bad "codex hold e2e: a usage limit creates state/hold" "no hold file"
  # The hold must be in force, not merely a file: the next fire is skipped
  # before the engine is ever started.
  local calls; calls="$(wc -l < "$root/stub/calls")"
  : > "$root/state/cursor"
  out="$(run)"
  has "codex hold e2e: the next fire is skipped as paused" "$out" "paused until"
  has "codex hold e2e: ...naming the provider rate limit" "$out" "provider rate limit"
  is  "codex hold e2e: ...and the engine is not started again" "$(wc -l < "$root/stub/calls")" "$calls"

  rm -f "$root/state/hold"; : > "$root/state/cursor"
  printf '%s\n' '{"type":"error","message":"HTTP 429: quota exceeded"}' > "$root/stub/event"
  before="$(grep -c 'engine=codex' "$root/state/log")"
  out="$(run)"
  calls="$(wc -l < "$root/stub/calls")"
  is  "codex hold e2e: HTTP 429 run wrote exactly one log line" "$(( $(grep -c 'engine=codex' "$root/state/log") - before ))" "1"
  [[ ! -e "$root/state/hold" ]] && ok "codex hold e2e: an HTTP 429 error creates no hold" || bad "codex hold e2e: an HTTP 429 error creates no hold" "state/hold exists"
  : > "$root/state/cursor"
  out="$(run)"
  is  "codex hold e2e: ...so the next fire starts the engine again" "$(( $(wc -l < "$root/stub/calls") - calls ))" "1"
}
