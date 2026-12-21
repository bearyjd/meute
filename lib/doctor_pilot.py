#!/usr/bin/env python3
"""`meute doctor --pilot`: a read-only checklist for the first managed pilot.

It starts nothing, writes nothing and prints no token. It only reads: the
managed interpreter's modules, the systemd version, the owner's writes flag,
the two credential files it is handed, the managed units and the ledger. The
provider login is NOT probed: a probe from a shell can pass where the same
probe inside the service fails, so the runbook's disposable-unit check is the
evidence and this tool only says so.

    meute doctor --pilot [--browser FILE] [--paseo FILE] [--maintenance-ack]

Each step ends in one of four states:

  ok    confirmed.
  warn  advisory only (extra plugin scopes, both slots managed); never blocks.
  TODO  expected before the window and not done yet (the recovery timer or the
        managed slot is not installed, the writes flag is absent). Blocks.
  FAIL  wrong, or could not be confirmed (a skipped credential check, an
        unreadable manager or ledger, units that belong to another checkout).
        Blocks.

Exit 0 only when no step is FAIL or TODO. The last line names the first FAIL;
else, when only TODO steps remain, says what is not installed yet and (with
--maintenance-ack, and only then) the install command; else says nothing is
left, listing any warnings. No rollback line is ever printed: rolling back
follows the runbook's drain-first order.

Run it from the checkout the timers use. The ledger and the writes flag are
read from the checkout this script lives in, so units that point at another
checkout are a FAIL, not an ok.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys

sys.dont_write_bytecode = True   # a read-only tool leaves no .pyc behind
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "tui"))

RUNBOOK = "docs/MANAGED-RUN-OPERATIONS.md#prepare-a-maintenance-window"
PLUGIN_SCOPES = {"read", "start", "stop"}   # what the pilot's plugin credential should hold
INSTALL = "meute install-timers --managed-slot daily"
INSTALLABLE = {"recovery timer", "managed slot"}   # the TODO steps install-timers fixes
OK, WARN, TODO, FAIL, INFO = "ok", "warn", "TODO", "FAIL", "info"
BUSY_PHASES = ("launching", "running", "stopping")
LEDGER_LIMIT = 200   # managed_runs.LIST_MAX: every live or held run, plus the 200 newest others


def sh(argv, timeout=8):
    """(returncode, stdout) of a read-only command; (None, '') if it cannot run."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return done.returncode, done.stdout
    except (OSError, subprocess.SubprocessError):
        return None, ""


def unit_property(unit, prop, runner=sh):
    rc, out = runner(["systemctl", "--user", "show", unit, "-p", prop, "--value"])
    return out.strip() if rc == 0 else None


def exec_root(exec_start):
    """The checkout a unit's ExecStart runs: the directory above `bin/meute` in
    `path=<root>/bin/meute ;`, or None when that cannot be read (a wrapper, a
    relative path, a second ExecStart entry, anything unexpected). None is never
    treated as a match."""
    text = exec_start or ""
    if len(re.findall(r"\bpath=", text)) != 1:
        return None   # none, or several entries: which one runs is not knowable here
    match = re.search(r"path=(/.+?)/bin/meute\s*;", text)
    if not match or "argv[]=" in match.group(1) or " ; " in match.group(1):
        return None
    return os.path.realpath(match.group(1))


def runs_subcommand(exec_start, *words):
    """True when ExecStart runs `managed-run <words...>` as whole words."""
    return re.search(r"managed-run " + r"\s+".join(map(re.escape, words)) + r"(?=\s|;|\}|$)",
                     exec_start or "") is not None


def same_checkout(exec_start, root):
    """(True, None) same checkout; (False, text) otherwise, including unreadable."""
    other = exec_root(exec_start)
    if other is None:
        return False, "cannot tell which checkout it runs"
    if other != os.path.realpath(root):
        return False, f"it runs the checkout at {other}, not this one: run this command from that checkout"
    return True, None


def check_modules(root, runner=sh):
    rc, _ = runner(["/usr/bin/python3", "-B", "-c", "import dbus, gi, yaml"])
    if rc == 0:
        return OK, "python3 modules", "dbus, gi and yaml import under /usr/bin/python3"
    return FAIL, "python3 modules", ("/usr/bin/python3 cannot import dbus, gi and yaml "
                                     "(python3-dbus, python3-gi, python3-yaml)")


