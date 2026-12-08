#!/usr/bin/env python3
"""Immutable run selections (roadmap 3.2): an operator's staged intent to run
one read-only manifest task, and nothing more.

A selection names `repo/task` for a slot, is checked against the manifest the
scheduler would use, and is written once under state/run-selections/:

    <selection_id>.json        the record; created by temp + fsync + link +
                               directory fsync, never rewritten, renamed or
                               appended to
    <selection_id>.cancelled   the owner's cancel marker, created the same way

Its status is derived, never stored:

    consumed   state/runs/<run_id>/ exists (run_id = sha256("run\\0" + id)[:32])
    cancelled  the .cancelled marker exists
    expired    now >= expires_at_epoch
    staged     none of the above

Staging starts nothing. This module takes no lock, reads the manifest and the
policy override read-only, writes only under state/run-selections/, and calls
nothing in the runner; bin/run.sh never reads state/run-selections/. Starting a
selection (and creating state/runs/) is a later slice.

    selection_id = scope_hash(operator, "run.select", request_key)[:32]

with the operator and key grammar of lib/receipt_keys.py, shared with every
other receipt writer.

CLI (bin/meute select ...): JSON on stdout; exit 0 ok, 1 rejected (the code is
the body's "error"), 2 usage, 70 internal error (e.g. an unwritable state/).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import manifest  # noqa: E402  (plan_queue imports from the loaded schema)
import plan_queue  # noqa: E402
import receipt_keys as rk  # noqa: E402

VERSION = 1
OPERATION = "run.select"
DEFAULT_TTL_S = 900
MAX_TTL_S = 3600
DIRNAME = "run-selections"
ID_RE = re.compile(r"[0-9a-f]{32}")
TTL_RE = re.compile(r"([0-9]{1,5})([smh]?)")
PRODUCT_TASK_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,127}/[0-9]+")
PRODUCT_TASK_MAX = 160
STATUSES = ("staged", "expired", "cancelled", "consumed")
REJECTIONS = ("not-enrolled", "task-not-allowed", "slot-not-allowed", "bad-input",
              "writes-disabled", "key-conflict")


class Rejected(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail


# ---------------------------------------------------------------- naming ---

def selection_id(operator: str, key: str) -> str:
    return rk.scope_hash(operator, OPERATION, key)[:32]


def run_id(sel_id: str) -> str:
    return hashlib.sha256(b"run\0" + sel_id.encode("ascii")).hexdigest()[:32]


def selections_dir(state_dir: str) -> str:
    return os.path.join(state_dir, DIRNAME)


def record_path(state_dir: str, sel_id: str) -> str:
    return os.path.join(selections_dir(state_dir), f"{sel_id}.json")


def cancel_path(state_dir: str, sel_id: str) -> str:
    return os.path.join(selections_dir(state_dir), f"{sel_id}.cancelled")


def run_dir(state_dir: str, sel_id: str) -> str:
    return os.path.join(state_dir, "runs", run_id(sel_id))


def iso(epoch: int) -> str:
    """UTC, so the stamp never depends on the caller's TZ."""
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="seconds")


