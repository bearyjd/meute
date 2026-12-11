# Roadmap

Status of Meute as of `main` at `ba66c38`.
There are no tagged releases; see [CHANGELOG.md](../CHANGELOG.md) for what is
done and when. Every item below names its source.

## Done

Everything in [CHANGELOG.md](../CHANGELOG.md), in particular:

- Runner, quota gates, timers, manifest and policy (PRP-001 phase 1, accepted).
- Triage inbox: terminal (`meute tui`) and web page with Run tab (PRP-003
  screen 1, built 2026-09-07; web page #32).
- Container execution path, PRP-004 phases 1, 2a and 2b, with the Claude token
  secret (#23, #27, #28, #29).
- Resilience plan items P0 to P2 (#33 to #62).
- Evidence export, readiness validation (4.1, 4.2), durable decision receipts
  (3.1a, 3.1b), run selections (3.2) (#66 to #79).
- Early GitHub triage and `meute scan` (#80 to #86), and the managed read
  surface for a disposable Fleet listener (#72).
- Managed host runs with a scoped API, verified stop receipts, reconciliation,
  recovery and failed-unit retirement landed in [Meute PR #94](https://github.com/bearyjd/meute/pull/94).

## In progress / in review

- [Meute PR #96](https://github.com/bearyjd/meute/pull/96) brings the
  approved-input snapshot, missing-store
  guard, independent launch recovery and per-launch service names to the
  merged API. See [Managed run operations](MANAGED-RUN-OPERATIONS.md) for
  its backup, upgrade and rollback procedure.
- The [Meute Fleet controls](https://github.com/bearyjd/meute-fleet-plugin/pull/42)
  have merged. The [listener restart test](MANAGED-RUN-OPERATIONS.md#tested-listener-restart)
  verified a stop request sent while the ledger still showed **Running**. A separate
  [joint check on Paseo 0.19.1](MANAGED-RUN-OPERATIONS.md#tested-paseo-versions)
  exercised both start and stop on the daemon version planned for the pilot.
  Before enrolling the live fleet, check the provider account available to the
  systemd service, choose the scopes shared by clients on the existing daemon,
  and start with a single daily slot.

## Planned / open

### Scan and triage follow-ups, issue #90

Deferred when #88 was narrowed. Earlier attempts failed adversarial review and
are reference only (branch `fix/scan-followups-87`).

- A. Queue left in place when `notify` is turned off during a scan (Medium).
- B. Tokens that cannot list organisations still advance the listing cutoff
  (Medium).
- C. Unpinned triage can be affected by an active `gh auth switch` mid-run
  (Medium). Workaround today: set `account:` on the `triage:` entry (#84).
  `gh_community.py` and enterprise `GH_HOST` have the same exposure.
- D. Session cookie scope: done in #91 (cookie removed). The issue checkbox is
  still open as of this writing.
- E. A deadline expiring just before dispatch marks a lookup or page as
  attempted (Low).
- A per-item "detail" notification mode (removed from #86), only if counts prove
  insufficient.

### Issue #92: `meute health` and a scan that never succeeded

`meute health` times a scan only from the timer unit file. With a private or
replaced `HOME` a configured scan that never succeeded reads healthy. Proposed
fix in the issue: record the last successful scan time in `state/`.

### Issue #51: claude prompt on stdin

The change merged in #85 ("Refs #51"); the issue is still open. #85 states what
it did not verify: no run in the pinned image with a real token, the
`distrobox-host-exec podman` route, and `codex`, which still takes its prompt as
an argument (documented in the README). Whether #51 can be closed is the
owner's call.

### PRP-004, phases not built

Source: `docs/prp/PRP-004-container-review-publish.md` section 6 and section 8
(open items). Phases 1, 2a and 2b are merged; the rest is not.

- Phase 3: Codex observed (an observation week), needs a Codex quota probe and
  the credentials fixed first.
- Phase 4: review stage (and demotion).
- Phase 5: publish, don't merge (the manifest accepts `push` and `auto_merge`
  keys, but nothing acts on them).
- Phase 6: GitHub MCP in the review stage.
- Phase 7: spec and critique on Fable.
- Open items in section 8, among them: the preflight cannot detect a revoked
  credential; which directory codex's `-s workspace-write` sandbox derives its
  writable root from; the OAuth refresh-token rotation test; `gh pr checks`
  exit status on a PR with zero checks.
- The PRP's own status lines (header, Claude token secret rows) still describe
  the token-secret work as "built on `feat/claude-token-secret`, pending
  review"; it merged as #29.

### PRP-002 and PRP-003

- PRP-002 (cheap-tier execution via OmniRoute): proposed, gated on a
  measurement, not built (`docs/prp/PRP-002-omniroute-executor.md`).
- PRP-003: screen 1 built; the remaining screens are blocked on PRP-002
  (`docs/prp/PRP-003-triage-tui.md`).

### Milestone 3 run control

#75 states that "run control (3.2 to 3.4)" was out of scope there. Of those,
3.2 (run selections) is merged (#79) and starts nothing: the README says
"Starting one is a later roadmap step". The later steps (3.3, 3.4) are not
described in this repository; the roadmap that numbers them is not here, so
their scope is unknown. Readiness 4.1 and 4.2 are merged; any later 4.x is
likewise not described here.

### Web inbox spec

`docs/superpowers/plans/2026-11-15-web-inbox.md` leaves one follow-up: remove
`tui/serve.py` and the `textual-serve` dependency, which `meute web` no longer
uses (the files are still in `tui/`).

### Housekeeping

- Dependency Dashboard (issue #31): Renovate manages `actions/checkout` and the
  `tui/` Python dependencies.
- `tasks/*.md` are task templates; none holds an open-items list.
