#!/usr/bin/env bash
#
# Engine adapters for the meute runner. Sourced by bin/run.sh.
#
# Each engine_argv_*/extract_* pair normalises one CLI onto the same four globals:
#   REPORT         the engine's final message (the report body)
#   ENGINE_STATUS  ok | error
#   ENGINE_DETAIL  short reason when status is error
#   COST, TURNS    accounting for state/log, or "-" when unavailable
#   RATE_LIMITED   1 when the provider itself declined with a rate or usage
#                  limit. claude reports an HTTP status; codex gives only
#                  message text, matched narrowly (see extract_codex). The
#                  codex 429 shape has NOT been observed on a live run: the
#                  match is built from the wording in the installed binary
#                  and the documented event stream, and awaits PRP-004's
#                  observation week.
#
# Add an engine by adding a pair here and a case arm in run_entry.
#
# Each builder also sets ENGINE_ARGV_ENGINE to the engine it just built a
# command for. That declaration is what lib/container.sh checks before it
# mounts a credential, rather than inspecting the command itself: argv[0]
# can be `claude`, `/usr/local/bin/claude`, `env FOO=1 claude` or any
# wrapper, and a check that recognised only the bare name would pass while
# one provider's agent ran on the other's OAuth token. The builder knows
# what it built; the mount checks the claim.
#
# The argv builders RUN NOTHING. They populate ENGINE_ARGV and return; the
# caller supplies the working directory, the timeout and the redirection,
# because those three differ on the two sides of the container boundary
# (PRP-004 §4.4): on the host the runner cds into the worktree and wraps the
# call in `timeout`, while in a container the working directory is /work,
# podman enforces the timeout, and the paths the engine is told about are the
# container's. The redirection includes stdin, which is how claude gets its
# prompt on both sides.

# --------------------------------------------------------------------------
# Engine invocation. Returns a normalised (report, status, cost, turns) via
# globals, because the two CLIs surface their results in different places:
# claude puts the final message in a JSON envelope on stdout, codex streams
# JSONL events and writes the final message to a file.
# --------------------------------------------------------------------------
engine_argv_claude() {
  # The builder declares what it built, so the container's credential check
  # never has to inspect the command. See the note above ENGINE_ARGV_ENGINE.
  ENGINE_ARGV_ENGINE="claude"
  # No prompt here: any local user can read an argument in /proc/<pid>/cmdline.
  # A bare -p reads it from stdin, so every caller redirects the prompt file.
  ENGINE_ARGV=(
    claude
    -p
    --output-format json
    --model "$MODEL"
    --tools "$TOOLS"
    --permission-mode "$PERMISSION_MODE"
    --strict-mcp-config
    --disable-slash-commands
    --setting-sources "${MEUTE_SETTING_SOURCES:-}"
  )
  # A narrow Bash allowlist is what lets a write tier actually run its own test
  # suite: acceptEdits auto-approves edits but still denies arbitrary execution,
  # so without this a "self-verifying" task cannot verify anything.
  [[ -n "$ALLOWED_TOOLS" ]] && ENGINE_ARGV+=( --allowed-tools "$ALLOWED_TOOLS" )
  return 0
}