def check_systemd(root, runner=sh):
    import managed_runs
    version = managed_runs.systemd_version()
    if version is None:
        return FAIL, "systemd", "could not read the version"
    if version < managed_runs.SYSTEMD_MINIMUM:
        return FAIL, "systemd", f"found {version}, managed runs need {managed_runs.SYSTEMD_MINIMUM} or newer"
    return OK, "systemd", f"{version} (needs {managed_runs.SYSTEMD_MINIMUM} or newer)"


def check_writes(root, runner=sh):
    import receipt_keys
    if receipt_keys.writes_enabled(os.path.join(root, "state")):
        return OK, "writes flag", "state/fleet-writes.enabled passes: check session scopes before starting or stopping"
    return TODO, "writes flag", ("state/fleet-writes.enabled is absent or not a passing record: "
                                 "starts and stops answer writes-disabled until the owner sets it")


def check_credentials(root, browser=None, paseo=None, runner=sh):
    import managed_web
    if not browser or not paseo:
        return FAIL, "credentials", "not checked: pass --browser FILE and --paseo FILE"
    loaded = {}
    for label, path in (("browser", browser), ("paseo", paseo)):
        try:
            loaded[label] = managed_web.load_credentials(path)
        except ValueError as exc:
            return FAIL, "credentials", f"{label} file: {exc}"
    if managed_web.shared_digests(loaded["browser"], loaded["paseo"]):
        return FAIL, "credentials", "the browser and Paseo files share a token; issue each its own"
    details = ["private and distinct"]
    for label in ("browser", "paseo"):
        groups = {frozenset(scopes) for _, scopes in loaded[label].values()}
        summary = " | ".join(sorted(",".join(sorted(group)) for group in groups))
        details.append(f"{label} scope sets [{summary}]")
    plugin = [set(scopes) for _, scopes in loaded["paseo"].values()]
    warnings = []
    extra = set().union(*plugin) - PLUGIN_SCOPES
    if extra:
        warnings.append(f"extra Paseo scopes: {','.join(sorted(extra))}")
    if not any(PLUGIN_SCOPES <= group for group in plugin):
        warnings.append("no single Paseo credential has read,start,stop for full controls")
    return WARN if warnings else OK, "credentials", "; ".join(
        details + warnings + ["check GET session for the active credential's scopes"])


def check_recovery_timer(root, runner=sh):
    unit = "meute-managed-recover.timer"
    load = unit_property(unit, "LoadState", runner)
    if load is None:
        return FAIL, "recovery timer", "cannot ask the systemd user manager"
    if load != "loaded":
        return TODO, "recovery timer", f"{unit} is not installed"
    if unit_property(unit, "ActiveState", runner) != "active":
        return FAIL, "recovery timer", f"{unit} is installed but not active"
    service = unit_property("meute-managed-recover.service", "ExecStart", runner)
    if service is None or not runs_subcommand(service, "recover"):
        return FAIL, "recovery timer", "meute-managed-recover.service does not run `managed-run recover`"
    same, why = same_checkout(service, root)
    if not same:
        return FAIL, "recovery timer", f"the recovery unit: {why}"
    return OK, "recovery timer", f"{unit} is active and runs `managed-run recover` from this checkout"


def check_slots(root, runner=sh):
    managed = []
    for slot in ("daily", "weekly"):
        exec_start = unit_property(f"meute-{slot}.service", "ExecStart", runner)
        if exec_start is None:
            return FAIL, "managed slot", "cannot ask the systemd user manager"
        if not runs_subcommand(exec_start, "scheduled", slot):
            continue
        same, why = same_checkout(exec_start, root)
        if not same:
            return FAIL, "managed slot", f"the {slot} unit: {why}"
        managed.append(slot)
    if not managed:
        return TODO, "managed slot", "no slot uses the managed launcher yet"
    for slot in managed:
        if unit_property(f"meute-{slot}.timer", "ActiveState", runner) != "active":
            return FAIL, "managed slot", f"meute-{slot}.timer is not active"
    if len(managed) == 2:
        return WARN, "managed slot", "both slots are managed; a pilot starts with a single slot"
    return OK, "managed slot", (f"only the {managed[0]} slot is managed and its timer is active; "
                                f"the other uses the legacy launcher")


