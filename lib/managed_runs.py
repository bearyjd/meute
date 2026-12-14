#!/usr/bin/env python3
"""Local prototype for individually supervised Linux host runs."""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid

import receipt_keys as receipts
import run_selections as selections


ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "state"
TERMINAL = {"finished", "stopped", "unconfirmed"}
LAUNCH_HASH = re.compile(r"[0-9a-f]{64}")
FLEET_HELD_EXIT = 18
RECONCILIATION_EVIDENCE = {"admission-closed", "cgroup-drained", "same-host-reboot"}
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
MACHINE_ID = Path("/etc/machine-id")
CGROUP = Path("/sys/fs/cgroup")


class Refused(ValueError):
    pass


class FleetHeld(Refused):
    def __init__(self, run_id):
        super().__init__("fleet-held")
        self.run_id = run_id


# systemd-run --expand-environment= is "Added in version 254" (systemd-run(1)).
SYSTEMD_MINIMUM = 254


class SystemdTooOld(Refused):
    def __init__(self, version):
        super().__init__("systemd too old for managed runs")
        self.version = version


def parse_systemd_version(text):
    """The major version from `systemctl --version` output, or None."""
    match = re.match(r"systemd (\d+)", text.lstrip())
    return int(match.group(1)) if match else None


def systemd_version():
    try:
        result = subprocess.run(["systemctl", "--version"], capture_output=True, text=True,
                                timeout=4)
        return parse_systemd_version(result.stdout) if result.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, TypeError, AttributeError):
        return None


def require_systemd():
    """Refuse up front on a systemd that lacks what managed launches pass.

    An unreadable version is not a refusal: the launch itself still reports a
    systemd-run that rejects an option.
    """
    version = systemd_version()
    if version is not None and version < SYSTEMD_MINIMUM:
        raise SystemdTooOld(version)


class RunActive(Refused):
    """A manual start while a managed run is launching or running."""

    def __init__(self, run_id):
        super().__init__("run-active")
        self.run_id = run_id


def mark_store_initialized():
    marker = STATE / receipts.MANAGED_STORE_MARKER
    try:
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    selections._fsync_dir(str(STATE))
    return True