def parse_ttl(raw) -> int:
    """`900`, `90s`, `15m`, `1h` -> seconds in 1..3600, else bad-input."""
    if isinstance(raw, bool):
        raise Rejected("bad-input", "ttl must be 1s..1h")
    if isinstance(raw, int):
        secs = raw
    else:
        match = TTL_RE.fullmatch(str(raw))
        if not match:
            raise Rejected("bad-input", "ttl must be N, Ns, Nm or Nh (1s..1h)")
        secs = int(match.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[match.group(2)]
    if not 1 <= secs <= MAX_TTL_S:
        raise Rejected("bad-input", "ttl must be 1s..1h")
    return secs


def payload_sha256(repo: str, task: str, slot: str, ttl_s: int, product_task) -> str:
    return rk.payload_hash({"op": OPERATION, "repo": repo, "task": task, "slot": slot,
                            "ttl_s": ttl_s, "product_task": product_task or ""})


# ------------------------------------------------------------ filesystem ---

def _fsync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _ensure_dir(path: str) -> None:
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        return
    _fsync_dir(path)
    _fsync_dir(os.path.dirname(path))


def _link_once(directory: str, target: str, obj: dict) -> bool:
    """Exclusive create of `target`: temp + fsync + link + directory fsync.

    True when this call created it, False when it already existed (left as is).
    """
    data = (json.dumps(obj, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(tmp, target)
            created = True
        except FileExistsError:
            created = False
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
    _fsync_dir(directory)
    return created


UNREADABLE = {"unreadable": True}


def _read_json(path: str):
    """The parsed file, None when it is absent, UNREADABLE when it cannot be parsed."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        return UNREADABLE


def _read_bytes(path: str) -> bytes:
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except FileNotFoundError:
        return b""


# ---------------------------------------------------------------- record ---

def config_rev(manifest_bytes: bytes, policy_bytes: bytes, policy_path: str) -> str:
    """The configuration a selection was checked against: the manifest's bytes,
    the policy override's bytes (empty when absent) and where it was looked for."""
    return hashlib.sha256(b"manifest\0" + manifest_bytes + b"\0policy\0" + policy_bytes
                          + b"\0" + policy_path.encode("utf-8")).hexdigest()


def entry_digest(entry: dict, project: dict, task: dict, template_bytes: bytes) -> str:
    """The runner entry with its path and template as WRITTEN in the manifest
    (not expanded against HOME or the checkout), plus the template's sha256."""
    source = {**entry, "path": str(project["path"]), "template": str(task["template"]),
              "template_sha256": hashlib.sha256(template_bytes).hexdigest()}
    return rk.payload_hash(source)


def _check_inputs(operator, key, repo, task, slot, product_task) -> None:
    for name, value, grammar in (("operator", operator, rk.OPERATOR_RE),
                                 ("request key", key, rk.KEY_RE),
                                 ("repo", repo, manifest.SAFE_NAME),
                                 ("task", task, manifest.SAFE_NAME)):
        if not isinstance(value, str) or not grammar.fullmatch(value) or "\n" in value:
            raise Rejected("bad-input", f"invalid {name}")
    if slot not in manifest.VALID_SLOTS:
        raise Rejected("bad-input", "slot must be daily or weekly")
    if product_task is not None and (
            not isinstance(product_task, str) or len(product_task) > PRODUCT_TASK_MAX
            or not PRODUCT_TASK_RE.fullmatch(product_task)):
        raise Rejected("bad-input", "product task must be <name>/<number>")


def _validated_entry(data: dict, root: str, repo: str, task: str, slot: str):
    """The manifest's own queue entry for repo/task in this slot, or a rejection."""
    tiers = manifest.checked_tiers(data)
    tasks = manifest.checked_tasks(data, tiers, root)
    queue = manifest.build_queue(data, slot, root)
    key = f"{repo}/{task}"
    matches = [e for e in queue if e.get("key") == key]
    # Every section the queue is built from, normalised as it normalises them
    # (a triage entry's path is defaulted, and entry_digest reads it).
    named = [p for kind in ("triage", "repos", "community")
             for p in manifest.checked_projects(data, kind, tasks, root) if p["name"] == repo]
    listing = [p for p in named if task in (p.get("tasks") or [])]
    if not matches:
        if not named:
            raise Rejected("not-enrolled", f"{repo} is not in the manifest")
        if not listing:
            raise Rejected("task-not-allowed", f"{task} is not a task of {repo}")
        if slot not in (tasks[task].get("slots") or list(manifest.VALID_SLOTS)):
            raise Rejected("slot-not-allowed", f"{task} does not run in the {slot} slot")
        raise Rejected("task-not-allowed", f"{key} is not a plain queue entry")
    entry = matches[0]
    if len(matches) != 1 or entry.get("writes_code") is not False \
            or entry.get("stage_entry") is not False or entry.get("ticket_id") != "":
        raise Rejected("task-not-allowed", f"{key} is not a read-only task without a ticket")
    if plan_queue.plan_task_class(tasks[task], tiers[tasks[task]["tier"]]) != "local":
        raise Rejected("task-not-allowed", f"{key} reaches beyond the checkout")
    return entry, listing[0], tasks[task]


def _replay(existing, operator: str, payload: str) -> dict:
    if isinstance(existing, dict) and existing.get("operator") == operator \
            and existing.get("payload_sha256") == payload:
        return existing
    raise Rejected("key-conflict", "this request key was used for a different selection")


def stage(state_dir: str, manifest_path: str, *, repo: str, task: str, slot: str,
          operator: str, key: str, now: int, ttl_s=DEFAULT_TTL_S, product_task=None,
          policy_path=None) -> tuple[int, dict]:
    """Validate and write one selection. (0, body) or (1, {"error": code, ...})."""
    try:
        if not rk.writes_enabled(state_dir):
            raise Rejected("writes-disabled",
                           "state/fleet-writes.enabled is absent or not a passing record")
        _check_inputs(operator, key, repo, task, slot, product_task)
        ttl_s = parse_ttl(ttl_s)
        if isinstance(now, bool) or not isinstance(now, int):
            raise Rejected("bad-input", "now must be an integer epoch")
        domain = os.path.realpath(state_dir)
        selection_database(domain)
        # domain_root is the parent of state_dir as given (MEUTE_ROOT), not of its
        # realpath: a symlinked state/ must not move template/stage resolution.
        root = os.path.dirname(os.path.abspath(state_dir))
        sel_id = selection_id(operator, key)
        payload = payload_sha256(repo, task, slot, ttl_s, product_task)
        path = record_path(domain, sel_id)
        existing = _read_json(path)
        if existing is not None:
            return 0, _body(domain, _replay(existing, operator, payload), now, created=False)

        policy_path = os.path.abspath(policy_path or os.path.join(domain, "policy-override"))
        manifest_bytes = _read_bytes(manifest_path)
        policy_bytes = _read_bytes(policy_path)
        try:
            data = manifest.parse_manifest(manifest_bytes.decode("utf-8"), manifest_path)
            entry, project, task_def = _validated_entry(data, root, repo, task, slot)
            with open(entry["template"], "rb") as template:
                digest = entry_digest(entry, project, task_def, template.read())
        except (manifest.ManifestError, manifest.yaml.YAMLError, UnicodeDecodeError) as exc:
            raise Rejected("not-enrolled", f"manifest refused: {exc}") from exc
        record = {
            "version": VERSION,
            "selection_id": sel_id,
            "operator": operator,
            "request_key": key,
            "payload_sha256": payload,
            "domain": domain,
            "repo": repo,
            "task": task,
            "slot": slot,
            "product_task": product_task,
            "engine": entry["engine"],
            "config_rev": config_rev(manifest_bytes, policy_bytes, policy_path),
            "entry_digest": digest,
            "created_at": iso(now),
            "created_at_epoch": now,
            "expires_at": iso(now + ttl_s),
            "expires_at_epoch": now + ttl_s,
            "ttl_s": ttl_s,
        }
        directory = selections_dir(domain)
        _ensure_dir(directory)
        if _link_once(directory, path, record):
            return 0, _body(domain, record, now, created=True)
        # Lost a race with a concurrent stage of the same key: theirs stands.
        return 0, _body(domain, _replay(_read_json(path), operator, payload), now, created=False)
    except Rejected as rej:
        return 1, {"error": rej.code, "detail": rej.detail}


def load(state_dir: str, sel_id: str):
    """The stored record, None when there is none, UNREADABLE when it is damaged
    (never repaired or replaced). Never writes."""
    if not isinstance(sel_id, str) or not ID_RE.fullmatch(sel_id):
        return None
    record = _read_json(record_path(state_dir, sel_id))
    if record is None:
        return None
    if not isinstance(record, dict) or record.get("selection_id") != sel_id \
            or isinstance(record.get("expires_at_epoch"), bool) \
            or not isinstance(record.get("expires_at_epoch"), int):
        return UNREADABLE
    return record


def selection_database(state_dir: str) -> Path | None:
    state = Path(state_dir)
    if not rk.managed_store_expected(state):
        return None
    path = state / "managed-runs" / "runs.sqlite3"
    if not path.is_file():
        raise OSError("initialized managed run database is missing or unavailable")
    return path


def selection_consumed(state_dir: str, sel_id: str) -> bool:
    if os.path.lexists(run_dir(state_dir, sel_id)):
        return True
    path = selection_database(state_dir)
    if path is None:
        return False
    # The managed start receipt claims a selection before entering systemd.
    # A cancellation before admission can leave a receipt without a worker
    # marker. Keep selection status consistent with that single-use claim.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("SELECT 1 FROM runs WHERE selection=?", (sel_id,)).fetchone() is not None


def status(state_dir: str, record: dict, now: int) -> str:
    """consumed > cancelled > expired > staged; expiry compares *_epoch ints only."""
    sel_id = record["selection_id"]
    if selection_consumed(state_dir, sel_id):
        return "consumed"
    if os.path.lexists(cancel_path(state_dir, sel_id)):
        return "cancelled"
    if now >= record["expires_at_epoch"]:
        return "expired"
    return "staged"


def _body(state_dir: str, record: dict, now: int, **extra) -> dict:
    sel_id = record["selection_id"]
    return {**extra, "selection": record, "status": status(state_dir, record, now),
            "run_id": run_id(sel_id), "cancel": _read_json(cancel_path(state_dir, sel_id))}


def show(state_dir: str, sel_id: str, now: int) -> tuple[int, dict]:
    if not isinstance(sel_id, str) or not ID_RE.fullmatch(sel_id):
        return 1, {"error": "bad-input", "detail": "a selection id is 32 lowercase hex"}
    record = load(state_dir, sel_id)
    if record is None:
        return 1, {"error": "not-found", "detail": f"no selection {sel_id}"}
    if record is UNREADABLE:
        return 1, {"error": "unreadable", "detail": f"selection {sel_id} is damaged"}
    return 0, _body(state_dir, record, now)


def cancel(state_dir: str, sel_id: str, operator: str, now: int) -> tuple[int, dict]:
    """The owner's cancel: idempotent, refused once the selection is consumed."""
    if not isinstance(sel_id, str) or not ID_RE.fullmatch(sel_id):
        return 1, {"error": "bad-input", "detail": "a selection id is 32 lowercase hex"}
    if not isinstance(operator, str) or not rk.OPERATOR_RE.fullmatch(operator):
        return 1, {"error": "bad-input", "detail": "invalid operator"}
    record = load(state_dir, sel_id)
    if record is None:
        return 1, {"error": "not-found", "detail": f"no selection {sel_id}"}
    if record is UNREADABLE:
        return 1, {"error": "unreadable", "detail": f"selection {sel_id} is damaged"}
    if record.get("operator") != operator:
        return 1, {"error": "operator-mismatch", "detail": "only the selection's operator may cancel it"}
    consumed = {"error": "consumed", "detail": "the selection has already been used to request a run",
                "run_id": run_id(sel_id)}
    if selection_consumed(state_dir, sel_id):
        return 1, consumed
    created = _link_once(selections_dir(state_dir), cancel_path(state_dir, sel_id),
                         {"cancelled_at": iso(now), "cancelled_at_epoch": now,
                          "operator": operator})
    # A run claimed between the check above and the link wins.
    if selection_consumed(state_dir, sel_id):
        return 1, consumed
    return 0, _body(state_dir, record, now, cancelled=created)


# ------------------------------------------------------------------- CLI ---

class _Usage(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise _Usage(message)


def _parser() -> argparse.ArgumentParser:
    p = _Parser(prog="meute select", allow_abbrev=False, add_help=False)
    p.add_argument("--state-dir", required=True)
    p.add_argument("--manifest", required=True)
    p.add_argument("--policy-file", default=None)
    sub = p.add_subparsers(dest="verb", required=True, parser_class=_Parser)
    s = sub.add_parser("stage", allow_abbrev=False, add_help=False)
    for flag in ("repo", "task", "slot", "operator", "key"):
        s.add_argument(f"--{flag}", required=True)
    s.add_argument("--ttl", default=str(DEFAULT_TTL_S))
    s.add_argument("--product-task", default=None)
    sh = sub.add_parser("show", allow_abbrev=False, add_help=False)
    sh.add_argument("id")
    sh.add_argument("--json", action="store_true")
    c = sub.add_parser("cancel", allow_abbrev=False, add_help=False)
    c.add_argument("id")
    c.add_argument("--operator", required=True)
    return p


def _now(env) -> int:
    raw = env.get("MEUTE_NOW")
    if env.get("MEUTE_TEST") == "1" and raw is not None:
        if not re.fullmatch(r"[0-9]{1,12}", raw):
            raise _Usage("MEUTE_NOW must be an integer epoch")
        return int(raw)
    return int(time.time())


def _emit(code: int, body: dict, compact: bool = True) -> int:
    sys.stdout.write((json.dumps(body, sort_keys=True) if compact
                      else json.dumps(body, sort_keys=True, indent=2)) + "\n")
    sys.stdout.flush()
    return code


def main(argv=None) -> int:
    os.umask(0o077)
    try:
        args = _parser().parse_args(argv)
        now = _now(os.environ)
    except _Usage as exc:
        return _emit(2, {"error": "usage", "detail": str(exc)})
    try:
        return _dispatch(args, now)
    except Exception as exc:  # never exit 1: the caller reads 1 as "rejected, nothing written"
        sys.stderr.write(f"meute: select: internal error: {type(exc).__name__}: {exc}\n")
        return _emit(70, {"error": "internal"})


def _dispatch(args, now: int) -> int:
    if args.verb == "stage":
        code, body = stage(args.state_dir, args.manifest, repo=args.repo, task=args.task,
                           slot=args.slot, operator=args.operator, key=args.key, now=now,
                           ttl_s=args.ttl, product_task=args.product_task,
                           policy_path=args.policy_file)
        return _emit(code, body)
    if args.verb == "show":
        code, body = show(args.state_dir, args.id, now)
        return _emit(code, body, compact=args.json or code != 0)
    code, body = cancel(args.state_dir, args.id, args.operator, now)
    return _emit(code, body)


if __name__ == "__main__":
    sys.exit(main())
