# Managed host runs and the managed API

Managed host runs let an operator start, watch, stop and reconcile individual
host-runtime Meute runs by id. Each run is a transient systemd user unit
tracked in SQLite. The service identity is stored independently of the public run ID. The same
operations are exposed to a local client (the Paseo plugin, or a browser page)
through a token-protected HTTP API. This page covers the threat model, setup,
operations and the API reference.

## Threat model

- **Same unix user.** Meute and the Paseo daemon must run as the same unix
  user. The Paseo listener is an owner-only Unix socket
  (`state/managed-api/meute.sock`, mode 0600, peers checked with
  `SO_PEERCRED`), and the managed runs live in that user's systemd manager.
  Anything else that runs as that user can read the credentials file and the
  database and is not defended against.
- **Token scopes are shared.** Whoever can call the Paseo plugin uses that
  token's scopes (`read`, `start`, `stop`, `reconcile`, `budget`, `repos`). Issue the plugin the
  narrowest scopes it needs; do not hand `reconcile` to a client that should
  only watch.
- **Separate tokens per listener.** The browser listener
  (`meute web --managed-credentials`) and the Paseo listener
  (`--paseo-managed-credentials`) must not share a token. Pass
  `--distinct-from <other file>` to either listener, or run
  `meute managed-token check`, and Meute refuses to start or exits non-zero
  when a digest appears in both files. The check runs only at listener start
  and only when `--distinct-from` is passed; nothing re-checks later or
  stops you from starting a listener without it.
- Only SHA-256 digests are stored. The token check compares digests with
  `hmac.compare_digest` and fails closed on any malformed input.
- Writes stay gated by the owner's `state/fleet-writes.enabled` flag
  (`writes-disabled` otherwise).

## Requirements

For `/usr/bin/python3` (the interpreter the managed commands use): the
distribution packages `python3-dbus` and the GLib bindings `python3-gi`, plus
`python3-yaml` (PyYAML). On Debian and Ubuntu:

```sh
sudo apt install python3-dbus python3-gi python3-yaml
```

A systemd user manager must be running for the user (`loginctl enable-linger
"$USER"` for unattended hosts).

## Enabling the listener

```sh
# 1. issue a token for the plugin; the plaintext is printed once (or written
#    to a 0600 file with --plaintext-file) and only its digest is stored
meute managed-token create --operator paseo --scopes read,start,stop,reconcile \
    --credentials ~/.config/meute/paseo-credentials.json \
    --plaintext-file ~/.config/meute/paseo-token.json

# 2. run the listener (keep it under a user service or a terminal)
meute web --paseo-managed-credentials ~/.config/meute/paseo-credentials.json \
    --distinct-from ~/.config/meute/browser-credentials.json
```

`managed-token create` refuses to overwrite an existing operator or plaintext
file, keeps the credentials file at mode 0600, and never logs the token. Run
it again with a new `--operator` to add another record to the same file.

The credentials file is a private (mode 0600, owner-owned, at most 64 KiB)
JSON array:

```json
[{"operator": "paseo", "sha256": "<64 hex digits>", "scopes": ["read", "start", "stop", "reconcile"]}]
```

