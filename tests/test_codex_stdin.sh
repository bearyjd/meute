# codex's prompt travels on stdin, never in argv (#51, mirroring claude in
# #85). Sourced from tests/test_meute.sh, which supplies REPO, FIXTURE and the
# ok/bad/is/has/hasnt helpers; nothing here runs on its own.

test_codex_prompt_stdin() {
  local root="$FIXTURE/codex-stdin"; mkdir -p "$root"
  local prompt="$root/prompt" argv

  # A prompt with the awkward parts: leading dash, quotes, a blank line, no
  # trailing newline on the last line, and enough bulk to be a real prompt.
  { printf -- '--not-a-flag "quoted" $(not run) `nor this`\n\n'
    head -c 70000 /dev/zero | tr '\0' 'x'; printf '\nLAST-LINE'; } > "$prompt"

  argv="$( source "$REPO/lib/engines.sh"
           WRITES_CODE=0 MEUTE_CODEX_MODEL= engine_argv_codex "$prompt" /work /out/last host
           printf '%s\n' "${ENGINE_ARGV[@]}" )"
  hasnt "codex stdin: no prompt text in argv" "$argv" "not-a-flag"
  hasnt "codex stdin: ...nor its tail"        "$argv" "LAST-LINE"
  is    "codex stdin: argv is flags only (no positional prompt)" \
        "$(tail -1 <<< "$argv")" "--skip-git-repo-check"

  # A pinned model must not displace anything or add a prompt.
  argv="$( source "$REPO/lib/engines.sh"
           WRITES_CODE=0 MEUTE_CODEX_MODEL=m1 engine_argv_codex "$prompt" /work /out/last host
           printf '%s\n' "${ENGINE_ARGV[@]}" )"
  is    "codex stdin: with a model, still no positional prompt" "$(tail -1 <<< "$argv")" "m1"

  # An empty prompt file is refused, with no argv to run.
  : > "$root/empty"
  local rc=0 n
  n="$( source "$REPO/lib/engines.sh"
        WRITES_CODE=0 MEUTE_CODEX_MODEL= engine_argv_codex "$root/empty" /work /out/last host \
          || echo "rc=$?"
        echo "argc=${#ENGINE_ARGV[@]}" )"
  has "codex stdin: an empty prompt file is refused" "$n" "rc=1"
  has "codex stdin: ...and leaves no argv to run"    "$n" "argc=0"
  n="$( source "$REPO/lib/engines.sh"
        engine_argv_codex "$root/does-not-exist" /work /out/last host || echo "rc=$?" )"
  has "codex stdin: a missing prompt file is refused too" "$n" "rc=1"

  # The runner's dispatch: both runtimes feed the prompt file, and an empty
  # prompt aborts the entry rather than running the engine.
  is "codex stdin: run.sh feeds the prompt file on the host" \
     "$(grep -c 'engine_stdin="\$prompt_file"; engine_cd=( : )' "$REPO/bin/run.sh")" "1"
  is "codex stdin: run.sh names it for the container" \
     "$(grep -A3 'codex)  engine_argv_codex  "\$prompt_file" /work' "$REPO/bin/run.sh" \
        | grep -c 'CONTAINER_PROMPT_FILE="\$prompt_file"')" "1"
  is "codex stdin: an empty prompt aborts the entry on both sides" \
     "$(grep -c 'abort_precondition "\$entry" "empty prompt"' "$REPO/bin/run.sh")" "2"

  # Byte for byte through the same redirection run.sh uses, with a stub that
  # records argv and stdin. Command substitution would eat the trailing
  # newline, so the comparison is cmp.
  cat > "$root/codex" <<'STUB'
#!/usr/bin/env bash
cat > "$(dirname "$0")/got-stdin"
printf '%s\n' "$@" > "$(dirname "$0")/got-args"
STUB
  chmod +x "$root/codex"
  ( source "$REPO/lib/engines.sh"
    WRITES_CODE=0 MEUTE_CODEX_MODEL= engine_argv_codex "$prompt" "$root" "$root/last" host
    "$root/codex" "${ENGINE_ARGV[@]:1}" < "$prompt" > /dev/null )
  cmp -s "$prompt" "$root/got-stdin" \
    && ok  "codex stdin: the rendered prompt arrives byte for byte" \
    || bad "codex stdin: the rendered prompt arrives byte for byte" \
           "$(wc -c < "$root/got-stdin") of $(wc -c < "$prompt") bytes"
  is "codex stdin: the stub's argv holds no prompt text" \
     "$(grep -c 'LAST-LINE\|not-a-flag' "$root/got-args")" "0"

  # In a container: -i and --detach-keys= come from CONTAINER_PROMPT_FILE.
  local entry
  entry="$(jq -cn --arg tag "$P2_IMAGE" --arg digest "$P2_DIGEST" \
    '{repo:"alpha", image:{tag:$tag, digest:$digest}, network:"none", timeout_seconds:1800,
      engine:"codex", writes_code:false}')"
  cat > "$root/podman" <<STUB
#!/usr/bin/env bash
case "\$*" in
  *"image inspect"*) printf '%s %s\n' "$P2_DIGEST" "$P2_ID" ;;
  *) printf '10.89.14.10\n' ;;
esac
STUB
  chmod +x "$root/podman"
  ( source "$REPO/lib/container.sh"
    export MEUTE_PODMAN="$root/podman"
    container_ready "$entry" >/dev/null 2>&1
    source "$REPO/lib/engines.sh"
    WRITES_CODE=0 MEUTE_CODEX_MODEL= engine_argv_codex "$prompt" /work /out/codex-last container
    mkdir -p "$root/work" "$root/out"
    CONTAINER_PROMPT_FILE="$prompt"
    ENGINE_ARGV_ENGINE=codex
    container_argv "$entry" build codex "$root/work" "$root/out" -- "${ENGINE_ARGV[@]}"
    printf '%s\n' "${CONTAINER_ARGV[@]}" ) > "$root/argv-container" 2>/dev/null
  is "codex stdin (container): podman run is given -i" \
     "$(grep -cx -- '-i' "$root/argv-container")" "1"
  is "codex stdin (container): ...with detach keys off" \
     "$(grep -cx -- '--detach-keys=' "$root/argv-container")" "1"
  is "codex stdin (container): no prompt text on the podman command" \
     "$(grep -c 'LAST-LINE\|not-a-flag' "$root/argv-container")" "0"
}