@contextmanager
def database(*, readonly=False):
    directory = STATE / "managed-runs"
    path = directory / "runs.sqlite3"
    new_store = False
    try:
        directory_mode = directory.lstat().st_mode
    except FileNotFoundError:
        if readonly:
            if receipts.managed_store_expected(STATE):
                raise Refused("initialized managed run store is missing") from None
            yield None
            return
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        selections._fsync_dir(str(STATE.parent))
        # Only the marker creator may initialize a missing ledger. A crash
        # between the marker and the ledger leaves admission closed.
        if not mark_store_initialized():
            raise Refused("initialized managed run store is missing") from None
        directory.mkdir(mode=0o700)
        selections._fsync_dir(str(STATE))
        directory_mode = directory.lstat().st_mode
        new_store = True
    if not readonly and not new_store:
        mark_store_initialized()
    if not stat.S_ISDIR(directory_mode):
        raise Refused("managed run store must be a directory")
    if not new_store:
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                raise Refused("managed run database must be a regular file")
        except FileNotFoundError:
            raise Refused("managed run database is missing from its store") from None
    mode = "ro" if readonly else ("rwc" if new_store else "rw")
    with closing(sqlite3.connect(path.absolute().as_uri() + f"?mode={mode}",
                                 uri=True, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        if readonly:
            yield db
            return
        db.execute("PRAGMA synchronous=FULL")
        if new_store:
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE runs (
                    id TEXT PRIMARY KEY, origin TEXT NOT NULL, slot TEXT NOT NULL,
                    operator TEXT NOT NULL, selection TEXT UNIQUE, boot TEXT NOT NULL,
                    phase TEXT NOT NULL, created INTEGER NOT NULL, manifest TEXT NOT NULL,
                    policy TEXT NOT NULL, launch_hash TEXT, invocation TEXT, cgroup TEXT,
                    hierarchy TEXT, exit_code INTEGER, proof TEXT,
                    scratch_pending INTEGER NOT NULL DEFAULT 0,
                    retire_pending INTEGER NOT NULL DEFAULT 0,
                    retire_attempts INTEGER NOT NULL DEFAULT 0,
                    reason TEXT, machine TEXT, reconciliation TEXT, recovery_id TEXT, unit_id TEXT
                );
                CREATE TABLE requests (
                    id TEXT PRIMARY KEY, target TEXT NOT NULL, run_id TEXT NOT NULL
                );
                COMMIT;
            """)
        with write(db):
            db.execute("SELECT id FROM requests LIMIT 0")
            columns = {column["name"] for column in db.execute("PRAGMA table_info(runs)")}
            if "scratch_pending" not in columns:
                db.execute("ALTER TABLE runs ADD COLUMN scratch_pending INTEGER NOT NULL DEFAULT 0")
            if "retire_pending" not in columns:
                db.execute("ALTER TABLE runs ADD COLUMN retire_pending INTEGER NOT NULL DEFAULT 0")
            if "retire_attempts" not in columns:
                db.execute("ALTER TABLE runs ADD COLUMN retire_attempts INTEGER NOT NULL DEFAULT 0")
            if "machine" not in columns:
                db.execute("ALTER TABLE runs ADD COLUMN machine TEXT")
            if "reconciliation" not in columns:
                db.execute("ALTER TABLE runs ADD COLUMN reconciliation TEXT")
            if "recovery_id" not in columns:
                db.execute("ALTER TABLE runs ADD COLUMN recovery_id TEXT")
            if "unit_id" not in columns:
                db.execute("ALTER TABLE runs ADD COLUMN unit_id TEXT")
        yield db


@contextmanager
def write(db):
    db.execute("BEGIN IMMEDIATE")
    with db:
        yield


def run_row(db, run_id):
    if db is None:
        raise Refused("unknown run")
    row = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        raise Refused("unknown run")
    return row


def reconciliation(row):
    value = row["reconciliation"] if "reconciliation" in row.keys() else None
    if not value:
        return None
    try:
        record = json.loads(value)
    except ValueError:
        return None
    if (not isinstance(record, dict) or not isinstance(record.get("operator"), str)
            or not receipts.OPERATOR_RE.fullmatch(record["operator"])
            or not isinstance(record.get("evidence"), str)
            or record["evidence"] not in RECONCILIATION_EVIDENCE
            or type(record.get("observed_at")) is not int):
        return None
    return record


def held_run(db, *, ignore=""):
    if db is None:
        return None
    for row in db.execute("""SELECT * FROM runs WHERE phase IN ('stopping', 'unconfirmed')
                             ORDER BY created, id"""):
        if row["phase"] == "stopping":
            if row["id"] != ignore:
                return row["id"]
        elif reconciliation(row) is None:
            return row["id"]
    return None


def active_run(db):
    """A managed run, of any origin, that is launching or running.

    Not a fleet hold: scheduled starts and the runner's own gate ignore it
    (bin/run.sh's lock still serializes them). Only a manual start is refused,
    so it fails up front rather than ending `finished` with exit 11.
    """
    if db is None:
        return None
    row = db.execute("""SELECT id FROM runs WHERE phase IN ('launching', 'running')
                        ORDER BY created, id""").fetchone()
    return row["id"] if row else None


def require_admission(db, *, ignore=""):
    blocker = held_run(db, ignore=ignore)
    if blocker is not None:
        raise FleetHeld(blocker)


def view(row):
    reconciled = reconciliation(row)
    return {key: row[key] for key in
            ("id", "origin", "slot", "phase", "created", "exit_code", "reason")} | {
        "proof": json.loads(row["proof"]) if row["proof"] else None,
        "reconciliation": reconciled,
        "fleet_hold": row["phase"] == "stopping" or (row["phase"] == "unconfirmed" and not reconciled),
        "scratch_cleanup_pending": "scratch_pending" in row.keys() and bool(row["scratch_pending"]),
        "retire_pending": "retire_pending" in row.keys() and bool(row["retire_pending"]),
        "can_stop": row["phase"] in {"launching", "running"} and row["exit_code"] is None,
    }


LIST_DEFAULT = 50
LIST_MAX = 200
# Phases a client must always see: every run that is or may be doing work.
# An unconfirmed run is always listed only while it still holds the fleet;
# once reconciled it is ordinary history and counts against the limit.
ALWAYS_LISTED = ("launching", "running", "stopping")


def list_runs(db, limit=LIST_DEFAULT):
    """Bounded listing: all live/held runs plus the newest others up to limit."""
    if type(limit) is not int or not 1 <= limit <= LIST_MAX:
        raise Refused(f"limit must be an integer from 1 to {LIST_MAX}")
    if db is None:
        return {"runs": [], "truncated": False}
    marks = ", ".join("?" for _ in ALWAYS_LISTED)
    live = db.execute(f"SELECT * FROM runs WHERE phase IN ({marks})", ALWAYS_LISTED).fetchall()
    held, history = [], []
    for row in db.execute("SELECT * FROM runs WHERE phase = 'unconfirmed'"):
        (history if reconciliation(row) else held).append(row)
    history += db.execute(f"""SELECT * FROM runs WHERE phase NOT IN ({marks}, 'unconfirmed')
                              ORDER BY created DESC, id LIMIT ?""",
                          (*ALWAYS_LISTED, limit + 1)).fetchall()
    order = lambda row: (-row["created"], row["id"])
    history.sort(key=order)
    rows = sorted(live + held + history[:limit], key=order)
    return {"runs": [view(row) for row in rows], "truncated": len(history) > limit}


def request_id(operator, operation, key):
    if not receipts.OPERATOR_RE.fullmatch(operator) or not receipts.KEY_RE.fullmatch(key):
        raise Refused("invalid operator or request key")
    return receipts.scope_hash(operator, operation, key)


def prior(db, key, target):
    row = db.execute("SELECT target, run_id FROM requests WHERE id = ?", (key,)).fetchone()
    if row and row["target"] != target:
        raise Refused("key-conflict")
    return row["run_id"] if row else None


def unit(run_id, unit_id=None):
    if not selections.ID_RE.fullmatch(run_id):
        raise Refused("invalid run id")
    if unit_id is None:
        return f"meute-managed-{run_id}.service"  # Run created by an earlier prototype.
    if not isinstance(unit_id, str) or not selections.ID_RE.fullmatch(unit_id):
        raise Refused("invalid managed unit id")
    return f"meute-managed-{run_id}-{unit_id}.service"


def run_unit(row):
    return unit(row["id"], row["unit_id"] if "unit_id" in row.keys() else None)


def config_paths():
    manifest = ROOT / "repos.local.yaml"
    if not manifest.is_file():
        manifest = ROOT / "repos.yaml"
    return (str(Path(os.environ.get("MEUTE_MANIFEST") or manifest).absolute()),
            str(Path(os.environ.get("POLICY_OVERRIDE_FILE") or STATE / "policy-override").absolute()))


@dataclass(frozen=True)
class SelectionInputs:
    record: dict
    entry: dict
    manifest: bytes
    policy: bytes
    template: bytes

    def save(self, directory: Path) -> None:
        directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.mkdir(mode=0o700)
        (directory / "manifest.yaml").write_bytes(self.manifest)
        (directory / "policy-override").write_bytes(self.policy)
        template = directory / "prompt.md"
        template.write_bytes(self.template)
        (directory / "entry.json").write_text(
            json.dumps({**self.entry, "template": str(template)}) + "\n", encoding="utf-8")


def check_selection(sel_id, operator, manifest, policy, *, for_dispatch=False):
    record = selections.load(str(STATE), sel_id)
    if not isinstance(record, dict) or record["operator"] != operator:
        raise Refused("selection is unavailable for this operator")
    if record["domain"] != str(STATE.resolve()):
        raise Refused("selection is from a different installation")
    if int(time.time()) >= record["expires_at_epoch"] or Path(
            selections.cancel_path(str(STATE), sel_id)).exists():
        raise Refused("selection is cancelled or expired")
    if record.get("product_task"):
        raise Refused("product-task selections are unavailable in this prototype")
    manifest_bytes = selections._read_bytes(manifest)
    policy_bytes = selections._read_bytes(policy)
    revision = selections.config_rev(manifest_bytes, policy_bytes, policy)
    if revision != record["config_rev"]:
        raise Refused("selection configuration changed")
    try:
        data = selections.manifest.parse_manifest(manifest_bytes.decode("utf-8"), manifest)
        entry, project, task = selections._validated_entry(
            data, str(ROOT), record["repo"], record["task"], record["slot"])
        template_bytes = Path(entry["template"]).read_bytes()
        if for_dispatch:
            selections.manifest.validate_manifest(data, str(ROOT))
    except (selections.manifest.ManifestError, selections.manifest.yaml.YAMLError, UnicodeDecodeError,
            FileNotFoundError) as exc:
        raise Refused("selection configuration changed") from exc
    if selections.entry_digest(entry, project, task, template_bytes) != record["entry_digest"]:
        raise Refused("selection configuration changed")
    if entry.get("runtime") != "host":
        raise Refused("selection requires a container")
    return SelectionInputs(record, entry, manifest_bytes, policy_bytes, template_bytes)


def start_recovery_worker(run_id, recovery_id):
    subprocess.run([
        "systemd-run", "--user", "--quiet", f"--unit=meute-recover-{run_id}-{recovery_id}.service",
        f"--working-directory={ROOT}", "--expand-environment=no", "--collect",
        "--property=Type=exec", "--property=Restart=on-failure", "--property=RestartSec=3s",
        "--property=UMask=0077", "--setenv=PATH=" + os.environ["PATH"],
        sys.executable, str(Path(__file__).resolve()), "_watch", run_id, recovery_id,
    ], check=True, timeout=8)


def supervise_launch(db, run_id):
    """The watcher must exist before the launch and request can commit."""
    recovery_id = uuid.uuid4().hex
    start_recovery_worker(run_id, recovery_id)
    db.execute("UPDATE runs SET recovery_id=? WHERE id=?", (recovery_id, run_id))


def rejoin_launch(db, row):
    if row["phase"] not in TERMINAL and row["recovery_id"] is None:
        try:
            supervise_launch(db, row["id"])
        except (OSError, subprocess.SubprocessError) as exc:
            raise Refused("independent recovery could not start") from exc
    return view(row)


def launch(db, **kwargs):
    try:
        return _launch(db, **kwargs)
    except RunActive:
        if kwargs.get("selection") is None:
            raise
    # A run that died can still read `running` until recovery looks at it
    # (the listener's loop runs every 30 s). Let recovery settle the ledger
    # once, then decide again, so a dead run never blocks starts.
    recover(db)
    return _launch(db, **kwargs)


def _launch(db, *, slot=None, selection=None, operator="timer", key=None, runtime_limit=2400):
    manual = selection is not None
    origin = "manual" if manual else "scheduled"
    binding = request_id(operator, "run.start", key) if manual else None
    manifest, policy = config_paths()
    nonce = secrets.token_bytes(32)
    launch_hash = hashlib.sha256(nonce).hexdigest()
    with write(db):
        if binding:
            existing = prior(db, binding, selection)
            if existing:
                return rejoin_launch(db, run_row(db, existing))
            require_admission(db)
            blocker = active_run(db)
            if blocker is not None:
                raise RunActive(blocker)
            if not receipts.writes_enabled(str(STATE)):
                raise Refused("writes-disabled")
            inputs = check_selection(selection, operator, manifest, policy)
            runtime_limit = int(inputs.entry["timeout_seconds"]) + 600
            slot = inputs.record["slot"]
            if db.execute("SELECT 1 FROM runs WHERE selection = ?", (selection,)).fetchone():
                raise Refused("selection already consumed")
            if Path(selections.run_dir(str(STATE), selection)).exists():
                raise Refused("selection already consumed")
        else:
            pending = db.execute("""SELECT * FROM runs WHERE origin='scheduled' AND slot=?
                                    AND phase IN ('launching', 'running', 'stopping')""",
                                 (slot,)).fetchone()
            if pending:
                return rejoin_launch(db, pending)
            require_admission(db)
        run_id = selections.run_id(selection) if manual else uuid.uuid4().hex
        unit_id = uuid.uuid4().hex
        db.execute("""INSERT INTO runs (id, origin, slot, operator, selection, boot, phase,
                   created, manifest, policy, launch_hash, machine, unit_id)
                   VALUES (?, ?, ?, ?, ?, ?, 'launching', ?, ?, ?, ?, ?, ?)""",
                   (run_id, origin, slot, operator, selection, BOOT_ID.read_text().strip(),
                    int(time.time()), manifest, policy, launch_hash, machine_identity(), unit_id))
        if binding:
            db.execute("INSERT INTO requests VALUES (?, ?, ?)", (binding, selection, run_id))
        try:
            supervise_launch(db, run_id)
        except (OSError, subprocess.SubprocessError):
            db.execute("""UPDATE runs SET phase='finished', exit_code=75, launch_hash=NULL,
                          reason='independent recovery could not start' WHERE id=?""", (run_id,))
            return view(run_row(db, run_id))
    try:
        with tempfile.NamedTemporaryFile(dir=STATE / "managed-runs") as credential:
            credential.write(nonce)
            credential.flush()
            subprocess.run([
                "systemd-run", "--user", "--quiet", f"--unit={unit(run_id, unit_id)}",
                f"--working-directory={ROOT}", "--expand-environment=no",
                "--property=Type=exec", "--property=KillMode=control-group",
                "--property=TimeoutStopSec=10s", "--property=Restart=no",
                "--property=Delegate=no", "--property=UMask=0077", "--property=Nice=10",
                "--property=IOSchedulingClass=idle", "--property=CPUWeight=20",
                f"--property=RuntimeMaxSec={runtime_limit}", "--setenv=PATH=" + os.environ["PATH"],
                f"--property=LoadCredential=adopt:{credential.name}",
                sys.executable, str(Path(__file__).resolve()), "_worker", run_id,
            ], check=True, timeout=8)
    except (OSError, subprocess.SubprocessError):
        with write(db):
            db.execute("""UPDATE runs SET reason='launch response unavailable'
                          WHERE id=? AND phase='launching'""", (run_id,))
    return view(run_row(db, run_id))


def show_unit(name):
    response = subprocess.run(
        ["systemctl", "--user", "show", name, "-p", "InvocationID",
         "-p", "MainPID", "-p", "ControlGroup", "-p", "ActiveState",
         "-p", "LoadState", "-p", "Job"],
        check=True, capture_output=True, text=True, timeout=4)
    return dict(line.split("=", 1) for line in response.stdout.splitlines())


def machine_identity():
    value = MACHINE_ID.read_text().strip()
    if not selections.ID_RE.fullmatch(value):
        raise Refused("machine identity is unavailable")
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def cgroup_hierarchy():
    stat = CGROUP.stat()
    return f"{stat.st_dev}:{stat.st_ino}"


def worker(db, run_id):
    info = show_unit(run_unit(run_row(db, run_id)))
    invocation = os.environ.get("INVOCATION_ID")
    cgroup = info.get("ControlGroup")
    membership = Path("/proc/self/cgroup").read_text().splitlines()
    if (not invocation or info.get("InvocationID") != invocation or
            info.get("MainPID") != str(os.getpid()) or not cgroup or
            f"0::{cgroup}" not in membership or not (CGROUP / "cgroup.controllers").is_file()):
        raise Refused("worker could not verify its managed service")
    credential_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if not credential_dir:
        raise Refused("worker credential unavailable")
    nonce = (Path(credential_dir) / "adopt").read_bytes()
    inputs = None
    with write(db):
        row = run_row(db, run_id)
        if row["phase"] != "launching":
            return 0
        if row["boot"] != BOOT_ID.read_text().strip():
            raise Refused("launch is from a different boot")
        if not row["launch_hash"] or not hmac.compare_digest(
                row["launch_hash"], hashlib.sha256(nonce).hexdigest()):
            raise Refused("worker credential does not match the launch")
        blocker = held_run(db)
        if blocker is not None:
            db.execute("""UPDATE runs SET phase='finished', exit_code=75, launch_hash=NULL, reason=?
                          WHERE id=?""", (f"fleet held by run {blocker}", run_id))
            return 75
        args = [str(ROOT / "bin/run.sh"), row["slot"], "--runtime", "host"]
        if row["selection"]:
            inputs = check_selection(row["selection"], row["operator"], row["manifest"],
                                     row["policy"], for_dispatch=True)
            record = inputs.record
            marker = Path(selections.run_dir(str(STATE), row["selection"]))
            selections._ensure_dir(str(marker.parent))
            try:
                marker.mkdir(mode=0o700)
            except FileExistsError as exc:
                raise Refused("selection already consumed") from exc
            selections._fsync_dir(str(marker.parent))
            if Path(selections.cancel_path(str(STATE), row["selection"])).exists():
                raise Refused("selection cancelled during admission")
            args += ["--source", "manifest", "--repo", record["repo"], "--task", record["task"],
                     "--record-evidence", "--strict-exit"]
        db.execute("""UPDATE runs SET phase='running', invocation=?, cgroup=?, hierarchy=?,
                       launch_hash=NULL, reason=NULL
                       WHERE id=?""", (invocation, cgroup, cgroup_hierarchy(), run_id))
    temp_parent = STATE / "managed-runs" / "tmp" / run_id
    env = dict(os.environ, MEUTE_MANIFEST=row["manifest"], POLICY_OVERRIDE_FILE=row["policy"],
               MEUTE_MANAGED_RUN_ID=run_id, MEUTE_TMPDIR=str(temp_parent))
    env.pop("CREDENTIALS_DIRECTORY", None)
    env.pop("MEUTE_MANAGED_SELECTION", None)
    try:
        if inputs is not None:
            inputs.save(temp_parent / "selection")
            env["MEUTE_MANAGED_SELECTION"] = "1"
    except OSError as exc:
        print(f"meute: managed selection snapshot could not be saved ({type(exc).__name__})",
              file=sys.stderr)
        code = 70
    else:
        code = subprocess.run(args, env=env).returncode
    with write(db):
        db.execute("""UPDATE runs SET exit_code=? WHERE id=?
                      AND phase IN ('running', 'stopping')""", (code, run_id))
    return code if code >= 0 else 1


def never_admitted(row):
    try:
        return (row["invocation"] is None and row["cgroup"] is None
                and drained_evidence(row) == "admission-closed")
    except (Refused, OSError):
        return False


def request_stop(db, run_id, operator, key):
    binding = request_id(operator, "run.stop", key)
    with write(db):
        if not prior(db, binding, run_id):
            row = run_row(db, run_id)
            db.execute("INSERT INTO requests VALUES (?, ?, ?)", (binding, run_id, run_id))
            if row["phase"] in {"launching", "running"} and row["exit_code"] is None:
                if row["phase"] == "launching" and never_admitted(row):
                    # Same evidence the reconcile path accepts as admission-closed:
                    # no worker has been admitted, and leaving `launching` in this
                    # transaction makes any late worker return before doing work.
                    proof = {"evidence": "admission-closed", "operator": operator,
                             "observed_at": int(time.time())}
                    db.execute("""UPDATE runs SET phase='stopped', reason=NULL, proof=?,
                                  launch_hash=NULL WHERE id=? AND phase='launching'""",
                               (json.dumps(proof), run_id))
                else:
                    db.execute("UPDATE runs SET phase='stopping', reason=NULL WHERE id=?",
                               (run_id,))
    row = run_row(db, run_id)
    if row["phase"] == "stopping":
        try:
            subprocess.run(["systemd-run", "--user", "--quiet", "--no-block", "--collect",
                            sys.executable, str(Path(__file__).resolve()), "recover"],
                           check=True, timeout=4)
        except (OSError, subprocess.SubprocessError):
            pass  # The pending request is durable and periodic recovery can resume it.
    return view(run_row(db, run_id))


def empty(cgroup):
    rel = Path(cgroup)
    if not rel.is_absolute() or ".." in rel.parts or not (CGROUP / "cgroup.controllers").is_file():
        return False
    path = CGROUP.joinpath(*rel.parts[1:])
    if not path.parent.is_dir():
        return False
    try:
        lines = (path / "cgroup.events").read_text().splitlines()
    except FileNotFoundError:
        return not path.exists()
    return "populated 0" in lines


def stop_unit(row):
    import dbus
    from dbus.mainloop.glib import DBusGMainLoop
    from gi.repository import GLib

    target_unit = run_unit(row)
    DBusGMainLoop(set_as_default=True)
    bus = dbus.SessionBus(private=True)
    service = "org.freedesktop.systemd1"
    owner = bus.get_name_owner(service)
    manager = dbus.Interface(bus.get_object(owner, "/org/freedesktop/systemd1"),
                             service + ".Manager")
    loop = GLib.MainLoop()
    results = {}
    expected = None

    def completed(_id, path, name, result):
        if str(name) == target_unit:
            results[str(path)] = str(result)
            if str(path) == expected:
                loop.quit()

    try:
        manager.RefUnit(target_unit, timeout=4)
        bus.add_signal_receiver(completed, signal_name="JobRemoved",
                                dbus_interface=service + ".Manager", bus_name=owner)
        manager.Subscribe(timeout=4)
        before = show_unit(target_unit)
        if (bus.get_name_owner(service) != owner or
                before.get("InvocationID") != row["invocation"] or
                before.get("ControlGroup") != row["cgroup"] or
                before.get("ActiveState") not in {"active", "activating", "deactivating"}):
            return None
        expected = str(manager.StopUnit(target_unit, "fail", timeout=4))
        if expected not in results:
            def deadline():
                loop.quit()
                return False
            timer = GLib.timeout_add_seconds(16, deadline)
            loop.run()
            if expected in results:
                GLib.source_remove(timer)
        after = show_unit(target_unit)
        if (results.get(expected) != "done" or bus.get_name_owner(service) != owner or
                after.get("InvocationID") != row["invocation"] or not empty(row["cgroup"])):
            return None
        return {"boot": row["boot"], "invocation": row["invocation"], "job": expected,
                "result": "done", "cgroup_empty": True, "observed_at": int(time.time())}
    finally:
        bus.close()


def drained_evidence(row):
    if row["machine"] is not None and row["machine"] != machine_identity():
        raise Refused("reconciliation-evidence-unavailable")
    if row["boot"] != BOOT_ID.read_text().strip():
        if row["machine"] is not None:
            return "same-host-reboot"
        raise Refused("reconciliation-evidence-unavailable")
    if (row["invocation"] is None and row["cgroup"] is None
            and LAUNCH_HASH.fullmatch(row["launch_hash"] or "")):
        # Work cannot begin before durable admission. The unconfirmed phase
        # closes admission even if the manager is slow to deliver an old start.
        return "admission-closed"
    if (not row["invocation"] or not row["cgroup"] or
            row["hierarchy"] != cgroup_hierarchy()):
        raise Refused("reconciliation-evidence-unavailable")
    try:
        info = show_unit(run_unit(row))
        inactive = (info.get("ActiveState") in {"inactive", "failed"} and
                    info.get("MainPID") == "0" and info.get("Job") in {"", "0"})
        if not inactive:
            raise Refused("reconciliation-evidence-unavailable")
        collected = info.get("LoadState") == "not-found" and info.get("InvocationID") == ""
        matched = (info.get("LoadState") == "loaded" and info.get("InvocationID") == row["invocation"]
                   and info.get("ControlGroup") in {"", row["cgroup"]})
        if (collected or matched) and empty(row["cgroup"]):
            return "cgroup-drained"
    except (OSError, subprocess.SubprocessError):
        pass
    raise Refused("reconciliation-evidence-unavailable")


def reconcile(db, run_id, operator, key):
    binding = request_id(operator, "run.reconcile", key)
    with write(db):
        replay = prior(db, binding, run_id)
        row = run_row(db, run_id)
        if replay:
            return view(row)
        if row["phase"] != "unconfirmed":
            raise Refused("run-not-unconfirmed")
        if reconciliation(row) is None:
            proof = drained_evidence(row)
            record = {"operator": operator, "evidence": proof, "observed_at": int(time.time())}
            db.execute("""UPDATE runs SET reconciliation=?, launch_hash=NULL, scratch_pending=1,
                          retire_pending=? WHERE id=?""",
                       (json.dumps(record), int(bool(row["invocation"])), run_id))
        db.execute("INSERT INTO requests VALUES (?, ?, ?)", (binding, run_id, run_id))
    return view(run_row(db, run_id))


def recover(db, *, only=None):
    lock_path = STATE / "managed-runs" / "recover.lock"
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        recover_locked(db, only=only)
        retire_failed_units(db, only=only)
        cleanup_scratch(db, only=only)


def watch_run(db, run_id, recovery_id):
    while True:
        # The writable database open waits for the launch transaction. A
        # rolled-back launch or a retry with a new recovery ID has no work
        # for this watcher.
        row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None or row["recovery_id"] != recovery_id:
            return
        recover(db, only=run_id)
        row = run_row(db, run_id)
        if row["phase"] in TERMINAL and not (row["scratch_pending"] or row["retire_pending"]):
            return
        time.sleep(2)


def reset_failed(name):
    import dbus

    bus = dbus.SessionBus(private=True)
    try:
        service = "org.freedesktop.systemd1"
        manager = dbus.Interface(
            bus.get_object(bus.get_name_owner(service), "/org/freedesktop/systemd1"),
            service + ".Manager")
        manager.ResetFailedUnit(name, timeout=4)
    finally:
        bus.close()


def retire_unit(row):
    """Reset the exact unit of one terminal run; returns a short outcome word.

    Only called once the run's outcome is durable: a stop proof, a finished
    non-zero exit, or a reconciled unconfirmed run. The name comes from a
    validated run id and nothing is reset unless the unit is the same
    invocation the run recorded and is not running.
    """
    name = run_unit(row)
    if row["phase"] == "stopped":
        proof = json.loads(row["proof"]) if row["proof"] else {}
        invocation = proof.get("invocation") if isinstance(proof, dict) else None
    elif row["phase"] == "finished" or (row["phase"] == "unconfirmed"
                                        and reconciliation(row) is not None):
        invocation = row["invocation"]
    else:
        return "unit-active"  # Not terminal: never ours to reset yet.
    if not invocation or invocation != row["invocation"]:
        return "no-invocation-proof"
    info = show_unit(name)
    if info.get("LoadState") == "not-found":
        return "gone"
    if info.get("InvocationID") != invocation:
        return "invocation-changed"
    if (info.get("ActiveState") not in {"failed", "inactive"} or info.get("MainPID") != "0"
            or info.get("Job") not in {"", "0"}):
        return "unit-active"
    reset_failed(name)
    return "retired"


MAX_RETIRE_ATTEMPTS = 20
FINAL_RETIRE_OUTCOMES = {"retired", "gone", "invocation-changed", "no-invocation-proof"}


def retire_failed_units(db, *, only=None):
    for row in db.execute("""SELECT * FROM runs WHERE retire_pending=1
                             AND phase IN ('stopped', 'finished', 'unconfirmed')
                             AND (id=? OR ? IS NULL)""", (only, only)).fetchall():
        run_id = row["id"]
        if row["phase"] == "stopped" and row["proof"] is None:
            continue  # A stop obligation exists only with its proof.
        if row["phase"] == "unconfirmed" and reconciliation(row) is None:
            continue  # Still holding the fleet; reconcile first.
        try:
            outcome = retire_unit(row)
        except Exception as exc:  # The stop outcome is final; try again next pass.
            outcome = f"error-{type(exc).__name__}"
        if outcome in FINAL_RETIRE_OUTCOMES:
            if outcome not in {"retired", "gone"}:
                print(f"managed-runs: not retiring unit of run {run_id} ({outcome}); "
                      "it is not ours to reset", file=sys.stderr)
            with write(db):
                db.execute("UPDATE runs SET retire_pending=0 WHERE id=?", (run_id,))
            continue
        attempts = row["retire_attempts"] + 1
        gave_up = attempts >= MAX_RETIRE_ATTEMPTS
        print(f"managed-runs: could not retire unit of run {run_id} ({outcome}); "
              + (f"giving up after {attempts} attempts" if gave_up else
                 f"attempt {attempts} of {MAX_RETIRE_ATTEMPTS}, will retry"), file=sys.stderr)
        with write(db):
            db.execute("UPDATE runs SET retire_attempts=?, retire_pending=? WHERE id=?",
                       (attempts, 0 if gave_up else 1, run_id))


def cleanup_scratch(db, *, only=None):
    pending = db.execute("SELECT id FROM runs WHERE scratch_pending=1 AND (id=? OR ? IS NULL)",
                         (only, only)).fetchall()
    if not pending:
        return
    with (STATE / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        for row in pending:
            run_id = row["id"]
            if not selections.ID_RE.fullmatch(run_id):
                continue
            tree = ROOT / ".worktrees" / f".managed-{run_id}"
            temp_parent = STATE / "managed-runs" / "tmp" / run_id
            try:
                if tree.is_symlink() or temp_parent.is_symlink():
                    continue
                if tree.exists():
                    subprocess.run([
                        "/bin/bash", "-c",
                        'source "$1"; note() { printf "%s\\n" "$*" >&2; }; '
                        '_sweep_mine "$2" && _sweep_worktree "$2" exact',
                        "cleanup", str(ROOT / "lib" / "sweep.sh"), str(tree),
                    ], check=True, timeout=8)
                if temp_parent.exists():
                    shutil.rmtree(temp_parent)
                if not tree.exists():
                    with write(db):
                        db.execute("UPDATE runs SET scratch_pending=0 WHERE id=?", (run_id,))
            except (OSError, subprocess.SubprocessError):
                continue  # Leave the obligation durable for the next recovery pass.


def recover_locked(db, *, only=None):
    rows = db.execute("""SELECT * FROM runs WHERE phase IN ('launching', 'running', 'stopping')
                         AND (id=? OR ? IS NULL)""", (only, only)).fetchall()
    for row in rows:
        phase = row["phase"]
        reason = None
        proof = None
        try:
            if row["machine"] is not None and row["machine"] != machine_identity():
                phase, reason = "unconfirmed", "run identity belongs to a different machine"
            elif row["boot"] != BOOT_ID.read_text().strip():
                phase, reason = "unconfirmed", "boot changed before proof was recorded"
            elif row["invocation"] and row["hierarchy"] != cgroup_hierarchy():
                phase, reason = "unconfirmed", "cgroup hierarchy differs from launch"
            elif phase == "stopping" and row["invocation"] and row["exit_code"] is None:
                proof = stop_unit(row)
                if proof:
                    phase = "stopped"
                else:
                    phase, reason = "unconfirmed", "stop completion could not be verified"
            elif phase == "launching" or not row["invocation"]:
                if time.time() - row["created"] > 30:
                    phase, reason = "unconfirmed", "no verified service admitted the run"
            else:
                info = show_unit(run_unit(row))
                if (info.get("ActiveState") in {"inactive", "failed"} and
                        info.get("InvocationID") in {row["invocation"], ""} and
                        empty(row["cgroup"])):
                    if row["exit_code"] is not None:
                        phase = "finished"
                    else:
                        phase, reason = "unconfirmed", "service exited without a runner outcome"
        except Exception as exc:
            # Binding, transport and timeout errors can occur after submission.
            reason = f"manager evidence unavailable ({type(exc).__name__})"
            if getattr(exc, "get_dbus_name", lambda: None)() == "org.freedesktop.systemd1.NoSuchUnit":
                phase = "unconfirmed"
        if phase != row["phase"] or reason != row["reason"]:
            with write(db):
                db.execute("""UPDATE runs SET phase=?, reason=?, proof=?, scratch_pending=?,
                              retire_pending=?
                              WHERE id=? AND phase=? AND exit_code IS ?""",
                           (phase, reason, json.dumps(proof) if proof else None,
                            int(phase in {"finished", "stopped"}),
                            int((phase == "stopped" and proof is not None)
                                or (phase == "finished" and bool(row["invocation"])
                                    and row["exit_code"] not in (None, 0))), row["id"],
                            row["phase"], row["exit_code"]))


def main():
    os.umask(0o077)
    cli = argparse.ArgumentParser()
    actions = cli.add_subparsers(dest="action", required=True)
    start = actions.add_parser("start")
    start.add_argument("selection")
    stop = actions.add_parser("stop")
    stop.add_argument("run_id")
    reconcile_cli = actions.add_parser("reconcile")
    reconcile_cli.add_argument("run_id")
    for action in (start, stop, reconcile_cli):
        action.add_argument("--operator", default="local")
        action.add_argument("--key", required=True)
    listing = actions.add_parser("list")
    listing.add_argument("--limit", type=int, default=LIST_DEFAULT)
    status = actions.add_parser("status")
    status.add_argument("run_id")
    actions.add_parser("recover")
    actions.add_parser("systemd-check")
    gate = actions.add_parser("_gate")
    gate.add_argument("--current", default="")
    gate.add_argument("--required", action="store_true")
    scheduled = actions.add_parser("scheduled")
    scheduled.add_argument("slot", choices=("daily", "weekly"))
    scheduled.add_argument("--runtime-limit", type=int, default=2400)
    inner = actions.add_parser("_worker")
    inner.add_argument("run_id")
    watch = actions.add_parser("_watch")
    watch.add_argument("run_id")
    watch.add_argument("recovery_id")
    args = cli.parse_args()
    try:
        if args.action == "systemd-check":
            version = systemd_version()
            ok = version is None or version >= SYSTEMD_MINIMUM
            print(json.dumps({"ok": ok, "version": version, "minimum": SYSTEMD_MINIMUM}))
            return 0 if ok else 1
        if args.action in {"start", "scheduled"}:
            require_systemd()
            try:
                import dbus  # noqa: F401
                from gi.repository import GLib  # noqa: F401
            except ImportError as exc:
                raise Refused("managed launches require the system D-Bus and GLib modules") from exc
        with database(readonly=args.action in {"list", "status", "_gate"}) as db:
            if args.action == "_gate":
                if args.required and db is None:
                    raise Refused("managed run store is missing")
                require_admission(db, ignore=args.current)
                print(json.dumps({"ok": True}))
                return 0
            if args.action == "_worker":
                return worker(db, args.run_id)
            if args.action == "_watch":
                watch_run(db, args.run_id, args.recovery_id)
                return 0
            if args.action == "recover":
                recover(db)
                return 0
            if args.action == "start":
                result = launch(db, selection=args.selection, operator=args.operator, key=args.key)
            elif args.action == "stop":
                result = request_stop(db, args.run_id, args.operator, args.key)
            elif args.action == "reconcile":
                reconcile(db, args.run_id, args.operator, args.key)
                cleanup_scratch(db, only=args.run_id)
                result = view(run_row(db, args.run_id))
            elif args.action == "status":
                result = view(run_row(db, args.run_id))
            elif args.action == "list":
                result = list_runs(db, args.limit)
            else:
                if args.runtime_limit <= 0:
                    raise Refused("runtime limit must be positive")
                recover(db)
                result = launch(db, slot=args.slot, runtime_limit=args.runtime_limit)
                while result["phase"] not in TERMINAL:
                    time.sleep(1)
                    recover(db)
                    result = view(run_row(db, result["id"]))
                if result["phase"] == "stopped":
                    return 0
                if result["phase"] == "finished":
                    return result["exit_code"] if result["exit_code"] >= 0 else 1
                print(json.dumps(result), file=sys.stderr)
                return 1
        print(json.dumps(result))
        return 0
    except SystemdTooOld as exc:
        print(json.dumps({"error": str(exc), "found": exc.version,
                          "minimum": SYSTEMD_MINIMUM}), file=sys.stderr)
        return 1
    except (FleetHeld, RunActive) as exc:
        print(json.dumps({"error": str(exc), "run_id": exc.run_id}), file=sys.stderr)
        return FLEET_HELD_EXIT if args.action == "_gate" else 1
    except (OSError, ValueError, sqlite3.Error, selections.Rejected) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
