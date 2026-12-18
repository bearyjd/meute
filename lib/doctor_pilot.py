#!/usr/bin/env python3
"""`meute doctor --pilot`: a read-only checklist before the first managed pilot.

It starts nothing, writes nothing and prints no token. It only reads: the
managed interpreter's modules, the systemd version, the owner's writes flag,
the two credential files it is handed, the managed units and the ledger. The
last line is the first failing step, or the pre-window checklist when nothing
failed. The provider login is NOT probed: a probe from a shell can pass where
the same probe inside the service fails, so the runbook's disposable-unit
check is the evidence and this tool only says so.

    meute doctor --pilot [--browser FILE] [--paseo FILE] [--maintenance-ack]

Exit 0 when no step failed, 1 otherwise. Warnings do not change the exit code.
The install command is printed only with --maintenance-ack, and no rollback
line is ever printed: rolling back follows the runbook's drain-first order.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "tui"))

RUNBOOK = "docs/MANAGED-RUN-OPERATIONS.md#prepare-a-maintenance-window"
PLUGIN_SCOPES = {"read", "start", "stop"}   # what the pilot's plugin credential should hold
INSTALL = "meute install-timers --managed-slot daily"
OK, WARN, FAIL, INFO = "ok", "warn", "FAIL", "info"


def sh(argv, timeout=8):
    """(returncode, stdout) of a read-only command; (None, '') if it cannot run."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return done.returncode, done.stdout
    except (OSError, subprocess.SubprocessError):
        return None, ""


def check_modules(root, runner=sh):
    rc, _ = runner(["/usr/bin/python3", "-c", "import dbus, gi, yaml"])
    if rc == 0:
        return OK, "python3 modules", "dbus, gi and yaml import under /usr/bin/python3"
    return FAIL, "python3 modules", ("/usr/bin/python3 cannot import dbus, gi and yaml "
                                     "(python3-dbus, python3-gi, python3-yaml)")


def check_systemd(root, runner=sh):
    import managed_runs
    version = managed_runs.systemd_version()
    if version is None:
        return WARN, "systemd", "version unreadable; the launch reports what systemd-run says"
    if version < managed_runs.SYSTEMD_MINIMUM:
        return FAIL, "systemd", f"found {version}, managed runs need {managed_runs.SYSTEMD_MINIMUM} or newer"
    return OK, "systemd", f"{version} (needs {managed_runs.SYSTEMD_MINIMUM} or newer)"


def check_writes(root, runner=sh):
    import receipt_keys
    if receipt_keys.writes_enabled(os.path.join(root, "state")):
        return OK, "writes flag", "state/fleet-writes.enabled passes: managed starts and stops are allowed"
    return WARN, "writes flag", ("state/fleet-writes.enabled is absent or not a passing record: "
                                 "starts and stops answer writes-disabled")


def check_credentials(root, browser=None, paseo=None, runner=sh):
    import managed_web
    if not browser or not paseo:
        return WARN, "credentials", "not checked: pass --browser FILE and --paseo FILE"
    loaded = {}
    for label, path in (("browser", browser), ("paseo", paseo)):
        try:
            loaded[label] = managed_web.load_credentials(path)
        except ValueError as exc:
            return FAIL, "credentials", f"{label} file: {exc}"
    if managed_web.shared_digests(loaded["browser"], loaded["paseo"]):
        return FAIL, "credentials", "the browser and Paseo files share a token; issue each its own"
    held = set()
    for _operator, scopes in loaded["paseo"].values():
        held |= set(scopes)
    extra = held - PLUGIN_SCOPES
    if extra:
        return WARN, "credentials", (f"files are private and distinct, but the Paseo credential holds "
                                     f"{','.join(sorted(extra))}; the pilot plugin needs only "
                                     f"{','.join(sorted(PLUGIN_SCOPES))}")
    return OK, "credentials", (f"private and distinct; Paseo scopes {','.join(sorted(held))} "
                               f"(within {','.join(sorted(PLUGIN_SCOPES))})")


def unit_property(unit, prop, runner=sh):
    rc, out = runner(["systemctl", "--user", "show", unit, "-p", prop, "--value"])
    return out.strip() if rc == 0 else None


