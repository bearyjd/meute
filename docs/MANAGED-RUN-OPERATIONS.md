# Managed run operations

This runbook applies to managed Linux host runs with per-launch systemd service identities. Use the same Meute checkout path and Unix user throughout an upgrade. The systemd user manager, cgroup identity and stored selection paths are part of the run's evidence. The rollout status is in the [roadmap](ROADMAP.md).

## Requirements

Managed launches need **systemd 254 or newer** as the user manager. Meute
starts each run and its recovery worker with `systemd-run --expand-environment=no`,
and the systemd-run manual page marks that option "Added in version 254". An older
systemd (Debian 12 ships 252) rejects it. Meute checks the version before it
launches: `meute managed-run start` and `scheduled` refuse with
`systemd too old for managed runs` and the version found, the browser and Paseo API
answer `503 systemd-too-old`, and `meute doctor` reports it (a failure once a managed
store exists, otherwise a warning). The check runs `systemctl --version`, which reports the installed systemd, not necessarily the running user manager: after a package upgrade the manager can stay older until it re-executes or the host reboots, so restart the user manager (or reboot) after upgrading systemd. An unreadable version is not a refusal; the launch then reports whatever `systemd-run` says.
The legacy, unmanaged slots do not use these options.

## Prepare a maintenance window

1. Record the exact Meute and Paseo plugin revisions, the effective manifest and policy files, and the current user units and their enablement. Use `systemctl --user cat UNIT` to capture overrides as well as the generated unit files. Keep that record private.
2. Turn off **Allow managed run controls** in the plugin. Stop the browser and private Paseo listeners that serve this checkout. In a terminal, use Ctrl-C in each listener's session. For service-managed listeners, stop the named local units and disable any activation on restart for the maintenance window. Confirm the browser port and the Unix socket no longer accept connections. A stopped service can leave a socket file behind. This stops new requests through those listeners. Meute's CLI remains available to finish recovery.
3. Suspend the daily and weekly timers and any other scheduler targeting this checkout. Keep the existing recovery timer until active runs and holds are settled. Check `meute managed-run list --limit 1` for active runs and holds, and use `meute managed-run status RUN_ID` to check known runs with scratch or unit cleanup pending. Let legacy drains and other running commands finish as well.
4. Finish recovery and resolve any hold through the currently installed Meute. Keep the fleet stood down if the result is ambiguous. Before taking the backup, stop the periodic recovery timer and wait for its service and any per-run recovery workers for this checkout to finish. Pause other processes that write `state/` or the effective configuration during the snapshot.

## Back up the run store and settings

Keep a private snapshot outside the checkout. Preserve the entire `state/` tree apart from the database directory and the runtime API directory. The retained state includes `state/.managed-runs-initialized`, run selections and their cancellation markers, legacy selection claim markers, finding receipts, the staging gate, and client and listener credential files. Save the effective manifest and policy if they live elsewhere, along with any private unit and plugin settings you need to restore. The database snapshot preserves both the run rows and their request-key bindings.

Run from the installation root after quiescing the writers. For a first install with no managed store, skip the database part.

```sh
(
set -eu
umask 077
snapshot="$(mktemp -d "$HOME/meute-managed-backup.XXXXXX")"
tar --exclude='state/managed-runs' --exclude='state/managed-api' \
    -cf "$snapshot/fleet-state.tar" state
python3 - "$snapshot/runs.sqlite3" <<'PY'
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

store = Path("state/managed-runs/runs.sqlite3").absolute()
target = Path(sys.argv[1])
with closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True)) as source:
    target.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(target)) as backup:
        source.backup(backup)
        if backup.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise SystemExit("Backup failed SQLite integrity_check")
PY
printf '%s\n' "$snapshot"
)
```

Require successful exit of both archive and database commands before relying on the snapshot. SQLite's backup API takes a consistent database snapshot. The maintenance window keeps it aligned with the selection and configuration files. Keep backup copies owner-only. [SQLite backup API](https://www.sqlite.org/backup.html)

## Upgrade