# An engine's detail on one line of at most 300 characters, prefix and
# "..." included: state/log is tab-separated, one record per fire, and
# nothing the CLI says -- message, subtype or status -- is clean or bounded.
# Every control character (tab, newline, the carriage return that redraws a
# terminal line) becomes a space. Counted in characters under a UTF-8
# locale set here: the timer runs under C, where ${#s} counts bytes and the
# cut split a multibyte character, leaving invalid UTF-8 on the line.
# ENGINE_DETAIL_LOCALE exists so a test can name a locale that is missing.
# Where it is missing the cut is by bytes, and iconv -c drops the split
# sequence it leaves -- or python3, which meute already requires, where
# iconv is absent.
#
# Credentials are redacted first (lib/redact.py, P2.4), before the cut, so a
# token the cut would split is still recognised whole. A filter that fails
# withholds the detail rather than writing it unredacted. The path is found
# without dirname: a caller may run this with only python3 on PATH.
engine_detail_clean() {
  local LC_ALL="${ENGINE_DETAIL_LOCALE:-C.UTF-8}"
  local s v
  s="$(printf '%s' "$1" | python3 "${BASH_SOURCE[0]%/*}/redact.py")" \
    || s="(detail withheld: redaction failed)"
  s="${s//[[:cntrl:]]/ }"
  (( ${#s} <= 300 )) || s="${s:0:297}..."
  if command -v iconv >/dev/null 2>&1; then
    # -c exits 1 when it dropped anything, which is the case it is here for.
    v="$(printf '%s' "$s" | iconv -c -f UTF-8 -t UTF-8 2>/dev/null)" || true
    [[ -z "$v" ]] || s="$v"
  elif command -v python3 >/dev/null 2>&1; then
    v="$(printf '%s' "$s" | python3 -c 'import sys; sys.stdout.write(sys.stdin.buffer.read().decode("utf-8", "ignore"))' 2>/dev/null)" || true
    [[ -z "$v" ]] || s="$v"
  fi
  printf '%s' "$s"
}

extract_claude() {
  local out="$1"
  if ! jq -e . "$out" > /dev/null 2>&1; then
    REPORT=""; ENGINE_STATUS="error"; ENGINE_DETAIL="non-json output"; return 1
  fi
  REPORT="$(jq -r '.result // ""' "$out")"
  COST="$(jq -r '.total_cost_usd // "-"' "$out")"
  TURNS="$(jq -r '.num_turns // "-"' "$out")"
  RATE_LIMITED=0
  if [[ "$(jq -r '.is_error // false' "$out")" == "true" ]]; then
    ENGINE_STATUS="error"
    # subtype is the CLI's own event name and reads as "success" even when
    # is_error is true and the call actually failed -- first observed on a
    # 429, and again on the 401 a revoked credential returns. Whenever the
    # provider gave a status, report THAT and the message it came with;
    # parroting the field that is easiest to print puts the word "success"
    # on the line an operator greps to find failures.
    local status_code msg
    status_code="$(jq -r '.api_error_status // empty' "$out")"
    if [[ -n "$status_code" ]]; then
      msg="$(jq -r '.result // "no message"' "$out")"
      if [[ "$status_code" == "429" ]]; then
        RATE_LIMITED=1
        ENGINE_DETAIL="rate-limited: ${msg}"
      else
        # Only a 429 sets the hold, and that is a decision rather than an
        # oversight. The hold exists because a spent pool stays spent for
        # hours, so every slot until it refills would fail identically for
        # nothing (PRP-001 §11). No other status has that property: a 401
        # is fixed by re-authenticating, a 5xx is usually gone by the next
        # fire, and standing the whole fleet down for either would turn one
        # repo's problem into every repo's outage.
        ENGINE_DETAIL="api ${status_code}: ${msg}"
      fi
    else
      # No status: the CLI failed before or around the API call (a token
      # refresh colliding with an interactive session, 2026-09-29), and
      # .result is the only true thing it said. A specific subtype leads;
      # "success" is dropped, since it is the one word that must not appear
      # on a failure's line.
      local subtype
      subtype="$(jq -r '.subtype // "unknown"' "$out")"
      msg="$(jq -r '.result // ""' "$out")"
      [[ "$subtype" == "success" ]] && subtype="cli error"
      if [[ -n "$msg" ]]; then
        ENGINE_DETAIL="${subtype}: ${msg}"
      elif [[ "$subtype" == "cli error" ]]; then
        ENGINE_DETAIL="cli error: no message"
      else
        ENGINE_DETAIL="$subtype"
      fi
    fi
    # Cleaned once, whole: every field above is the CLI's, not only .result.
    ENGINE_DETAIL="$(engine_detail_clean "$ENGINE_DETAIL")"
    return 1
  fi
  ENGINE_STATUS="ok"; ENGINE_DETAIL=""
  return 0
}

# Which sandbox codex runs under, decided by what else is holding the line.
#
# On the host, codex's own sandbox IS the only boundary: the agent shares the
# owner's filesystem, home directory and network, and nothing else stands
# between a write and any of it. There it keeps workspace-write.
#
# Inside the container that boundary has been replaced and exceeded -- no
# $HOME, no other repositories, no unrestricted network, every capability
# dropped, no-new-privileges, a read-only image root. Measured inside that
# container, everything writable is already the agent's own: /work (its
# scratch clone), /out (the capture directory the runner reads back), /tmp
# and /var/tmp (tmpfs, gone at --rm), and codex's own credential volume,
# which is a COPY and which it must read to authenticate at all. /etc, /usr,
# /var, /run, / and /home/agent are read-only.
#
# And codex's in-process sandbox cannot initialise there: it reports "both
# available write methods failed due to environment permissions" and the run
# completes GREEN having changed nothing -- status=ok, commit=none, and a
# report explaining it could not write. A second layer that cannot start is
# not security; it is the silent-success failure PRP-001 §10a is about.
#
# A tier that writes nothing relaxes nothing, in either runtime.
codex_sandbox() {
  local runtime="$1" writes_code="$2"
  [[ "$writes_code" == "1" ]] || { printf 'read-only\n'; return 0; }
  [[ "$runtime" == "container" ]] || { printf 'workspace-write\n'; return 0; }
  printf 'danger-full-access\n'
}

# codex names its working directory and its final-message file on the command
# line rather than inheriting them, so both are parameters: the host passes
# the worktree and a mktemp, a container passes /work and a path under /out
# (nothing the runner reads may land in the branch -- commit_worktree runs
# `git add -A`). The runtime is a parameter for the same reason -- it decides
# the sandbox above, and it comes from the entry, never from the environment.
#
# The prompt is not an argument: `codex exec` reads its instructions from
# stdin when none is given, so (as with claude) it stays out of
# /proc/<pid>/cmdline. The caller feeds $prompt_file on stdin. An empty prompt
# file is refused here (return 1, empty argv) rather than run: codex would
# wait on, or act on, an empty stdin.
#
# $5 "tmp" is for a review, which must run the repository's tests: under
# `-s read-only` a test that makes a temp file cannot run at all. A permission
# profile keeps every path read-only and the network off, and lets commands write
# to TMPDIR alone; the caller points that at a directory holding nothing else.
# Checked with codex-cli 0.179.0: the profile holds whatever sandbox_mode the
# user's own config.toml names. `-s` must not be passed with it (it wins).
engine_argv_codex() {
  local prompt_file="$1" workdir="$2" last_message="$3" runtime="${4:-host}" writable="${5:-}"
  ENGINE_ARGV_ENGINE="codex"; ENGINE_ARGV=()
  [[ -s "$prompt_file" ]] || return 1
  local sandbox; sandbox="$(codex_sandbox "$runtime" "${WRITES_CODE:-0}")"
  local -a confine=( -s "$sandbox" )
  if [[ "$writable" == tmp && "$sandbox" == read-only ]]; then
    confine=( -c 'permissions.meute-review.filesystem={":root"="read",":tmpdir"="write"}'
              -c 'default_permissions="meute-review"' )
  fi
  ENGINE_ARGV=( codex exec --json -o "$last_message" "${confine[@]}"
                -c approval_policy="never" --cd "$workdir" --skip-git-repo-check )
  # Codex ignores the tier's tool list, so a tier that grants the web says it here.
  [[ ",${TOOLS:-}," != *,WebSearch,* ]] || ENGINE_ARGV+=( -c web_search="live" )
  [[ -n "${MEUTE_CODEX_MODEL:-}" ]] && ENGINE_ARGV+=( -m "${MEUTE_CODEX_MODEL}" )
  return 0
}

# Whether one message is codex's usage-limit error: the provider declining
# for a spent pool. A false positive stands the WHOLE fleet down for
# RATE_LIMIT_HOLD, a false negative only wastes slots, so this is deliberately
# exact: the WHOLE message, after trimming surrounding whitespace, must be one
# of two signatures of codex-cli 0.177.0's usage-limit error (wording read out
# of its binary, not seen on a live failure), the first optionally ending in
# its own full stop:
#   "You've hit your usage limit"   the error's text. The binary writes the
#                                   apostrophe as U+2019; ASCII ' is accepted
#                                   too.
#   usage_limit_reached             the same error's code
# Anything after the signature -- "; HTTP 503 ...", " - upstream 503", a
# plan-upgrade sentence -- makes it no match: free text that merely begins
# with the signature may say anything after it, and earlier rounds showed that
# every prefix rule leaks. The cost is that codex's longer real wording (it
# appends a plan and reset-time sentence) is a MISS until a live failure has
# been captured and its full text, or a structured code, can be matched here.
# The match is on bytes under the C locale, whatever locale the caller runs
# in: the timer runs under C, where a bracket expression cannot hold the
# three-byte U+2019, so the apostrophe is an alternation of byte strings.
# Not matched on purpose: "exceeded retry limit, last status: 429" and any
# other 429 wording (codex retries short-lived per-minute limits and overload
# before giving up with that text, so it is not proof of a spent pool; it is
# logged as a plain error with its detail), a bare "429", "rate limit" alone,
# 401 and 5xx -- the same decision as extract_claude: only a spent pool stays
# spent for hours.
codex_is_rate_limit() {
  local LC_ALL=C
  local m="$1" q=$'\xe2\x80\x99'
  m="${m#"${m%%[![:space:]]*}"}"
  m="${m%"${m##*[![:space:]]}"}"
  local re="^(You('|${q})ve hit your usage limit\.?|usage_limit_reached)\$"
  [[ "$m" =~ $re ]]
}

# codex exec --json writes one JSONL event per line to stdout. Used here:
#   turn.completed            one per turn; counted into TURNS. Its usage
#                             (tokens) is NOT logged: codex reports no USD
#                             figure, COST stays "-" and nothing is invented,
#                             since the weekly budget sums cost=.
#   turn.failed  .error.message, .message, .error (a string)   the run failed
#   error        .message, .error.message, .error (a string)   a stream error.
#                             Also emitted for retried, survivable failures.
# $1 the stdout capture, $2 the stderr capture, $3 the engine's exit status.
#
# Status. ok needs a final message, no turn.failed, and exit status 0. With a
# nonzero status and a final message the detail is "engine exited N" plus the
# message of the last failure event, else the last stderr line; if the stream also ENDS on an error event, that event is
# the failure. An error event that is not the last event, on a run that
# exited 0 with a final message, was survived and changes nothing.
#
# Detail. The message of the last turn.failed/error event that has one, else
# the last stderr line, else the fixed text. It goes through
# engine_detail_clean like claude's.
#
# Hold (RATE_LIMITED). Decided on ONE event: the last of the stream's
# turn.started/turn.completed/turn.failed/error events. All of these hold:
#   - it is a turn.failed, or it is an error event that is the very last
#     event of the stream on a run that exited nonzero and was not killed by
#     the runner (timeout 124, kill 137, TERM 143: a run cut off mid-backoff
#     proves nothing about the pool);
#   - EVERY message field it carries passes codex_is_rate_limit, so an event
#     whose fields disagree (a 503 on top, a quota phrase nested) is no hold.
# So an older failure never holds once a later failure, or a later turn,
# follows it; and stderr never holds. Lines that are not JSON are skipped.
extract_codex() {
  local out="${1:-}" err="${2:-}" rc="${3:-0}"
  COST="-"; TURNS="-"; RATE_LIMITED=0
  local events="" turns=0 failed_n=0 term="" detail="" hold_lines="" tail_err=""
  local defs='
    def fields: (if .type == "turn.failed"
        then [(.error | objects | .message), .message, (.error | strings)]
        else [.message, (.error | objects | .message), (.error | strings)] end)
      | map(select(type == "string" and length > 0));
    def fail: .type == "turn.failed" or .type == "error";'
  if [[ -n "$out" && -r "$out" ]]; then
    events="$(jq -R -c 'fromjson? | select(type == "object")' "$out" 2>/dev/null)" || events=""
  fi
  if [[ -n "$events" ]]; then
    turns="$(jq -s '[.[] | select(.type == "turn.completed")] | length' <<<"$events" 2>/dev/null)" || turns=0
    failed_n="$(jq -s '[.[] | select(.type == "turn.failed")] | length' <<<"$events" 2>/dev/null)" || failed_n=0
    term="$(jq -s 'last | .type == "error"' <<<"$events" 2>/dev/null)" || term=""
    detail="$(jq -rs "$defs"' [.[] | select(fail) | fields | .[0] // empty] | last // empty' <<<"$events" 2>/dev/null)" || detail=""
    # Line 1: the deciding event's type. Then one line per message field.
    hold_lines="$(jq -rs "$defs"'
      ([.[] | select(.type == "turn.started" or .type == "turn.completed" or fail)] | last) as $c
      | if $c == null or ($c | fail | not) then empty
        else $c.type, ($c | fields | .[] | (if test("[\u0000-\u0008\u000b-\u001f\u007f]") then "?control" else . end) | split("\n") | join(" ")) end' <<<"$events" 2>/dev/null)" || hold_lines=""
  fi
  # Untrusted and unbounded: cap before the redaction/cleaning path (quadratic).
  detail="${detail:0:2048}"
  [[ "$turns" =~ ^[0-9]+$ ]] || turns=0
  [[ "$failed_n" =~ ^[0-9]+$ ]] || failed_n=0
  [[ "$rc" =~ ^[0-9]+$ ]] || rc=0
  if (( turns > 0 )); then TURNS="$turns"; fi
  local killed=0 terminal=0
  case "$rc" in 124|137|143) killed=1 ;; esac
  if (( rc != 0 )) && [[ "$term" == "true" ]]; then terminal=1; fi
  if [[ -n "$err" && -r "$err" ]]; then
    tail_err="$(grep -v '^[[:space:]]*$' "$err" 2>/dev/null | tail -n 1)" || tail_err=""
    tail_err="${tail_err:0:2048}"
  fi

  if [[ -s "${CODEX_LAST:-}" ]] && (( failed_n == 0 && terminal == 0 )); then
    REPORT="$(cat "$CODEX_LAST")"
    if (( rc == 0 )); then
      ENGINE_STATUS="ok"; ENGINE_DETAIL=""
      return 0
    fi
    ENGINE_STATUS="error"
    # The stream's own error message, when it said one, is the better detail
    # (a 401 the CLI reported as an event); the last stderr line is the
    # fallback. Neither sets a hold: the run wrote its answer.
    local why="${detail:-$tail_err}"
    ENGINE_DETAIL="$(engine_detail_clean "engine exited ${rc}${why:+: $why}")"
    return 1
  fi

  REPORT=""; ENGINE_STATUS="error"
  local hold_type="" hold=0 n=0 line
  while IFS= read -r line; do
    if (( n == 0 )); then
      hold_type="$line"
    elif codex_is_rate_limit "$line"; then
      hold=1
    else
      hold=0; break
    fi
    n=$(( n + 1 ))
  done <<<"$hold_lines"
  if [[ "$hold_type" == "error" ]] && (( terminal == 0 || killed == 1 )); then hold=0; fi
  if [[ "$hold_type" != "error" && "$hold_type" != "turn.failed" ]]; then hold=0; fi

  if [[ -n "$detail" ]]; then
    if (( hold )); then
      RATE_LIMITED=1
      ENGINE_DETAIL="$(engine_detail_clean "rate-limited: ${detail}")"
    else
      ENGINE_DETAIL="$(engine_detail_clean "$detail")"
    fi
  elif [[ -n "$tail_err" ]]; then
    ENGINE_DETAIL="$(engine_detail_clean "$tail_err")"
  else
    ENGINE_DETAIL="codex produced no final message"
  fi
  return 1
}