def check_recovery_timer(root, runner=sh):
    load = unit_property("meute-managed-recover.timer", "LoadState", runner)
    if load is None:
        return WARN, "recovery timer", "cannot ask the systemd user manager"
    if load != "loaded":
        return FAIL, "recovery timer", "meute-managed-recover.timer is not installed"
    if unit_property("meute-managed-recover.timer", "ActiveState", runner) != "active":
        return FAIL, "recovery timer", "meute-managed-recover.timer is installed but not active"
    return OK, "recovery timer", "meute-managed-recover.timer is active"


def check_slots(root, runner=sh):
    managed = []
    for slot in ("daily", "weekly"):
        exec_start = unit_property(f"meute-{slot}.service", "ExecStart", runner)
        if exec_start is None:
            return WARN, "managed slot", "cannot ask the systemd user manager"
        if f"managed-run scheduled {slot}" in exec_start:
            managed.append(slot)
    if not managed:
        return FAIL, "managed slot", "no slot uses the managed launcher yet"
    if len(managed) == 2:
        return WARN, "managed slot", "both slots are managed; a pilot starts with a single slot"
    return OK, "managed slot", f"only the {managed[0]} slot is managed; the other uses the legacy launcher"


def check_ledger(root, runner=sh):
    rc, out = runner(["/usr/bin/python3", os.path.join(HERE, "managed_runs.py"), "list", "--limit", "1"])
    if rc is None or rc != 0:
        return WARN, "ledger", "could not read it with `meute managed-run list`"
    try:
        runs = json.loads(out).get("runs", [])
    except ValueError:
        return WARN, "ledger", "unexpected `managed-run list` output"
    busy = [r for r in runs if r.get("phase") in ("launching", "running", "stopping")
            or r.get("fleet_hold") or r.get("scratch_cleanup_pending") or r.get("retire_pending")]
    if busy:
        return WARN, "ledger", (f"{len(busy)} run(s) are active, held or have cleanup pending; "
                                f"settle them before a maintenance window")
    return OK, "ledger", "no active runs, holds or pending cleanup"


def run_checks(root, browser=None, paseo=None, runner=sh):
    results = []
    for fn in (lambda: check_modules(root, runner), lambda: check_systemd(root, runner),
               lambda: check_writes(root, runner), lambda: check_credentials(root, browser, paseo, runner),
               lambda: check_recovery_timer(root, runner), lambda: check_slots(root, runner),
               lambda: check_ledger(root, runner)):
        try:
            results.append(fn())
        except Exception as exc:  # a broken probe is a result, never a crash
            results.append((WARN, "probe", f"a check could not run: {type(exc).__name__}"))
    return results


def report(results, maintenance_ack=False):
    lines = ["", "  managed pilot (read-only)"]
    for level, name, detail in results:
        lines.append(f"    {level:<4} {name}: {detail}")
    lines.append(f"    {INFO:<4} provider login: not probed here. A shell probe can pass where the service "
                 f"fails; run `claude auth status --json` in a disposable systemd user service with the "
                 f"target unit's working directory and PATH, and record only the login status.")
    lines.append(f"    {INFO:<4} stop receipt: proving it needs an owner-triggered stop of one real run.")
    failed = [name for level, name, _ in results if level == FAIL]
    lines.append("")
    if failed:
        lines.append(f"  first failing step: {failed[0]}")
    else:
        lines.append(f"  nothing failed. Before the window: back up, drain, inspect the generated units "
                     f"({RUNBOOK}).")
        if maintenance_ack:
            lines.append(f"  inside the window the runbook installs the pilot slot with: {INSTALL}")
    return "\n".join(lines), (1 if failed else 0)


def main(argv=None):
    cli = argparse.ArgumentParser(prog="meute doctor --pilot")
    cli.add_argument("--pilot", action="store_true")
    cli.add_argument("--browser", metavar="FILE")
    cli.add_argument("--paseo", metavar="FILE")
    cli.add_argument("--maintenance-ack", action="store_true")
    args = cli.parse_args(argv)
    text, code = report(run_checks(ROOT, args.browser, args.paseo), args.maintenance_ack)
    print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
