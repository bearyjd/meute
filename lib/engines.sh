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
# The prompt is still an argument here, so it is readable in
# /proc/<pid>/cmdline. codex appends whatever is on stdin to a prompt given
# this way, so the caller must give it an empty one.
engine_argv_codex() {
  local prompt_file="$1" workdir="$2" last_message="$3" runtime="${4:-host}"
  ENGINE_ARGV_ENGINE="codex"
  local sandbox; sandbox="$(codex_sandbox "$runtime" "${WRITES_CODE:-0}")"
  ENGINE_ARGV=( codex exec --json -o "$last_message" -s "$sandbox"
                -c approval_policy="never" --cd "$workdir" --skip-git-repo-check )
  [[ -n "${MEUTE_CODEX_MODEL:-}" ]] && ENGINE_ARGV+=( -m "${MEUTE_CODEX_MODEL}" )
  ENGINE_ARGV+=( "$(cat "$prompt_file")" )
  return 0
}

# The message of a codex failure that is the provider declining for a spent
# pool. A false positive stands the WHOLE fleet down for RATE_LIMIT_HOLD, a
# false negative only wastes slots, so this is deliberately narrow: the
# message must BEGIN with one of two signatures of codex-cli 0.177.0's usage-
# limit error (wording read out of its binary, not seen on a live failure),
# followed by a non-word character or the end of the message:
#   "You've hit your usage limit."   the usage-limit error
#   usage_limit_reached              the same error's code
# Not matched on purpose: "exceeded retry limit, last status: 429" and any
# other 429 wording (codex retries short-lived per-minute limits and overload
# before giving up with that text, so it is not proof of a spent pool; it is
# logged as a plain error with its detail), a bare "429", "rate limit" alone,
# 401 and 5xx -- the same decision as extract_claude: only a spent pool stays
# spent for hours.
codex_is_rate_limit() {
  local m="${1,,}"
  m="${m#"${m%%[![:space:]]*}"}"
  [[ "$m" =~ ^(you[\'\’]ve\ hit\ your\ usage\ limit|usage_limit_reached)([^a-z0-9_]|$) ]]
}

# codex exec --json writes one JSONL event per line to stdout. Used here:
#   turn.completed            one per turn; counted into TURNS. Its usage
#                             (tokens) is NOT logged: codex reports no USD
#                             figure, COST stays "-" and nothing is invented,
#                             since the weekly budget sums cost=.
#   turn.failed  .error.message (else .message)   the run failed
#   error        .message (else .error.message)   a stream error. Also emitted
#                             for retried, survivable failures, so it counts
#                             only when it is the LAST event of the stream (the
#                             run ended on it) -- an early one that codex
#                             recovered from, followed by more events, is
#                             never a failure and never a hold.
# The hold (RATE_LIMITED) comes only from turn.failed's own message or from
# that terminal error event, never from an older error event and never from
# stderr. A turn.failed with an empty message may borrow an older error's text
# for the DETAIL, not for the hold. Lines that are not JSON are skipped. The
# CLI's message goes through engine_detail_clean like claude's. A run is ok
# only with a final message, no turn.failed, and (when the exit status $3 is
# given and nonzero) no terminal error event; the caller adds nonzero rc.
extract_codex() {
  local out="${1:-}" err="${2:-}" rc="${3:-0}"
  COST="-"; TURNS="-"; RATE_LIMITED=0
  local events="" turns=0 failed_n=0 failed="" last_error="" term_error="" msg="" tail_err=""
  local msgs='[(.error.message? // empty), (.message? // empty), (.error? | strings)] | map(strings | select(length > 0)) | .[0] // empty'
  if [[ -n "$out" && -r "$out" ]]; then
    events="$(jq -R -c 'fromjson? | select(type == "object")' "$out" 2>/dev/null)" || events=""
  fi
  if [[ -n "$events" ]]; then
    turns="$(jq -s '[.[] | select(.type == "turn.completed")] | length' <<<"$events" 2>/dev/null)" || turns=0
    [[ "$turns" =~ ^[0-9]+$ ]] || turns=0
    (( turns > 0 )) && TURNS="$turns"
    failed_n="$(jq -s '[.[] | select(.type == "turn.failed")] | length' <<<"$events" 2>/dev/null)" || failed_n=0
    [[ "$failed_n" =~ ^[0-9]+$ ]] || failed_n=0
    failed="$(jq -rs "[.[] | select(.type == \"turn.failed\") | ($msgs)] | last // empty" <<<"$events" 2>/dev/null)" || failed=""
    last_error="$(jq -rs "[.[] | select(.type == \"error\") | ($msgs)] | last // empty" <<<"$events" 2>/dev/null)" || last_error=""
    term_error="$(jq -rs "last | select(.type == \"error\") | ($msgs)" <<<"$events" 2>/dev/null)" || term_error=""
  fi
  local terminal=0
  [[ "$rc" =~ ^[0-9]+$ ]] || rc=0
  (( rc != 0 )) && [[ -n "$term_error" ]] && terminal=1
  if [[ -s "$CODEX_LAST" ]] && (( failed_n == 0 && terminal == 0 )); then
    REPORT="$(cat "$CODEX_LAST")"; ENGINE_STATUS="ok"; ENGINE_DETAIL=""
    if (( rc != 0 )) && [[ -n "$err" && -r "$err" ]]; then
      # The runner turns this into an error; keep the CLI's stderr for it.
      tail_err="$(grep -v '^[[:space:]]*$' "$err" 2>/dev/null | tail -n 1)" || tail_err=""
      [[ -z "$tail_err" ]] || ENGINE_DETAIL="$(engine_detail_clean "$tail_err")"
    fi
    return 0
  fi
  REPORT=""; ENGINE_STATUS="error"
  # A run the runner killed (timeout 124, kill 137, TERM 143) may have been
  # cut off mid-backoff: its last event proves nothing about the pool.
  local hold_msg="$failed"
  case "$rc" in 124|137|143) ;; *) hold_msg="${failed:-$term_error}" ;; esac
  msg="${hold_msg:-$last_error}"
  local from_events=1
  if [[ -z "$msg" && -n "$err" && -r "$err" ]]; then
    tail_err="$(grep -v '^[[:space:]]*$' "$err" 2>/dev/null | tail -n 1)" || tail_err=""
    msg="$tail_err"; from_events=0
  fi
  if [[ -z "$msg" ]]; then
    ENGINE_DETAIL="codex produced no final message"
  elif (( from_events )) && [[ -n "$hold_msg" ]] && codex_is_rate_limit "$hold_msg"; then
    RATE_LIMITED=1
    ENGINE_DETAIL="$(engine_detail_clean "rate-limited: ${msg}")"
  else
    ENGINE_DETAIL="$(engine_detail_clean "$msg")"
  fi
  return 1
}