`operator` matches `[A-Za-z0-9._@:-]{1,64}` and is recorded on every receipt;
`scopes` is a non-empty subset of `read`, `start`, `stop`, `reconcile`, `budget`, `repos`.
`budget` lets the holder change the permanent weekly ceiling (see below); it is
never implied by the other scopes. `repos` lets the holder switch repos in and out
of the scope and add new ones (see [Repos](#repos)); nothing else implies it. These
two are the only scopes that edit the manifest.

The plugin file is `{"token": "..."}`; clients send
`Authorization: Bearer <token>`, with `Host: localhost` over the socket.

### Recovery

Meute starts a per-run recovery service before committing the run and request
key. If the caller exits before commit, SQLite rolls back the claim. A retry
can then launch the run. After commit, the recovery service settles an
interrupted launch without submitting a second workload.

Managed listeners also run `managed-run recover` at startup and then at
30-second intervals under a shared recovery lock. This resumes recovery if
a per-run service was interrupted, including after a user-manager restart.
A run may still appear **Running** before the next recovery pass completes.
A stop requested during that window can return **Stop requested** and then
settle as **Unconfirmed** if the old systemd job can no longer supply stop
proof. After verified reconciliation, the original outcome remains
**Unconfirmed** and the hold is released. The recovery interval is a retry
cadence. A busy recovery lock or an unavailable user bus can delay settlement.

`install-timers --managed-host` (or `--managed-slot daily|weekly`) also
installs `meute-managed-recover.timer`, which runs the same recovery every
15 minutes. Keep it: it is defence in depth for the time the listener is not
running.

## Database

Runs and request keys live in `state/managed-runs/runs.sqlite3`. The first
writable open of an existing store migrates it in place and creates
`state/.managed-runs-initialized`. Read-only commands leave both files alone.
Keep the marker with the rest of the state. If the database or its directory
goes missing, managed and legacy starts are refused until the store is
restored.

New launches and their retries use their stored service identity. Existing
runs retain the service names their earlier revision used.

A staged manual run dispatches a private snapshot of the approved manifest,
policy override, queue entry and template. Recovery removes this snapshot
with the run's scratch files.

See [Managed run operations](MANAGED-RUN-OPERATIONS.md) for maintenance,
backup, upgrade and rollback.

## Stopping, holds and reconciliation

- A stop of a **running** run asks systemd to stop the exact unit and records
  a durable proof (invocation id, job result, empty cgroup). The run is
  `stopping` and holds the fleet until the proof exists or it becomes
  `unconfirmed`.
- After the proof is durable, Meute retires the exact unit with
  `ResetFailedUnit` so a job that ignored TERM does not leave a `failed`
  unit behind. It only does so when the run id is a valid 32-hex id, the unit's
  InvocationID equals the proof's, and the unit is `failed` or `inactive`
  with no job. While the unit is active, has a job, or the reset fails,
  `retire_pending` stays true and each recovery pass retries, up to 20
  attempts, then logs that it gave up (and `retire_pending` becomes false). A
  unit that is gone or belongs to a different invocation is final: it is
  logged and never reset. None of this changes the stopped result. Recovery's
  messages go to the listener's stderr prefixed `managed-recover:`.
- The same retirement applies to the other terminal runs that can leave a
  `failed` unit: a run that ended `finished` with a non-zero `exit_code` (for
  example 11, the runner lock), and an `unconfirmed` run, such as one killed
  out of band, once it is reconciled. The unit must be the invocation the run
  recorded. A run that is still `launching`, `running` or `stopping`, or
  `unconfirmed` and not yet reconciled, is never touched. A clean exit leaves no
  failed unit and creates no obligation. Runs that ended before this change are
  not retired retroactively.
- A stop of a **launching** run that was never admitted (no invocation or
  cgroup, same boot and machine) is closed directly as `stopped` with
  `proof.evidence = "admission-closed"` and no fleet hold: leaving `launching`
  in the same transaction makes a late worker return before doing any work,
  which is the same evidence reconcile accepts. Any other case keeps the hold.
- An `unconfirmed` run holds the fleet until a privileged reconcile records
  evidence (`admission-closed`, `cgroup-drained` or `same-host-reboot`):

  ```sh
  meute managed-run list | jq '.runs[] | select(.fleet_hold)'
  meute managed-run reconcile <run id> --operator <name> --key <unique key>
  ```

## Scope of the stop operation

The API can only stop runs that Meute itself started and tracks in the runs
table (managed runs). It cannot stop an unmanaged run (for example one started
by `bin/run.sh` or a non-managed timer), and an unknown id is `not-found`.

## Disabling

Stop the listener, remove or move the credentials file, and (optionally)
`systemctl --user disable --now meute-managed-recover.timer`. Without a listener
no client can reach the API. Existing runs continue and are still tracked by
`meute managed-run` and by the timer.

## Rolling back

Use the [maintenance and rollback procedure](MANAGED-RUN-OPERATIONS.md#roll-back-or-restore).
Finish active runs, holds and unit cleanup before switching to a revision
that predates the current service names.

## API reference

All routes are under `/api/v1/managed/` and need `Authorization: Bearer
<token>`. Bodies are JSON. A client must ignore response fields it does not
know: new fields can be added to any object without a version bump (the
`api_version` changes only for breaking changes).

| Route | Scope | Request | Success |
| --- | --- | --- | --- |
| `GET session` | any valid token | none | 200 `{"operator", "scopes", "api_version": 1, "capabilities": [...]}` |
| `GET runs?limit=N` | `read` | `limit`: 1 to 200, default 50 | 200 `{"runs": [...], "truncated": bool}` |
| `GET run?id=<32 hex>` | `read` | `id` | 200 run |
| `POST start` | `start` | `{"selection_id", "request_key"}` | 202 run (`launching`) or 200 run |
| `POST stop` | `stop` | `{"run_id", "request_key"}` | 202 run (`stopping`) or 200 run |
| `POST reconcile` | `reconcile` | `{"run_id", "request_key"}` | 200 run |
| `GET budget` | `read` | none | 200 `{"manifest", "effective", "override", "week", "spent", "remaining"}` |
| `POST budget` | `budget` | `{"kind": "cost"\|"runs", "amount", "expect"?, "reason"?}` | 200 `{"ok", "changed", "old", "new"}` |
| `GET repos` | `read` | none | 200 scope document (see [Repos](#repos)); needs the `repos` capability |
| `POST repos` | `repos` | `{"expect", "enable"?, "disable"?, "add"?}` | 200 `{"ok", "changed", "enabled", "disabled", "added", "revision"}` |
| `POST review` | `start` | `{"name", "task", "request_key"}` | 202 run |
| `GET inbox`, `GET finding` | `read` | as the browser inbox | 200 |
| `GET results?limit=N` | `read` | `limit`: 1 to 200, default 50 | 200 results document (see [Results](#results)); needs the `results` capability |

`runs` always contains every run that is `launching`, `running` or `stopping`,
and every `unconfirmed` run that has not been reconciled (still holding the
fleet); these do not count against `limit`. All other runs, including
`unconfirmed` runs that were already reconciled, are history: the newest of
them are added up to `limit`, newest first. `truncated` is true when older
history was omitted, so the response size stays bounded however many
reconciled runs accumulate.
`request_key` matches `[A-Za-z0-9._:-]{8,128}`; replaying the same key for the
same target returns the stored result, and using it for a different target is
`key-conflict`. The operator is always the authenticated one; extra body
fields are rejected.

A run object has: `id`, `origin`, `slot`, `phase` (`launching`, `running`,
`stopping`, `finished`, `stopped`, `unconfirmed`), `created` (epoch seconds),
`exit_code`, `reason`, `proof`, `reconciliation`, `fleet_hold`,
`scratch_cleanup_pending`, `retire_pending` and `can_stop`. `retire_pending`
is true while Meute still owes a reset of the run's `failed` systemd unit
after a stop, a failed finish or a reconcile (see Stopping); a client can show it as an unretired unit.

### Capabilities

`GET session` carries `capabilities`, an array of strings naming optional
routes this Meute serves. A Meute that predates the field omits it, and a
client treats a missing field as no capabilities. Capabilities are only ever
added. Today: `results` (the `GET results` route). The v1 behaviour of every
other route is unchanged, and `api_version` stays 1.

### Results

`GET results` (and `meute results --json`, the same document from the same code)
says where each tier-3 ticket stands. It is read-only: it reads `state/stages`,
`state/prs` and `state/log` and never writes them, never calls `gh` or git, never
starts a model, and the socket and token rules are those of every other route
(owner-only socket, `read` scope, Host/Origin checks).

```json
{"schema": 1, "truncated": false, "results": [{
  "key": "alpha/t-published", "repo": "alpha", "ticket": "t-published",
  "phase": "published", "stage": "done", "outcome": "published",
  "verdict": "approve",
  "reviewed_head": "1111111111111111111111111111111111111111",
  "branch": "meute/t-published",
  "pr_url": "https://github.com/alpha/repo/pull/12", "checks": "pass",
  "updated": "2026-12-14T03:00:00+00:00"}]}
```

A ticket appears once its first build with `review: true` has committed (that
is when its `state/stages` row is written); earlier work is not listed. Newest
`updated` first (tickets with no log line last); `truncated` is true when more
tickets than `limit` exist, so the response is bounded.

| Field | Values |
| --- | --- |
| `phase` | `in-flight` (stage is not `done`), `published` (done, with a PR), `done` (done, no PR) |
| `stage` | `review`, `resolve`, `review-2`, `publish`, `done` (the row's stage) |
| `round` | present, and `2`, only while the ticket is in a second resolve round (`resolve_rounds: 2`): `stage` is then `resolve` or `review-2`, the row's `resolve-2` or `review-3` under the known names |
| `outcome` | `null` while in flight; then `published`, `approved` (approved, `push: false`, no PR) or `blocked` |
| `verdict` | `approve`, `changes`, `reject` or `null`: the runner's own note of the latest review, taken from `state/log`, never parsed from model text here; `null` while the `stage` is `review` or `review-2` (that head's review has not run yet, and an older head's verdict is not reported beside it), and when none was logged or the review was Blocked without one |
| `reviewed_head` | the commit the review judged (40 or 64 hex), `null` for a legacy five-column row |
| `branch` | the scratch branch |
| `pr_url` | the draft PR, only a `https://github.com/<owner>/<repo>/pull/<n>` url whose recorded head equals `reviewed_head` and is unambiguous; else `null` |
| `checks` | `none`, `pending`, `pass` or `fail`: the snapshot publish took when it opened the PR (refresh with `meute prs --refresh`; not live CI). `none` is also no PR, no CI, and anything unrecognised: never green |
| `updated` | timestamp of the ticket's latest review/resolve/publish log line, or `null` |

`repo`, `ticket` and `branch` can come from a repository or a model, so each is
stripped of control characters, redacted (lib/redact.py) and cut at 200
characters. Clients must ignore unknown fields; `schema` changes only for a
breaking change. Fixtures: `tests/fixtures/results/`; contract tests:
`tests/test_results.py`. Errors are the table below (`bad-request` for a bad
`limit`, `permission-denied` without `read`).

### Budget

When a Codex limit is configured, `GET budget` also returns `codex` with
integer `limit` and `used` fields. A null `used` means the ledger could
not be verified. Only the CLI sets this limit. Fleet budget changes
preserve it.

`POST budget` runs `meute budget set` for the authenticated operator (recorded as
`paseo:<operator>` in `state/budget-changes.log`). `kind` is `cost` (dollars,
at most two decimals) or `runs`; `expect` (`cost:5.00`, `runs:20`, `none`) makes
the change a compare-and-set, so a client that read the ceiling first cannot
overwrite someone else's change (`budget-changed`). The edit is one line of
`repos.local.yaml`, with a `.bak`; it takes effect at the next run. It is not
gated by `state/fleet-writes.enabled`: the `budget` scope is the owner's grant.
A temporary override (`meute policy set --for`) still wins while it lasts and is
reported in `override`.

### Repos

`GET repos` returns `revision`, `writable`, `running`, `capacity`, `github` and
`repos`. Each repo has an `id`, a `state` (`on`, `off`, or `new` for one that is
not in the manifest) and the facts the picker shows. Host paths are left out. The
GitHub list is read in the background and kept for five minutes: while
`github.loading` is true, ask again.

`POST repos` is a compare-and-set on `revision` (`scope-changed` when it moved).
`enable` and `disable` take names. `add` takes `{"id", "spec"}` for a `new` row, or
`{"github": "owner/name", "spec"}`, with `"enabled": false` to add it switched off.
A client can never send a path or an account. The edit touches only the lines of
the repos named, keeps comments, leaves a `.bak`, and is recorded as
`paseo:<operator>` in `state/scope-changes.log`. It takes effect at the next run and
is not gated by `state/fleet-writes.enabled`: the `repos` scope is the owner's grant.

`POST review` stages and starts one read-only report on a configured repo, on or
off. It passes every gate `start` does, including `state/fleet-writes.enabled`.

### Errors

Every non-2xx response is `{"ok": false, "error": "<code>", "message": "..."}`.
The `error` code is stable and is what clients should match on; `message` is
for humans. A test (`tests/test_webserver_managed.py`) fixes this list.

| Status | Code | Meaning, routes |
| --- | --- | --- |
| 400 | `bad-request` | invalid `limit`, id, key, body or fields (all routes) |
| 401 | `unauthorized` | missing or unknown token (all routes) |
| 403 | `forbidden` | Host, Origin or Sec-Fetch-Site check failed (all routes) |
| 403 | `permission-denied` | the token lacks the route's scope |
| 403 | `writes-disabled` | `start`: managed starts are disabled by the owner flag |
| 404 | `not-found` | unknown route, listener disabled, or unknown run (`run`, `stop`, `reconcile`) |
| 404 | `selection-not-found` | `start`: the selection is unavailable for this operator |
| 409 | `fleet-held` | `start`: a run is stopping, or is `unconfirmed` and not yet reconciled |
| 409 | `run-active` | `start`: another managed run is `launching` or `running`; stop it or wait. A replay of an earlier key still returns its stored receipt |
| 409 | `key-conflict` | `start`, `stop`, `reconcile`: the key was used for different input |
| 409 | `selection-consumed` | `start`: the selection was already started |
| 409 | `selection-changed` | `start`: the manifest or policy changed after staging |
| 409 | `selection-inactive` | `start`: the selection is cancelled or expired |
| 409 | `container-run` | `start`: the selection needs a container, not the host |
| 409 | `budget-changed` | `budget`: `expect` no longer matches the manifest |
| 409 | `budget-unwritable` | `budget`: only the tracked `repos.yaml` exists |
| 400 | `budget-refused` | `budget`: the amount or the manifest was refused (message says why) |
| 409 | `scope-changed` | `repos`: `expect` no longer matches the manifest |
| 409 | `scope-unwritable` | `repos`: only the tracked `repos.yaml` exists |
| 400 | `scope-refused` | `repos`: the change was refused and nothing was written (message says why) |
| 503 | `scope-unreadable` | `repos`: the manifest could not be read |
| 409 | `github-off` | `repos`: no GitHub account is configured |
| 404 | `repo-not-found` | `repos`, `review`: no such repo, or the account cannot read it |
| 400 | `task-refused` | `review`: not a read-only report task |
| 409 | `run-not-unconfirmed` | `reconcile`: the run is not `unconfirmed` |
| 409 | `reconciliation-evidence-unavailable` | `reconcile`: drain could not be verified |
| 500 | `internal-error` | unexpected server error (all routes) |
| 503 | `systemd-too-old` | `start`: the host's systemd is older than 254 (see the operations runbook) |
| 503 | `unavailable` | the managed run service failed or refused for another reason |

`admission-closed` is a reconciliation evidence value in a run's
`reconciliation` or `proof` object, not an HTTP error code.
