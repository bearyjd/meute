"""Count Codex launch reservations under the runner's exclusive state lock."""
import json
import os
import stat
import sys
import time

import week


def reservations(path, policy, reserve=False, now=None):
    """Return (used, admitted). A read-only check never creates the ledger."""
    limit = policy["weekly_codex_runs"]
    if type(limit) is not int or limit < 0:
        raise ValueError("invalid Codex limit")
    if now is None:
        now = int(os.environ.get("MEUTE_NOW") or time.time())
    window = week.current(policy, now)
    start, end = window.start.timestamp(), window.end.timestamp()
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT if reserve else os.O_RDONLY
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except FileNotFoundError:
        if reserve:
            raise
        return 0, limit > 0
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("invalid Codex ledger")
        used = 0
        with os.fdopen(fd, "rb", closefd=False) as rows:
            for line in rows:
                if not line.endswith(b"\n") or not line[:-1].isdigit():
                    raise ValueError("invalid Codex reservation")
                stamp = int(line)
                if stamp > now:
                    raise ValueError("Codex reservation in the future")
                used += start <= stamp < end
        if used >= limit:
            return used, False
        if reserve:
            row = f"{now}\n".encode()
            if os.write(fd, row) != len(row):
                raise OSError("short Codex reservation")
            os.fsync(fd)
            parent = os.open(os.path.dirname(path), os.O_DIRECTORY)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
            used += 1
        return used, True
    finally:
        os.close(fd)


if __name__ == "__main__":
    action, path, settings = sys.argv[1:]
    if action not in ("check", "reserve"):
        sys.exit(1)
    try:
        count, allowed = reservations(path, json.loads(settings), action == "reserve")
    except (OSError, ValueError, OverflowError):
        sys.exit("cannot verify or record Codex weekly usage")
    print(count)
    sys.exit(0 if allowed else 2)
