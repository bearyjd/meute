#!/usr/bin/env python3
"""Credential redaction for text meute is about to write to disk.

    python3 lib/redact.py < text > redacted
    python3 lib/redact.py --tail BYTES FILE    the end of a log, for a prompt: tail()

A report quotes whatever the engine said, and an engine's error line quotes
whatever the CLI said; either can carry a credential-bearing remote URL or a
token pasted into a config file. Both pass through this filter on the way to
reports/ and state/log (meute-resilience-plan.md P2.4, R21).

These shapes are removed, and nothing else is touched:
  a JWT (eyJ...eyJ...sig)    -> [REDACTED]
  Bearer <token of 20+ chars with a digit> -> Bearer [REDACTED]
  scheme://user:secret@host  -> scheme://user:[REDACTED]@host
  scheme://<long token>@host -> scheme://[REDACTED]@host
  the common token prefixes  -> <prefix>[REDACTED]

stdlib only; reads bytes and writes bytes, so text in any encoding survives
(--tail writes UTF-8, which is what an engine reads).
"""

from __future__ import annotations

import os
import re
import sys

MARK = b"[REDACTED]"

# The userinfo's password part: everything up to the last @ of the
# authority, so an unencoded @ in the password does not leave its tail behind.
URL_SECRET_RE = re.compile(rb"([A-Za-z][A-Za-z0-9+.-]*://[^\s/:@]*:)[^\s/?#]+(@)")

# A token used as the bare username (legacy 40-hex GitHub PAT, Azure DevOps,
# Bitbucket: https://<token>@host). Twenty characters is longer than any
# ordinary username, so https://git@host is left alone.
URL_USER_TOKEN_RE = re.compile(rb"([A-Za-z][A-Za-z0-9+.-]*://)[A-Za-z0-9_-]{20,}(@)")

# Prefix, then the body that must follow it. The bodies are long enough that
# ordinary words starting "sk-" or "ghp_" in prose are not mistaken for one.
TOKEN_RE = re.compile(
    rb"(?<![A-Za-z0-9_-])("
    rb"gh[pousr]_|github_pat_|glpat-|sk-ant-|sk-proj-|sk-|xox[abeoprs]-|AKIA|AIza"
    rb")[A-Za-z0-9_-]{16,}"
)

# A JWT (three base64url segments, the first two starting eyJ, i.e. a JSON
# object header and payload) and an Authorization bearer credential. The
# bearer body must be 20+ token characters and contain a digit, so prose such
# as "bearer authentication" or "Bearer of bad news" is left alone.
JWT_RE = re.compile(
    rb"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
)
BEARER_RE = re.compile(
    rb"(\b[Bb]earer[ \t]+)(?=[A-Za-z0-9._~+/=-]*[0-9])[A-Za-z0-9._~+/=-]{20,}"
)


def redact(data: bytes) -> bytes:
    data = JWT_RE.sub(MARK, data)
    data = BEARER_RE.sub(rb"\1" + MARK, data)
    data = URL_SECRET_RE.sub(rb"\1" + MARK + rb"\2", data)
    data = URL_USER_TOKEN_RE.sub(rb"\1" + MARK + rb"\2", data)
    return TOKEN_RE.sub(rb"\1" + MARK, data)


# More than a token is long.
MARGIN = 4096
# The word a read may have begun inside, and the next one on its line: "Bearer" is
# what gives the word after it away.
CUT_RE = re.compile(rb"\S*(?:\n|[^\S\n]+\S*|$)")
# Colour and cursor codes, then every control character but tab and newline.
TERMINAL_RE = re.compile("\x1b\\[[0-9;?]*[A-Za-z]|[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def tail(path: str, limit: int) -> bytes:
    """At most the last `limit` bytes of a log, redacted, as valid UTF-8 without terminal codes.

    A cut through a token leaves a piece no pattern knows, and one through a
    character leaves bytes that make codex refuse the whole prompt. So the read
    starts MARGIN early, and the words it began in are dropped after the redaction:
    not all of MARGIN, since a log that is mostly colour codes has little else left.
    """
    with open(path, "rb") as log:
        size = log.seek(0, os.SEEK_END)
        early = max(0, size - limit - MARGIN)
        log.seek(early)
        data = log.read()
    data = redact(TERMINAL_RE.sub("", data.decode("utf-8", "ignore")).encode())
    if early:
        data = data[min(CUT_RE.match(data).end(), MARGIN):]
    return data[-limit:].decode("utf-8", "ignore").encode()


def main() -> int:
    if sys.argv[1:2] == ["--tail"]:
        sys.stdout.buffer.write(tail(sys.argv[3], int(sys.argv[2])))
        return 0
    sys.stdout.buffer.write(redact(sys.stdin.buffer.read()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