def check_ledger(root, runner=sh):
    state = os.path.join(root, "state")
    store = os.path.join(state, "managed-runs", "runs.sqlite3")
    if not os.path.lexists(store) and not os.path.lexists(os.path.join(state, ".managed-runs-initialized")):
        return OK, "ledger", "no ledger yet: this checkout's state/ has none (the first managed run creates it)"
    rc, out = runner(["/usr/bin/python3", "-B", os.path.join(HERE, "managed_runs.py"), "list", "--limit", str(LEDGER_LIMIT)])
    if rc is None or rc != 0:
        return FAIL, "ledger", "could not read it with `meute managed-run list`"
    try:
        runs = json.loads(out).get("runs", [])
    except (ValueError, AttributeError):
        return FAIL, "ledger", "unexpected `managed-run list` output"
    busy = [r for r in runs if r.get("phase") in BUSY_PHASES
            or r.get("fleet_hold") or r.get("scratch_cleanup_pending") or r.get("retire_pending")]
    if busy:
        return FAIL, "ledger", (f"{len(busy)} run(s) are active, held or have cleanup pending; "
                                f"settle them before a maintenance window")
    return OK, "ledger", (f"no active or held run and no pending cleanup among the live runs and the "
                          f"{LEDGER_LIMIT} newest others")


def run_checks(root, browser=None, paseo=None, runner=sh):
    steps = (("python3 modules", lambda: check_modules(root, runner)),
             ("systemd", lambda: check_systemd(root, runner)),
             ("writes flag", lambda: check_writes(root, runner)),
             ("credentials", lambda: check_credentials(root, browser, paseo, runner)),
             ("recovery timer", lambda: check_recovery_timer(root, runner)),
             ("managed slot", lambda: check_slots(root, runner)),
             ("ledger", lambda: check_ledger(root, runner)))
    results = []
    for name, fn in steps:
        try:
            results.append(fn())
        except Exception as exc:  # a broken probe is a result, never a crash or a pass
            results.append((FAIL, name, f"could not run: {type(exc).__name__}"))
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
    todo = [name for level, name, _ in results if level == TODO]
    warned = [name for level, name, _ in results if level == WARN]
    lines.append("")
    if failed:
        lines.append(f"  first failing step: {failed[0]}")
    elif todo:
        lines.append(f"  not ready, nothing wrong: still to do before live controls: {', '.join(todo)}. "
                     f"Before the window: back up, drain, inspect the generated units ({RUNBOOK}).")
        installable = [n for n in todo if n in INSTALLABLE]
        if "writes flag" in todo:
            lines.append("  the writes flag is the owner's to set (state/fleet-writes.enabled); "
                         "installing timers does not set it.")
        if installable and maintenance_ack:
            lines.append(f"  inside the window the runbook installs the pilot slot with: {INSTALL}")
    else:
        note = f" ({len(warned)} warning(s): {', '.join(warned)})" if warned else ""
        lines.append(f"  nothing failed and nothing is left to install{note}. This is not the provider "
                     f"login check or the stop receipt; do both before live controls.")
    return "\n".join(lines), (1 if failed or todo else 0)


def main(argv=None):
    cli = argparse.ArgumentParser(
        prog="meute doctor", allow_abbrev=False,
        usage="%(prog)s\n       %(prog)s --pilot [--browser FILE] [--paseo FILE] [--maintenance-ack]",
        description="With no arguments, check fleet deployability. For the managed pilot, "
                    "use the checkout the timers use and supply both credential files. "
                    "Omitting either file makes the credential check fail.",
        epilog="The pilot exits 1 for FAIL or TODO and 0 for ok or warn only. "
               "Check provider login separately. See docs/MANAGED-RUN-OPERATIONS.md.")
    cli.add_argument("--pilot", action="store_true", required=True,
                     help="run the read-only managed pilot checklist")
    cli.add_argument("--browser", metavar="FILE", help="browser credential file")
    cli.add_argument("--paseo", metavar="FILE", help="Paseo plugin credential file")
    cli.add_argument("--maintenance-ack", action="store_true",
                     help="show the install command if a timer or slot needs installation "
                          "and no checks failed. Never runs it.")
    args = cli.parse_args(argv)
    text, code = report(run_checks(ROOT, args.browser, args.paseo), args.maintenance_ack)
    print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
