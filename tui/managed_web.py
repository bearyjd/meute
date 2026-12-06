"""Loopback-only operator credentials and adapter for managed run commands."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess

import receipt_keys


SCOPES = frozenset({"read", "start", "stop", "reconcile"})
TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")
DIGEST = re.compile(r"[0-9a-f]{64}")
RUN_ID = re.compile(r"[0-9a-f]{32}")


def load_credentials(path):
    error = "managed credentials must be a private, owner-owned regular JSON file"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            mode = os.fstat(source.fileno())
            if (not stat.S_ISREG(mode.st_mode) or mode.st_uid != os.geteuid()
                    or mode.st_mode & 0o077 or mode.st_size > 65536):
                raise ValueError(error)
            records = json.loads(source.read(65537))
    except (OSError, ValueError) as exc:
        raise ValueError(error) from exc
    if not isinstance(records, list) or not records:
        raise ValueError("managed credentials must contain at least one operator record")
    credentials = {}
    for record in records:
        if not isinstance(record, dict) or set(record) != {"operator", "sha256", "scopes"}:
            raise ValueError("invalid managed credential record")
        operator, digest, scopes = record["operator"], record["sha256"], record["scopes"]
        if (not isinstance(operator, str) or not receipt_keys.OPERATOR_RE.fullmatch(operator)
                or not isinstance(digest, str) or not DIGEST.fullmatch(digest)
                or digest in credentials or not isinstance(scopes, list) or not scopes
                or any(not isinstance(scope, str) or scope not in SCOPES for scope in scopes)):
            raise ValueError("invalid managed credential record")
        credentials[digest] = (operator, frozenset(scopes))
    return credentials


def authenticate(credentials, header):
    prefix, _, token = header.partition(" ")
    if prefix.lower() != "bearer" or not TOKEN.fullmatch(token):
        return None
    return credentials.get(hashlib.sha256(token.encode("ascii")).hexdigest())


class CommandError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


class Controller:
    def __init__(self, root):
        self.root = Path(root)
        self.script = self.root / "lib" / "managed_runs.py"

    def call(self, operation, *args):
        try:
            process = subprocess.run(
                ["/usr/bin/python3", str(self.script), operation, *args],
                cwd=self.root, capture_output=True, text=True, timeout=20)
            if process.returncode == 0:
                return json.loads(process.stdout)
            error = json.loads(process.stderr.splitlines()[-1]).get("error", "")
        except (OSError, subprocess.TimeoutExpired, ValueError, IndexError, AttributeError):
            error = ""
        messages = {
            "unknown run": (404, "not-found", "Run not found"),
            "key-conflict": (409, "key-conflict", "Request key was used for different input"),
            "writes-disabled": (403, "writes-disabled", "Managed starts are disabled"),
            "fleet-held": (409, "fleet-held", "A managed run is holding the fleet"),
            "run-not-unconfirmed": (409, "run-not-unconfirmed", "The run does not need reconciliation"),
            "reconciliation-evidence-unavailable": (
                409, "reconciliation-evidence-unavailable", "Meute could not verify the run has drained"),

            "selection already consumed": (409, "selection-consumed", "Selection already started"),
            "selection configuration changed": (409, "selection-changed", "Selection configuration changed"),
            "selection is cancelled or expired": (409, "selection-inactive", "Selection is cancelled or expired"),
            "selection is unavailable for this operator": (404, "selection-not-found", "Selection not available"),
            "selection requires a container": (409, "container-run", "Selection requires a container"),
        }
        raise CommandError(*messages.get(error, (503, "unavailable", "Managed run service unavailable")))
