#!/usr/bin/env bash
#
# Engine adapters for the meute runner. Sourced by bin/run.sh.
#
# Each engine_argv_*/extract_* pair normalises one CLI onto the same four globals:
#   REPORT         the engine's final message (the report body)
#   ENGINE_STATUS  ok | error
#   ENGINE_DETAIL  short reason when status is error
#   COST, TURNS    accounting for state/log, or "-" when unavailable
#   RATE_LIMITED   1 when the provider itself declined with HTTP 429 (claude
#                  only for now -- codex's failure shape is not yet observed)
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
engine_argv_codex() {
  local prompt_file="$1" workdir="$2" last_message="$3" runtime="${4:-host}"
  ENGINE_ARGV_ENGINE="codex"; ENGINE_ARGV=()
  [[ -s "$prompt_file" ]] || return 1
  local sandbox; sandbox="$(codex_sandbox "$runtime" "${WRITES_CODE:-0}")"
  ENGINE_ARGV=( codex exec --json -o "$last_message" -s "$sandbox"
                -c approval_policy="never" --cd "$workdir" --skip-git-repo-check )
  [[ -n "${MEUTE_CODEX_MODEL:-}" ]] && ENGINE_ARGV+=( -m "${MEUTE_CODEX_MODEL}" )
  return 0
}

extract_codex() {
  COST="-"; TURNS="-"
  if [[ -s "$CODEX_LAST" ]]; then
    REPORT="$(cat "$CODEX_LAST")"; ENGINE_STATUS="ok"; ENGINE_DETAIL=""; return 0
  fi
  REPORT=""; ENGINE_STATUS="error"; ENGINE_DETAIL="codex produced no final message"
  return 1
}

