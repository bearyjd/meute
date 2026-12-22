"""Loopback-only operator credentials and adapter for managed run commands."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import subprocess
import tempfile
import threading

import receipt_keys


API_VERSION = 1
# Optional routes a client can detect on GET session; a Meute without the field
# has none of them. Additions only, never removals.
CAPABILITIES = ("results", "repos")
LIST_DEFAULT = 50
LIST_MAX = 200
# Stable error codes for responses that are not produced by a managed command.
STATUS_CODES = {400: "bad-request", 401: "unauthorized", 403: "forbidden",
                404: "not-found", 500: "internal-error", 503: "unavailable"}
SCOPES = frozenset({"read", "start", "stop", "reconcile", "budget", "repos"})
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
    """Return (operator, scopes) for a valid Bearer token, else None (fails closed)."""
    try:
        prefix, _, token = header.partition(" ")
        if prefix.lower() != "bearer" or not TOKEN.fullmatch(token):
            return None
        presented = hashlib.sha256(token.encode("ascii")).hexdigest().encode("ascii")
        found = None
        for digest, identity in credentials.items():  # no early exit on a match
            if hmac.compare_digest(presented, digest.encode("ascii")):
                found = identity
        return found
    except Exception:
        return None


def shared_digests(first, second):
    """Digests present in two loaded credential tables (they must be disjoint)."""
    return sorted(set(first) & set(second))


def require_distinct(credentials, other_path):
    """Refuse to start when another listener's credentials share a token digest."""
    shared = shared_digests(credentials, load_credentials(other_path))
    if shared:
        raise ValueError("the browser and Paseo credential files share a token; "
                         "issue each listener its own token")


MESSAGES = {
    "unknown run": (404, "not-found", "Run not found"),
    "key-conflict": (409, "key-conflict", "Request key was used for different input"),
    "writes-disabled": (403, "writes-disabled", "Managed starts are disabled"),
    "fleet-held": (409, "fleet-held", "A managed run is holding the fleet"),
    "run-active": (409, "run-active", "Another managed run is launching or running"),
    "systemd too old for managed runs": (
        503, "systemd-too-old", "systemd is too old for managed runs; Meute needs systemd 254 or newer"),
    "run-not-unconfirmed": (409, "run-not-unconfirmed", "The run does not need reconciliation"),
    "reconciliation-evidence-unavailable": (
        409, "reconciliation-evidence-unavailable", "Meute could not verify the run has drained"),

    "selection already consumed": (409, "selection-consumed", "Selection already started"),
    "selection configuration changed": (409, "selection-changed", "Selection configuration changed"),
    "selection is cancelled or expired": (409, "selection-inactive", "Selection is cancelled or expired"),
    "selection is unavailable for this operator": (404, "selection-not-found", "Selection not available"),
    "selection requires a container": (409, "container-run", "Selection requires a container"),
}
UNAVAILABLE = (503, "unavailable", "Managed run service unavailable")


class CommandError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


