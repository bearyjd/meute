# A fire's own temp directory, sourced by bin/run.sh and bin/meute.
#
# Every temp file a fire makes lives in one directory, created under
# ${MEUTE_TMPDIR:-<state>/tmp} and exported as TMPDIR, so a bare `mktemp` (in
# the runner, lib/fleet.sh, or the engine itself) lands in it. Removing that
# one directory on exit is the whole cleanup: no per-file trap to forget, and
# a full or unwritable /tmp (a tmpfs on most hosts) no longer ends a fire.
# MEUTE_TMPDIR=/tmp restores the old location without a revert.
#
# The name carries the runner's PID (run.<pid>.<random>) so lib/sweep.sh can
# tell a dead run's directory from a live one's.
#
# The caller supplies die(). The directory is mode 700 (mktemp -d).

# The tests of a repo with `setup:` get a directory of their own, <pid> under
# ${MEUTE_TESTS_TMPDIR:-~/.cache/meute}: a Unix socket's path holds about 107
# bytes, and the run's directory uses up too many of them. The run's directory
# links to it (tests-tmp), so whoever removes a run finds it there.

RUN_TMP=""
TESTS_TMP=""

# tmp_init <state-dir>: create the run's directory and point TMPDIR at it.
tmp_init() {
  local parent="${MEUTE_TMPDIR:-$1/tmp}"
  mkdir -p "$parent" && RUN_TMP="$(mktemp -d "${parent}/run.$$.XXXXXX")" \
    || die "cannot create a temp directory under ${parent}"
  export TMPDIR="$RUN_TMP"
}

# tests_tmp_init: TESTS_TMP, made for this run. One that is already there is a
# dead run's: this process holds the PID now. Asked again, this run's own is emptied.
tests_tmp_init() {
  if [[ -n "$TESTS_TMP" ]]; then
    tests_tmp_remove "$RUN_TMP" && mkdir -m 700 "$TESTS_TMP"; return
  fi
  local parent="${MEUTE_TESTS_TMPDIR:-${XDG_CACHE_HOME:-${HOME:-}/.cache}/meute}"
  [[ "$parent" == /* ]] || return 1
  mkdir -p -m 700 "$parent" && parent="$(cd -P "$parent" && pwd)" || return 1
  TESTS_TMP="${parent}/$$"
  ln -s "$TESTS_TMP" "${RUN_TMP}/tests-tmp" && tests_tmp_remove "$RUN_TMP" \
    && mkdir -m 700 "$TESTS_TMP"
}

# dirs_writable DIR: let its owner empty it. A test may leave a directory nobody can
# write to (Go's module cache), which no rm gets past. Directories only: a file may be
# a hard link into a package manager's own store.
# The first pass is the quick one; the second gets into those that could not be read.
dirs_writable() {
  find "$1" -type d ! -perm -u+rwx -exec chmod u+rwx {} + 2>/dev/null || true
  find "$1" -type d ! -perm -u+rwx -exec chmod u+rwx {} \; 2>/dev/null || true
}

# tests_tmp_remove <run-dir>: what its tests-tmp links to, only when that is
# named for the same PID and belongs to this user.
tests_tmp_remove() {
  local target pid="${1##*/run.}"
  [[ -L "$1/tests-tmp" ]] || return 0
  target="$(readlink -- "$1/tests-tmp")" || return 1
  [[ "$target" == /* && "${target##*/}" == "${pid%%.*}" ]] || return 0
  [[ -d "$target" && ! -L "$target" && -O "$target" ]] || return 0
  dirs_writable "$target"
  rm -rf -- "$target"
}

# tmp_cleanup: remove the run's directory, never its parent. Safe to call
# twice, and before tmp_init.
tmp_cleanup() {
  [[ -z "${RUN_TMP:-}" ]] || { tests_tmp_remove "$RUN_TMP" || true; rm -rf "$RUN_TMP"; }
  RUN_TMP=""
}
