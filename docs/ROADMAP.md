# Roadmap

What to build next, in order: [FEATURE-ROADMAP.md](FEATURE-ROADMAP.md). This file is the status of what exists.

Status of Meute as of `main` at `be54589`.
There are no tagged releases; see [CHANGELOG.md](../CHANGELOG.md) for what is
done and when. Every item below names its source.

## Done

Everything in [CHANGELOG.md](../CHANGELOG.md), in particular:

- Runner, quota gates, timers, manifest and policy (PRP-001 phase 1, accepted).
- Triage inbox: terminal (`meute tui`) and web page with Run tab (PRP-003
  screen 1, built 2026-09-06 and merged 2026-09-07 in #19; web page #32).
- Container execution path, PRP-004 phases 1, 2a and 2b, with the Claude token
  secret (#23, #27, #28, #29). Merged. It needs an Atelier-built pinned image
  and, for proxied runs, an egress proxy and a Claude token secret. None is in
  this repository and none was present on the maintainer's host when checked
  on 2026-12-18, so it is unverified end to end; see
  [README, Container runtime and run
  flags](../README.md#container-runtime-and-run-flags). Use `runtime: host`,
  the default.
- Resilience plan items P0 to P2 (#33 to #62).
- Evidence export, readiness validation (4.1, 4.2), durable decision receipts
  (3.1a, 3.1b), run selections (3.2) (#66 to #79).
- Early GitHub triage and `meute scan` (#80 to #86), and the managed read
  surface for a disposable Fleet listener (#72).
- Managed host runs with a scoped API, verified stop receipts, reconciliation,
  recovery and failed-unit retirement landed in [Meute PR #94](https://github.com/bearyjd/meute/pull/94),
  with the launch and recovery hardening in #96 and the concurrent-start,
  systemd 254 and failed-unit fixes in #102.
- Web project selector over the pinned GitHub account's repositories (#98);
  `meute budget show|set` and the managed API `budget` scope (#99, #100); a
  systemd user unit template for `meute web` (#101); `tui/serve.py` and the
  `textual-serve` dependency removed (#103).
- Scan and triage follow-ups of issue #90: A, B and E (#104), C (#106), D
  (#91). `meute health` reads a scan that never succeeded under a private
  `HOME` correctly (#108, closes issue #92).
- `codex` gets its prompt on stdin, not in argv (#110, the codex half of issue #51, now closed).
- The codex adapter sets the 24-hour hold only for an exact usage-limit
  message, counts turns and keeps the failure detail (#105).
- `meute pressure`, the zero-spend reader for PRP-002 section 0 (#114);
  `policy.week_reset`, a configurable budget week (#115); tests no longer
  depend on `USER` or a real `claude` (#113).
- PRP-004 phases 4 and 5 on host repos, both off by default and stub-tested
  only: the `review:` key and the `state/stages` row (#111), the verdict
  parser (#107), the stage plumbing (#122), the review, resolve and review-2
  dispatch (#123), `lib/publish.sh` (#109) wired into a host-only publish
  stage (#124), and a read-only results surface (#125). Details under
  PRP-004 below.
- `meute doctor --pilot` (#130): a read-only checklist before the first
  managed pilot. It starts nothing, and it must be run from the checkout the
  timers use.
- Web Run tab shows a read-only budget line, and `meute budget set` creates
  `repos.local.yaml` when it is missing (#118). `meute health` names a claude
  401 and the re-auth command (#119). `meute promote` copies the finding body
  into the ticket notes (#120). README checks for the stdin route and the
  container wording (#117, #129).

## Open hardening and status

PRP-004 phases 4 and 5 are built on host repos (see Done and the PRP-004
section below); phases 3, 6 and 7, demotion and stages on container repos are
not. Hardening fixes for the verdict
parser, the publish timeouts and the review ticket id are open as #126, #127
and #128. Everything stays off by
default, fails closed and never merges anything by itself.

Managed runs have merged. The
[listener restart test](MANAGED-RUN-OPERATIONS.md#tested-listener-restart)
showed that a stop request sent while the ledger still showed **Running** is
accepted (HTTP 202) without proof of termination: the workload was already
dead, and recovery later marked the run `unconfirmed`. It is not a verified
stop. A
[joint check on Paseo 0.19.1](MANAGED-RUN-OPERATIONS.md#tested-paseo-versions)
exercised both start and stop. Before enrolling the live fleet, check the
provider account available to the systemd service, choose the scopes shared by
clients on the existing daemon, and start with a single daily slot. See
[Managed run operations](MANAGED-RUN-OPERATIONS.md) for the backup, upgrade and
rollback procedure.

## Planned, open and recently closed

### Scan and triage follow-ups, issue #90

Issue #90 is still open. A fix has merged for each of items A, B, C, D and E:
A, B and E in #104 (queue left in place when `notify` is turned off, tokens
that cannot list organisations, attempts at the deadline), C in #106 (unpinned
triage holds the token gh used at start), D in #91 (cookie removed). Earlier
attempts failed adversarial review and are reference only (branch
`fix/scan-followups-87`).

Not done, or not confirmed:

- Item C is partial. Unpinned triage collects from github.com only. The issue
  asks that a `gh` whose default host is an Enterprise one is not forced to
  github.com, and #106 does not meet that; `gh_community.py` is not covered
  either. Pin `account:` on the `triage:` entry where that matters.
- The issue's per-item checklists (the requirements each new fix had to meet,
  and the list from the failed second attempt) have not been checked off line
  by line against #104 and #106. Do that before closing the issue.
- A per-item "detail" notification mode (removed from #86), only if counts
  prove insufficient.

### Issue #51: claude prompt on stdin

Issue #51 was closed on 2026-12-17. The claude half merged in #85 and the
codex half in #110 (both engines now get the prompt on stdin, on the host and
in a container). Not verified, and not recorded anywhere in the repository: a
run in the pinned image with a real token, and the `distrobox-host-exec podman`
route. The README section "Checking the stdin route" has the two steps (a
credential-free wrapper check, then one real run).

### PRP-004, status by phase

Source: `docs/prp/PRP-004-container-review-publish.md` section 6 and section 8
(open items). Phases 1, 2a and 2b are merged (container, unverified end to
end), and so are the phase 4 dispatch and the phase 5 publish wiring (host
repos, stub-tested only); the rest is not.

- Phase 3: Codex observed (an observation week). The week has not happened; it
  needs the credentials fixed and either a Codex quota probe or an explicitly
  stubbed reading under a self-budget cap (PRP-004 section 8).
- Phase 4: review stage (and demotion). Built, stub-tested only: the opt-in
  `review:` key and the `state/stages` row (#111), the stage plumbing (a sixth
  `reviewed_head` column, `stage=` in the log), and the dispatch slice: the
  runner now runs `review`, `resolve` and `review-2` on a host repo with the
  merged verdict parser (#107), the other engine reviewing, a verdict that
  needs cited test evidence, and a review-2 that settles the first review. A repo
  may opt into a second round (`resolve_rounds: 2`: `resolve-2`, `review-3`). `approve` ends in
  `done` when `push:` is off, or to the publish stage when it is on (phase 5).
  Not exercised against a live fleet, real engines or a real remote. Not
  built: stages on `runtime: container` repos (aborted), and demotion. See
  PRP-004 Phase 4 for the deliberate deviations from the PRP.
- Phase 5: publish, don't merge. `lib/publish.sh` (#109) is now called by the
  runner's `publish` stage (host repos with `review: true` and `push: true`, default off): the
  reviewed head is asserted, the branch pushed create-only to the manifest's
  `repo:`, a DRAFT PR opened, one checks snapshot recorded in `state/prs`;
  `meute prs`/`status`/`branches --prune` read it. Tested with stub git and gh
  and a local bare repo only. NOT exercised against real GitHub, a real token,
  real engines or a live fleet; the publish token's real scope is untested (the
  PRP says the first publish is the test). Not built: publishing from
  `runtime: container` repos, a scheduled checks refresh, demotion.
- Results surface (read-only; fixture-tested only): `meute results --json` and
  the managed API `GET results` (capability `results` on `GET session`; #125) report
  each ticket's stage, review verdict, reviewed head, branch, draft PR and last
  checks snapshot from `state/stages`, `state/prs` and `state/log`. It adds no
  writes and no network calls. Not exercised against a live fleet, real engines
  or a real remote; the plugin does not consume it yet.
- Phase 6: GitHub MCP in the review stage. Not started.
- Phase 7: spec and critique on Fable. Not started.
- Codex host measurement (#116, 2026-12-20). With codex-cli 0.179.0,
  a sandboxed shell could write in the directory selected by `--cd` and
  could not write in the sibling launch directory. See PRP-004 §8 for
  the setup and limits. The observation week remains open.
- Other open items in section 8 include detecting revoked credentials,
  testing OAuth credential rotation and checking the exit status of
  `gh pr checks` on a PR with zero checks.

### PRP-002 and PRP-003

- PRP-002 (cheap-tier execution via OmniRoute): proposed, gated on a
  measurement, not built (`docs/prp/PRP-002-omniroute-executor.md`). The
  reader for that measurement exists: `meute pressure` ([docs/PRESSURE.md](PRESSURE.md)).
  It waits on enough steady weeks and on the owner setting thresholds.
- PRP-003: screen 1 built; the remaining screens are blocked on PRP-002
  (`docs/prp/PRP-003-triage-tui.md`).

### Milestone 3 run control

3.2 (run selections) is merged (#79). The later run-control steps (3.3, 3.4)
have two local branches, both kept, neither deleted:

- The prototype host-stop branch is obsolete: it was ported to main through #94
  and #96 (managed runs).
- The 3.4 run-stop branch is superseded for host runs but not for container
  runs. Main's managed runs refuse a selection whose runtime is not `host`, so
  stopping a container run has no equivalent on main yet.

Readiness 4.1 and 4.2 are merged; any later 4.x is not described here.

### Housekeeping

- Dependency Dashboard (issue #31): Renovate manages `actions/checkout` and the
  `tui/` Python dependencies.
- `tasks/*.md` are task templates; none holds an open-items list.