- A fresh managed install creates `state/.managed-runs-initialized` before its first ledger. After that, losing the database or the entire `state/managed-runs` directory blocks managed and legacy starts. Keep the marker in place and restore the database. If initialization was interrupted before a database was created, investigate that partial state before attempting recovery.
- For an earlier managed-host prototype, back up the existing database, then run `meute managed-run recover` while the store is still present. This first writable open creates the initialization marker and adds any missing columns in place. Read-only commands leave the ledger and marker unchanged. Run recovery on the original host and verify a known run's phase and proof before enabling schedules. If the entire state tree is lost, including the marker, the installation has no local record of the previous store. Keep it stood down until the old state is verified and restored.
- Each new launch stores its systemd service identity alongside the run ID. Existing managed rows keep their original service names after the database upgrade, including rows with active services. New rows keep their identities on retries.
- The older event-based prototype's `state/runs/` is a separate format. Keep it intact. A deployment that ran that prototype needs an explicit migration review before enabling this runner.
- Compare the listener’s managed API version with the plugin’s required version. If you need new credentials, use [the managed token tool](managed-api.md#enabling-the-listener). Smoke-test the private socket and loopback browser with a read-only credential before granting action scopes.
- `meute doctor --pilot [--browser FILE --paseo FILE] [--maintenance-ack]` is a read-only checklist for the first managed pilot. It starts nothing and prints no token. Run it from the checkout the timers use: the ledger and the writes flag are read from the checkout it runs in, and units that point at another checkout are a FAIL. Each step is `ok`, `warn` (advisory), `TODO` (expected before the window and not done: recovery timer or managed slot not installed, writes flag absent) or `FAIL` (wrong or unconfirmed). It checks the managed interpreter's modules, the systemd version, the writes flag, that the two credential files are private and share no token (a warning if the plugin credential holds a scope beyond `read,start,stop`; both files must be passed or it is a FAIL), that the recovery timer is active and runs `managed-run recover` from this checkout, that exactly one slot uses the managed launcher with an active timer (none is a TODO, both is a warning), and every unit must name a `<checkout>/bin/meute` it can read: a wrapper, a relative path or a unit with more than one `ExecStart` entry is a FAIL, not a match, and that no run is active or held and none awaits cleanup, among the live runs and the 200 newest others (older finished runs are not read). The exit code is 0 only when no step is `FAIL` or `TODO`. The last line names the first FAIL; with only TODO steps left it says what is still to do, and prints the install command only with `--maintenance-ack` and only when the recovery timer or the managed slot is what is missing (the writes flag is the owner's to set); with nothing left it says so and lists any warnings. It does not probe the provider login (a probe from a shell can pass where the service fails; use the disposable-unit check below) and does not prove the stop receipt. No rollback line is printed: roll back in the runbook's drain-first order.
- Credential scope sets are anonymous. Each group separated by `|` is a distinct combination held by one or more credentials. A warning also appears if no single Paseo credential has `read,start,stop`. Limited access may be intentional. Verify the client's actual scopes with `GET session` before using controls. The writes flag alone cannot grant permission.
- A reviewed single-slot pilot uses `meute install-timers --managed-slot daily` (or `weekly`). The installer rewrites both slot units and arms both timers, with the other slot using the legacy launcher. Inspect both generated units against the maintenance record before using the installer on a customized system. Verify the selected launcher, the calendars, and the recovery timer before using live controls.

## Existing Paseo daemon and provider accounts

The Paseo plugin shares one Meute operator token across clients that have
`daemon.manage` on that host. The plugin setting applies to the host. Each
token scope bounds which actions those clients can request. Other code
running as the same Unix user can access the listener and its local credential
files directly. Use the existing daemon for the pilot only with clients and
plugins you trust with the scopes you grant.

Meute launches the provider CLI from a systemd user service under that Unix
user. It uses the service's HOME and environment. Paseo's per-agent provider
profile and environment overrides are independent. Before the first real
workload, check the provider's login status in a disposable systemd user
service with the same working directory and PATH as the target unit. For
Claude, use `claude auth status --json` and record only the login status and
authentication method. A status probe does not submit a prompt.

## Roll back or restore

1. Follow the same maintenance procedure through verified completion of active runs, holds and cleanup. A revision predating managed runs lacks the admission gate. Keep the fleet stopped until there is independent evidence that managed workloads are gone. Keep the current ledger and a fresh backup even after rolling back the code.
2. For a code-only rollback, switch to the saved Meute and plugin revisions and keep the newest state. Keep newer run receipts and request keys in place. Verify the older managed revision against a copy of the current database before switching. Finish active runs and any pending unit cleanup with the current revision before downgrading to one that predates per-launch service names. Revisions predating managed runs cannot display their receipts. Read those receipts with the matching managed revision.
3. Restore the previous user-unit files and enablement from the maintenance record. Check each `ExecStart` points to a command the restored revision actually provides. If returning to legacy slots, disable the managed recovery timer after all managed cleanup has completed. Running `install-timers` without arguments rewrites the slot launchers and re-arms the legacy timers. It leaves any previously installed managed recovery timer enabled until you explicitly disable it. Reload the user manager after changing unit files.
4. Restore a snapshot only for lost or damaged state. Preserve the damaged files for inspection. Restore the SQLite snapshot and matching selection and configuration state while all writers are stopped. Check SQLite integrity and compare the known receipts and holds with the maintenance record. A snapshot predating later requests has lost their key bindings. Account for any later activity before permitting new work. Reopen listeners and re-arm only the units and scopes approved for the restored installation.

Backing up the managed database alone cannot settle an unconfirmed run. Its stop and reconciliation evidence is still checked against the current machine and boot.


## Tested listener restart

A disposable systemd user manager and its private Meute listener restarted
on both Meute `1efd82c` and the launch-safeguards follow-up `7882430`. With
recovery briefly locked to reproduce the stale state, the API still listed a
dead workload as **Running**. A stop request returned HTTP 202, held admission
and carried no proof. After recovery resumed, the result became
**Unconfirmed** without a recovery timer. The API replayed the earlier
verified stop receipt unchanged. A stop-only credential could not reconcile.
A separate reconciliation credential verified that the cgroup was drained
and reopened admission while preserving the unconfirmed outcome.

## Tested Paseo versions

Chromium and a disposable Paseo 0.19.1 daemon passed joint acceptance with
Meute `5a1e5dc` and plugin main `3bf1e47`. Chromium stopped a scheduled run,
Paseo replayed the verified receipt, and Paseo started and stopped a staged
run that Chromium observed. The settings gate refused disabled controls and
the stop credential could not reconcile. Earlier checks exercised these paths
on Paseo 0.19.3. Both versions used synthetic workloads.
