#!/usr/bin/env python3
"""Credential redaction for text meute is about to write to disk.

    python3 lib/redact.py < text > redacted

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

stdlib only; reads bytes and writes bytes, so text in any encoding survives.
"""

from __future__ import annotations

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


def main() -> int:
    sys.stdout.buffer.write(redact(sys.stdin.buffer.read()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