class Controller:
    def __init__(self, root):
        self.root = Path(root)
        self.script = self.root / "lib" / "managed_runs.py"

    def check_admission(self):
        try:
            if not receipt_keys.managed_store_expected(self.root / "state"):
                return
        except OSError as exc:
            raise CommandError(503, "unavailable", "Managed run service unavailable") from exc
        self.call("_gate", "--required")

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
        raise CommandError(*MESSAGES.get(error, UNAVAILABLE))

    def manifest(self):
        """The manifest `meute` itself would use: MEUTE_MANIFEST, repos.local.yaml, repos.yaml."""
        override = os.environ.get("MEUTE_MANIFEST")
        if override:
            return os.path.abspath(override)
        local = self.root / "repos.local.yaml"
        return str(local if local.is_file() else self.root / "repos.yaml")

    def budget(self, *args):
        """Run `manifest.py show-budget|set-budget`; returns its JSON line or raises CommandError."""
        operation, rest = args[0], args[1:]
        try:
            process = subprocess.run(
                ["/usr/bin/python3", str(self.root / "lib" / "manifest.py"), operation,
                 self.manifest(), *rest],
                cwd=self.root, capture_output=True, text=True, timeout=20,
                env={**os.environ, "MEUTE_ROOT": str(self.root)})
            if process.returncode == 0:
                return json.loads(process.stdout)
            message = (process.stderr.strip().splitlines() or [""])[-1]
        except (OSError, subprocess.TimeoutExpired, ValueError):
            raise CommandError(*UNAVAILABLE) from None
        # stderr is never relayed: it can quote paths and manifest text. Match on it, answer fixed.
        if "changed meanwhile" in message:
            raise CommandError(409, "budget-changed",
                               "The ceiling changed since it was read; read it again")
        if "repos.yaml" in message and "refusing" in message:
            raise CommandError(409, "budget-unwritable",
                               "No repos.local.yaml: create it before the budget can be changed")
        raise CommandError(400, "budget-refused",
                           "The budget change was refused; check the amount and the manifest on the host")

    def recover(self):
        """Run the recovery pass; never raises, returns whether it completed."""
        try:
            process = subprocess.run(["/usr/bin/python3", str(self.script), "recover"],
                                     cwd=self.root, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE, timeout=120)
            if process.stderr:
                text = process.stderr[-2000:].decode("utf-8", "replace").strip()
                print("managed-recover: " + text.replace("\n", "\nmanaged-recover: "),
                      file=sys.stderr, flush=True)
            return process.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False


class RecoveryLoop:
    """Runs recovery at listener start and then periodically, off the request path.

    The recovery pass takes its own flock, so this is safe next to the timer
    and next to a recovery spawned by a stop request.
    """

    def __init__(self, controller, interval=30.0):
        self.controller = controller
        self.interval = min(max(float(interval), 1.0), 300.0)
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, name="managed-recovery", daemon=True)

    def _run(self):
        while not self._done.is_set():
            try:
                self.controller.recover()
            except Exception:
                pass  # The next pass retries; the listener keeps serving.
            self._done.wait(self.interval)

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._done.set()
        self._thread.join(5)


def create_credential(path, operator, scopes, plaintext_path=None):
    """Add one operator record to the credentials file and return the new token.

    Only the SHA-256 digest is stored. An existing operator, plaintext file or
    unreadable credentials file is never overwritten.
    """
    scopes = sorted(set(scopes))
    if not receipt_keys.OPERATOR_RE.fullmatch(operator):
        raise ValueError("invalid operator name")
    if not scopes or any(scope not in SCOPES for scope in scopes):
        raise ValueError("scopes must be a non-empty subset of " + ",".join(sorted(SCOPES)))
    path = Path(path)
    records = []
    if os.path.lexists(path):
        load_credentials(path)  # enforces ownership, mode and record validity
        records = json.loads(path.read_text())
        if any(record["operator"] == operator for record in records):
            raise ValueError(f"operator {operator} already has a credential; refusing to overwrite")
    token = secrets.token_urlsafe(32)
    records.append({"operator": operator, "sha256": hashlib.sha256(token.encode()).hexdigest(),
                    "scopes": scopes})
    plain = None
    if plaintext_path is not None:
        fd = os.open(plaintext_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        plain = Path(plaintext_path)
        with os.fdopen(fd, "w") as handle:
            json.dump({"token": token}, handle)
            handle.write("\n")
    try:
        fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".credentials-")
        try:
            with os.fdopen(fd, "w") as handle:
                os.fchmod(handle.fileno(), 0o600)
                json.dump(records, handle, indent=2)
                handle.write("\n")
            os.replace(temporary, path)
        except BaseException:
            os.unlink(temporary)
            raise
    except BaseException:
        if plain is not None:
            plain.unlink(missing_ok=True)
        raise
    return token
