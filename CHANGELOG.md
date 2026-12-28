# Changelog

All notable changes to Meute, in the style of [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

**There are no tagged releases and no GitHub releases.** Dated milestones group
changes merged to `main`. Dates are the PR merge date (UTC). `#N` is
a pull request on `bearyjd/meute`. Entries say what changes for the operator;
where a PR description did not say, the entry stays at what the title says.

Roadmap and open work: [docs/ROADMAP.md](docs/ROADMAP.md).

## [Unreleased]

### Fixed
- A Codex review no longer has to block work because its sandbox refuses sockets, which made a full test run fail there whatever the branch held. `setup.test` (new, optional) names the repo's test command: the runner runs it on the reviewed commit before each review, outside that sandbox, and gives the reviewer the exit status and the end of the output. That runs the branch's code as you; it is off unless you set it. The review prompt, which contradicted itself on this, now says that a test only the sandbox stops is neither a finding nor a reason to withhold approval, unless the change touches what it covers and nothing else shows that it works.
- A claude run that writes code is told how to delete files inside its checkout, and may (`git rm`, `git clean -fd --`). Before, its prompt listed no such command and said that nothing else would run: a report that a test run left was committed, the reviewer asked for its removal, the resolver took that to be forbidden, and the ticket ended Blocked. More test-report directories are never committed (`.vitest/`, `.stryker-tmp/`, `.hypothesis/`, `test-results/`, `playwright-report/`).
- `{tmp}` in `setup.env` has a short path (`~/.cache/meute/<pid>`, or under `MEUTE_TESTS_TMPDIR`), so tests can open Unix sockets there. Not in a Codex review, whose sandbox refuses them.

### Added
- `resolve_rounds: 2` on a `repos:` entry (default 1, unchanged; higher is refused): when the second review still asks for changes, the builder gets one more resolve (`resolve-2`) and the other engine one last review (`review-3`) before the ticket ends Blocked. Costs one more run of each engine, under the usual gates. `meute results` and `roadmap status` keep their stage names and mark the round (`round: 2`; "second resolve round"). An older Meute does not know the two stages and builds no queue while a row names one. Tested with stub engines only.
- `meute roadmap deliver R-1 --pr N --later`: notes the request and leaves the GitHub check to the roadmap driver, so a caller with no GitHub login (the Paseo plugin) can ask. `status --json` gives each item a `delivery` (`waiting` or `refused`, with why), or null. No answer from GitHub is tried again at the next pass; a change of the item's state drops the request. Tested with a stub `gh` only.
- `meute roadmap deliver R-1 --pr N`: marks an item delivered by a merged pull request that Meute cannot match to it, because the work was changed before the merge or merged in another pull request. Before, `skip` was the only way out, so the roadmap said that delivered work was left out, and its draft branch kept a place under `tier3_max_in_flight`. GitHub must say that the pull request is merged into the item's base branch; the local draft branch is deleted if it is still at the commit Meute recorded. `status --json` lists `deliver` in `actions` of blocked, merge and skipped items. Tested with a stub `gh` only.
- `setup:` on a `repos:` entry: one command (`npm ci`, a venv) the runner runs in the fresh checkout before an engine, so that builds, reviews and resolves can run the tests of a repo with dependencies; `env` and `path` tell the tests where things are. It runs on the base commit only, never on an engine's branch, is not sandboxed, and stops the run if it leaves files git would commit or changes the repo's git config or hooks. Off unless you set it.
- `meute roadmap`: an ordered list of items that Meute delivers one after another through the existing tier-3 pipeline (build, review by the other engine, resolve, second review, draft PR), going on when a human has merged. Items come from `plan` (a read-only run over the repo's own roadmap), `discover` (a read-only run that researches comparable products and proposes new features), `import` (`- [ ]` lines) or `add`; each needs approval, and a changed item needs it again. `start`, `pause`, `stop`, `approve`, `retry`, `skip`, `restore` and `edit` only write `state/roadmap.json` and take `--json`, so another program can control it; `install` writes `meute-roadmap.{service,timer}`, which does the work. Every step is an unforced fire, so hold, ceiling, quota floor, load and tier-3 cap apply. New tasks `roadmap-plan`, `roadmap-features` and `roadmap-build`; the daily and weekly timers never pick them. Codex gets live web search on a tier that grants `WebSearch`. Tested with stub engines, a stub `gh` and a local remote only.
- [docs/FEATURE-ROADMAP.md](docs/FEATURE-ROADMAP.md), what to build next, and [docs/COMPETITIVE-LANDSCAPE.md](docs/COMPETITIVE-LANDSCAPE.md), the research behind it.
- A repo picker: `meute repos`, a **Repos** tab in `meute web`, and `GET`/`POST /api/v1/managed/repos` with `POST /api/v1/managed/review` for the Paseo plugin. It shows what is in scope, how often each repo gets a run and what limits that, switches repos on and off, adds new ones, and fits the scope to a pace. New manifest keys: `enabled: false` rests a repo; `clone:` lets meute keep its own checkout of a GitHub repo. New managed token scope `repos`.
- `meute init` creates a private starter manifest with optional guided setup, one weekly host review, limits and a systemd calendar. It never arms timers or overwrites an existing manifest.
- `meute doctor --pilot` shows anonymous scope combinations and warns when no single Paseo credential can read, start and stop.
- Optional `policy.weekly_codex_runs` limits Codex launch attempts independently of the fleet budget. Set it with `meute budget set --weekly-codex-runs N`. The Run tab, `meute budget show` and `meute status` display usage. Queue rotation can continue with Claude when Codex reaches the limit.
- `meute doctor --pilot [--browser FILE --paseo FILE] [--maintenance-ack]`: a read-only checklist for the first managed pilot. It starts nothing and prints no token, and is recognised anywhere in the arguments. Each step is `ok`, `warn`, `TODO` (not installed yet) or `FAIL` (wrong or unconfirmed); exit 0 only when none is `FAIL` or `TODO`. It checks the managed interpreter's modules (`dbus`, `gi`, `yaml`), the systemd version, the writes flag, that the two credential files are private and share no token (warning when the plugin credential holds a scope beyond `read,start,stop`), that the recovery timer is active and runs `managed-run recover`, that one slot is managed with an active timer (none is a TODO, both a warning), that the units name a `<checkout>/bin/meute` it can read and belong to the checkout it runs from (anything else is a FAIL), and that the ledger has no active or held run and no pending cleanup among the live runs and the 200 newest others. The provider login is deliberately not probed, and the install command is printed only with `--maintenance-ack` when nothing but TODO steps remain. Tests stub every probe; run against the real user manager only by hand.
- `meute results [--json] [--limit N]` and the managed API route `GET /api/v1/managed/results` (read scope): a read-only, bounded, sanitized view of where each tier-3 ticket stands (phase, stage, review verdict, reviewed head, branch, draft PR url, last checks snapshot `none|pending|pass|fail`), built from `state/stages`, `state/prs` and `state/log` with no `gh`, git or model call. `GET session` gains `capabilities: ["results"]` so a client can detect it; every existing route, CLI output and `api_version` 1 are unchanged. Documented in `docs/managed-api.md`; fixtures and contract tests in `tests/fixtures/results/` and `tests/test_results.py`. Stub/fixture-tested only; not exercised against a live fleet, real engines or a real remote.
- PRP-004 phase 5 wiring, stub-tested only: the `publish` stage. After a review approve on a repo with `push: true` (default false) the ticket moves to `publish` at the reviewed commit instead of `done`; the next fire asserts the branch tip is still that commit, freezes it in a scratch repo and calls `lib/publish.sh`: create-only push to the manifest's `repo:` (never `git remote`), a DRAFT PR, one checks snapshot, a `state/prs` row, `stage=publish` and `pr=` in `state/log`, a *Checks* section in the report; the ticket then ends `done`. The token comes from a 0600 file (`MEUTE_PUBLISH_TOKEN_FILE`, default `~/.config/meute/publish-token`), is exported as `GH_TOKEN` into the one publish subshell only, is scrubbed from everything logged, and never falls back to your own `gh` login (no file: the entry is logged and retried). A moved branch, `push: false`, a bad branch name or a repo not written owner/name end `done`, Blocked, with nothing pushed. `auto_merge: true` stays rejected; nothing merges. New `meute prs [--refresh]`, a draft-PR count in `meute status`, and `meute branches --prune` now also deletes a local branch whose recorded PR is merged (read-only `gh`). Existing CLI and JSON output is unchanged. Not run against real GitHub, a real engine or a live fleet.
- PRP-004 phase 4 dispatch, stub-tested only: the runner runs the `review`, `resolve` and `review-2` stages of a tier-3 ticket whose repo has `review: true` (host runtime). The reviewer is always the other engine (no fallback; `--engine` cannot retarget a stage), judged by the strict `report.py verdict` parser. Stricter than the PRP, on purpose: the reviewer is told to try to break the change and run the repo's tests, a verdict without a cited test run (`report.py evidence`, a `## Test evidence` section) is Blocked, and review-2 runs in fresh context (it never sees the first review). `approve` ends the ticket in `done`; `changes` goes to resolve then review-2; reject, no verdict, no evidence, a failed review or preflight, and a moved or missing branch end `done` with a Blocked report and no PR. A review engine below the quota floor or a 429 leaves the ticket waiting (a 429 sets the 24 h hold). `done` fires `mark-delivered`. New `tasks/resolve.md`; `tier3-review` gains the verify allow-list. At this commit nothing pushed or opened a PR (the publish stage followed in #124, above). Stages on `runtime: container` repos and demotion are not built. Not run against a live fleet, a real engine or a real remote.
- The web Run tab shows a read-only budget line: weekly ceiling, spent, left, reset day and an override note, labelled "own estimate, not an invoice"; after a run that stopped on the weekly ceiling it reads "weekly budget spent, resets DAY". It is backed by `GET /api/budget` (page token required, cached for a few seconds, never logged); there is no browser control or write route for the budget. The run status gains `stopped_code` (`weekly-budget` for the self-budget stop, else null).
- `meute budget set` creates `repos.local.yaml` (a private copy of `repos.yaml` with the ceiling set) when it does not exist, instead of refusing; an existing one is edited as before and backed up as `.bak`. `--json` output gains `created`. `repos.yaml` is still never written.
- `meute health` (and its alert text) names a claude authentication failure: when a `status=error` row of the last 3 days carries `detail=api 401:`, one line per runtime says the engine, the runtime and the re-auth command (`claude auth login` on the host, `just auth-login claude` in Atelier for a container), with no repository name. A later `status=ok` row of the same engine and runtime clears it. Claude only; codex has no line. Exit codes and other alerts are unchanged.
- README: a credential-free check that a prompt of about 70 KB passes through the podman route the runner uses (`MEUTE_PODMAN`, `distrobox-host-exec podman` or `podman`) unchanged, printing a byte count and hash to compare; it prints `wrapper passthrough ok`, which proves the wrapper and not the engine. Also the second step (one real container run quoting a canary last line) and a test that runs the documented command against stand-in wrappers (refs #51; docs and test only; #51 has since been closed).
- `lib/publish.sh` (PRP-004 phase 5, #109; inert when added; the publish stage calls it since #124): pushes a finished branch to its own repo and opens a DRAFT PR, then records a `state/prs` row. Create-only push from a scratch repo with every caller `GIT_*` variable dropped, `gh` pinned to github.com, the PR read back (repo, draft, branch, base, commit, url) both before and after the one checks snapshot so the recorded snapshot belongs to the recorded commit, one publish at a time per ledger, and no row on any failure. Never merges. Also makes `_kv_set_row` fail instead of installing a partial ledger. Not exercised against real GitHub.
- `meute web --gh-account LOGIN`: a project selector in the Run tab that lists that
  account's repositories (own and organisation, no forks or archived) and stages the
  local checkout of a ticked one. A repository with no checkout in the last plan scan
  is listed but cannot be staged; the server re-checks the checkout's origin on enqueue (#98).
- Stage plumbing (PRP-004 phase 4): the `state/stages` row gains a sixth column, `reviewed_head` (the build's HEAD SHA, written and read back), so publish can assert the branch is still the reviewed commit. A five-column row from an earlier build holds only its own ticket (no stage entry, no fresh build; validate warns; a `done` row is harmless); the rest of the fleet builds as before. Delete the row or append the SHA. `state/log`'s `stage=` now names `review`, `resolve` or `publish` on the line that aborts a stage entry. The stages are dispatched since #123 and #124; stub-tested only.
- Opt-in `review: true` on a `repos:` entry (PRP-004 phase 4, #111): a tier-3 build that committed leaves one `state/stages` row (`review`, branch, base, build report, engine) and its ticket stays queued; the review stages consume the row since #123 (see the dispatch entry above; the runner still aborts a stage entry on a `runtime: container` repo, and `meute doctor` warns about stranded rows), and without the key nothing changes. The write needs a specced-ticket task on a tier that writes code, and the row is read back before it counts. If the handoff cannot be made (the branch is not the commit, the row did not land), the entry logs an error with `review-row-skipped:` or `review-row-failed:` and keeps its ticket instead of retiring it. `meute promote`'s mark-delivered moves a retired machine ticket's row to `done`. Validation of an opted-in repo requires `tiers.tier3-review`, no same-named `community:` entry and ticket ids free of control characters and backslashes.
- `policy.week_reset` (#115; e.g. `"mon 15:00 America/New_York"`): the budget week resets at that wall-clock moment in that zone instead of the ISO week's Monday 00:00. One definition (`lib/week.py`, `lib/week.sh`) feeds the log stamp, `meute status`, `meute budget show` (now prints `window started` / `resets`, and `window_start` / `resets_at` / `week_reset` in `--json`), the runs count and the gates. Absent, nothing changes. Rows keep the label they were written with; see the README.
- `meute pressure [--json]` (#114): the reading PRP-002 section 0 gates the cheap-tier build on.
  Read-only and free (no model or API call). Per ISO week it counts undecided findings of
  every task (one population for numerator and denominator) and skipped fires by reason:
  quota gate (`quota-floor`, `quota-unknown`), meute's own weekly ceiling, host load/disk,
  other. Weeks with few fires are marked partial. It prints a verdict only when the owner
  has set every threshold (flags or the committed `pressure.conf`), with the rule applied;
  otherwise counts only. See `docs/PRESSURE.md`.
- `contrib/systemd/meute-web.service`: a user unit template that keeps `meute web` running on loopback, with install steps in its header and a README note (#101).
- Managed API: a separate `budget` scope (#100). `GET /api/v1/managed/budget` (`read`) shows the
  ceiling, any override and the week's spend; `POST` (`budget`) sets it through
  `meute budget set`, as `paseo:<operator>`, with optional compare-and-set.
- `meute budget show|set` (#99): read and change the permanent weekly ceiling
  (`--weekly-cost USD` or `--weekly-runs N`) in `repos.local.yaml` with a
  one-line, comment-preserving edit, a `.bak`, an optional `--expect`
  compare-and-set, and a row in `state/budget-changes.log`. It refuses the
  tracked `repos.yaml`. `policy set --for` stays the expiring override.

### Changed
- `meute results` shows each finished ticket’s outcome, the abbreviated head and branch, and a reminder that draft PR checks are snapshots. Use `meute prs --refresh` to request an update. JSON and managed API output are unchanged.
- `meute promote` copies the finding's body into the ticket's notes (up to the first `## ` line; cleaned of control and invisible format characters, credentials redacted, every line quoted with `> `, body capped at 4000 characters with a truncation marker, title and location capped too, `-t` cleaned the same way, `Finding N` when a title cleans to nothing) instead of pointing at the report, and promoting an already-promoted finding names its ticket and writes nothing. No model call. Existing tickets are unchanged.
- `codex` receives its prompt on stdin instead of as an argument, on the host and in a container (#110, refs #51).
- The test suites no longer depend on `USER` or on a real `claude` on the host (#113).

### Removed
- `tui/serve.py` and the `textual-serve` dependency (and the packages only it needed) from `tui/pyproject.toml` and `tui/uv.lock`; `meute web` has used the stdlib server since the web inbox landed (#103).

### Fixed
- A Codex review can run tests that need a temp directory: it may write to one of its own, and still to nothing else. Before, such a test failed in every review and the ticket ended blocked. A finding must now be something the author can fix on the branch.
- The second review of a tier-3 ticket sees the first review's findings and the builder's answers, and settles them, instead of starting fresh and sometimes asking for the opposite. It still judges the diff first, and a real defect still blocks.
- `meute doctor --help` now explains both checks, including which checkout and credential files to use for the managed pilot. Pilot options without `--pilot` and unknown arguments now exit 2 instead of silently running the deployability check. Plain `meute doctor` is unchanged.
- `meute doctor --pilot`: a unit with more than one `ExecStart` entry, or text around its path that cannot be read, is a FAIL ("cannot tell which checkout") instead of matching on the first entry; a mistyped `--pil` or `--pilo` is a usage error (exit 2) instead of running the legacy `doctor`; the "no ledger yet" line says it is about this checkout's `state/`.
- `meute doctor` finishes its checklist after a failed provider sign-in check.
  Claude failure counts as an error and optional Codex failure as a warning (#135).
- `meute scan`: a scan that began with `notify` on and finds it off when it ends now drops
  the queued counts, but only after it has verified that the queue belongs to the account
  it scanned with (a scan that fails before that check, or reads a manifest that is still
  changing, leaves the queue for the next scan);
  a token that cannot list organisations no longer advances the listing cutoff; a
  repository counts as attempted only when a call naming it was started (#90 items A, B, E, #104).
- `meute scan` respects the last visible exclusion of filtered, archived or
  disabled repositories when a stale listing would announce backlog (#90 B).
- Unpinned triage holds the token `gh` used at start, so a later `gh auth switch` does not
  change it mid-run; unpinned triage collects from github.com only, so it does not follow
  a `gh` whose default host is an Enterprise one (#90 item C, #106).
- `meute health` no longer reads healthy for a scan that never succeeded when HOME is private or replaced: `install-timers` now records the arm time in `state/timers-armed`, and when the timer unit files are out of reach health counts from that time, reporting "the repository scan has not succeeded for Nh" once the threshold has passed. With no recorded arm time it reports "the repository scan has never succeeded" at once (#108, issue #92).
- Codex adapter (#105): the log row now carries the codex failure's own message (it read only the final-message file), `TURNS` counts `turn.completed` events, and a usage-limit failure sets the 24-hour fleet hold (`state/hold`) as claude's 429 does. The hold is deliberately exact: the WHOLE failure message (every message field of the last failure event) must be `You've hit your usage limit` (with or without its full stop) or `usage_limit_reached`; a message that merely begins with that text, "exceeded retry limit ... 429", "HTTP 429", 401, 5xx and stderr never hold. Codex's longer real wording (it appends a plan/reset-time sentence) is therefore a missed hold, logged as a plain error, until a live failure is captured. A run that wrote a final message but exited nonzero is an error whose detail is `engine exited N: <the stream's error message, else the last stderr line>`.
- `lib/redact.py` (#105) also redacts JWTs and `Bearer <token>` values (20+ token characters with a digit; prose such as "bearer authentication" is untouched), since codex CLI diagnostics are stored in the log row detail. This filter is shared by reports and claude's detail.
- Managed API: `start` while another managed run is `launching` or `running` is refused
  with `409 run-active` instead of being accepted and ending `finished` with exit 11 on the
  runner lock. A replayed request key still returns its stored receipt, and a dead run that
  still reads `running` is settled by one recovery pass first. `fleet-held` keeps its
  meaning (a stopping or unreconciled `unconfirmed` run) (#102).
- Managed runs need systemd 254 or newer (`systemd-run --expand-environment`). `start` and
  `scheduled` now refuse with "systemd too old for managed runs" and the version found
  (HTTP `503 systemd-too-old`), `meute doctor` reports it, and the runbook states the minimum (#102).
- Managed runs: the `failed` systemd unit of a run that finished with a non-zero exit, and of
  an `unconfirmed` run once reconciled, is retired like a stopped run's. Earlier runs are not
  retired retroactively (#102).
- Staged manual runs dispatch the approved manifest, policy, queue entry and
  prompt from a private snapshot (#96).
- An initialized but missing run ledger blocks managed and legacy starts.
  Browser drain starts surface an active managed hold before launching (#96).
- Recovery supervision starts before a managed launch claim commits. A retry
  can reuse the claim without submitting the workload twice (#96).
- New launches get unique systemd service identities across checkouts. Earlier
  runs keep their original service names through an upgrade (#96).

### Docs
- ROADMAP brought up to `main` at #130: the PRP-004 phase 4 dispatch and phase 5 publish wiring are shown as merged (host repos, stub-tested only), #51 as closed, and the work merged since #111 is listed. README and PRP-004 no longer say write tiers never push or that publishing runs in a container.
- Added the [managed-run operations runbook](docs/MANAGED-RUN-OPERATIONS.md), including
  provider account selection, shared-daemon scopes and tested listener recovery
  after a systemd user-manager restart. Joint browser and Paseo verification
  also passed on 0.19.1.

## Milestone 8: managed host runs (2026-12-08)

### Added
- Managed manual starts from staged selections and optional managed daily and
  weekly timers. Lifecycle controls use a private Paseo Unix socket
  (`<MEUTE_ROOT>/state/managed-api/meute.sock`) or a scoped loopback browser
  credential. The API has a version, bounded run history, stable refusal codes,
  and separate read, start, stop and reconcile scopes. Use
  `meute managed-token create|check` to manage credentials. (#94)
- Verified stop receipts, cancellation before admission, holds for unconfirmed
  stops, reconciliation, periodic recovery, scratch cleanup and failed-unit
  retirement. Requests replay by key and reject a key reused for a different
  target. A dead run can still appear **Running** until recovery completes
  after a user-manager restart. (#94)

## Milestone 7: scan, GitHub triage, hardening (2026-11-29 .. 2026-12-06)

### Added
- `meute scan`: a deterministic, model-free scanner for open issues and PRs from
  other people across every repository the token can see. Ledger in
  `state/scan.json`; `--new`, `--json`, `--notify`; `scan:` manifest section,
  scan timer under `install-timers`, health and doctor checks;
  `scan.own_logins` treats your other accounts as "us" (#86).
- Early GitHub triage: an opt-in `triage:` manifest entry puts one account-wide
  `gh-triage` run at the head of the daily queue and files the issues and PRs
  that need a human as findings. The runner collects the data with fixed
  read-only `gh` calls (`lib/gh_triage.py`) and the model only reads it (#80).
- `account: <login>` on the `triage:` entry pins which GitHub account is read,
  using that account's token for the collector's own calls only (#84).
- `meute select stage|show|cancel`: immutable run selections under
  `state/run-selections/`. Staging starts nothing and is refused unless
  `state/fleet-writes.enabled` passes (#79).

### Changed
- The community stages no longer run `gh` themselves: no stock tier or task has
  a `gh` allow rule; the runner collects GitHub data and the model reads it (#81).
- `meute web` GET routes now require the access token; the front page and static
  assets and the Fleet listener are unchanged (#89).
- `meute web` no longer sets or accepts a session cookie. The page keeps the
  token in the tab's `sessionStorage` and sends it as a header, so a new tab
  needs the startup link again (#91, item D of issue #90).
- `claude` receives its prompt on stdin instead of as an argument, so it is not
  readable from `/proc/<pid>/cmdline` (#85, refs #51).

### Security
- Stock allow lists no longer name `git status`, `diff`, `log` or `show`, because
  an allow rule for those also approves `--output` to any path (#82).
- `meute scan` disables core dumps before it holds a token (#86).

### Fixed
- An absolute `etiquette:` path reached the engine as "no etiquette file"; all
  of `state/` is now gitignored except its tracked placeholder; a flaky week
  test; the triage footer (#83).
- `meute scan`: a ledger whose `seq` is below an item revision is refused on
  load; command tests pass with a space in `TMPDIR` (#88).

### Internal
- Milestone delivery playbook runbook, `docs/MILESTONE-PLAYBOOK.md` (#76).

## Milestone 6: evidence, readiness and the Fleet surface (2026-11-23 .. 2026-11-28)

### Added
- `audit-intent`: an opt-in, read-only weekly task comparing documented and
  planned features with entry points, configuration, tests and recorded
  evidence at a pinned revision; off by default in `meute discover` and portfolio
  planning (#63). Optional pinned claim list (`--audit-claims`) with stable claim
  IDs (#67).
- `meute evidence export`: bounded, versioned local snapshot built from an
  operator-issued task binding, a native report and a completed runner log (#66),
  with native run provenance (`--record-evidence`, `--product-task`) for one
  explicitly selected read-only run (#68).
- `meute readiness validate RECORD --owner-policy POLICY`: read-only check that
  a readiness record, the operator policy, the enrolled checkout and the exact
  branch ref agree (#71), extended in 4.2 to evaluate findings and evidence and
  return structured per-check status; exit codes stay 0/1/2, output JSON
  (#73, follow-up #74).
- Durable decision receipts for `meute resolve -f` and `meute dismiss -f`
  (`--request-key`, `--expected-revision`, `--operator`): revision-checked,
  idempotent under lost replies. Without `--request-key` the legacy commands are
  unchanged (#75, roadmap 3.1a).
- Web inbox Resolve and Dismiss are durable: `POST /api/act` requires
  `request_key` and `expected_revision` and returns 409 on a stale revision or
  a conflicting key (#78, roadmap 3.1b; supersedes #77).
- Opt-in managed Fleet read surface: a disposable loopback launcher
  (`meute web --fleet-finding REPO/REPORT#N`, as it stands on `main`) that serves the controller status
  and one configured finding read-only (#72).

### Changed
- Staged Fleet Run actions use a strict staged source across daily and weekly
  slots and stay out of the configured-repo queue (#64).
- The `doc-regen` README catalogue entry now says it corrects source-backed
  factual errors and preserves authored prose (#70).

### Security
- Fleet bootstrap credentials stay out of request logs: only recognised method,
  route and status are logged (#65).

### Fixed
- Browser smoke-test failures now report backend, exit status, missing
  readiness beacons and client error count, without request URLs or raw browser
  output (#69).
- Readiness 4.2 follow-up: README wording, blob bytes, list-item table rows (#74).

## Milestone 5: resilience and operations (2026-11-09 .. 2026-11-20)

A run of fixes and additions from the resilience plan (items named P0.x, P1.x,
P2.x in the PR descriptions), plus the real web page.

### Added
- `meute web` serves a real HTML page (stdlib `http.server`, no new
  dependencies) with Findings, Drafts and Reports tabs and a Run tab (Plan, tick,
  Enqueue, Start, live progress, Stop) instead of the Textual app in a browser;
  `meute tui` is unchanged (#32). The Run tab drives `meute drain` (#58); the web
  plan scan is a background job, no more 502 on slow portfolios (#59).
- `meute drain <daily|weekly>`: run a slot unforced, fire after fire, until a
  rotation is done or a fire declines (#55); `run.sh` gains `--wait-lock`,
  `--source plan|staged|manifest` and `--once` (#52).
- `meute health` with an alert hook (`policy.alert_cmd`), an hourly health timer
  and `OnFailure` alert units (#62).
- Host-health gate: runs skip on high load per CPU or low free disk
  (`policy.max_load_per_cpu`, `policy.min_free_mb`; `--ignore-load` for forced
  runs) (#57).
- `meute policy set|show|clear`: quota and budget overrides that expire (#47).
- `--strict-exit` / `MEUTE_STRICT_EXIT=1`: `run.sh` exit status names the
  outcome (#39).
- Finding fingerprints and inherited decisions, so a repeat audit does not raise
  a dismissed item again (#46); `meute findings verify|claim`, `superseded`
  state and `--json` (#54).
- Quota snapshot age in the subscription gate and in `meute status` (#53).
- Safe and targeted `plan --enqueue` (`--append`, `--replace`) and a plan
  identity cache (#50).
- Scope containment: `meute drain` and web-run items run in a named transient
  user scope (#60).
- Startup sweep of stale worktrees, scratch branches and temp dirs (#61).
- Real-browser smoke test via ready/error beacons (#49).

### Changed
- `meute web` hands out the token by startup link and cookie rather than
  embedding it in any `GET /`; requests have a socket timeout and a thread cap
  (#45; the cookie was removed again in #91).
- `meute findings` and `meute status` run in one process instead of spawning
  per report (#34).
- Unknown keys under `policy:` produce a warning in `run.sh --validate` and
  `meute doctor` (#56).

### Security
- `umask 077` for `run.sh`, `meute` and the web server; redaction; a doctor
  check for credentials embedded in a git remote (#48).

### Fixed
- Engine and quota probes no longer inherit the run lock (#33).
- A write to the manifest is atomic (#36).
- Every exit writes exactly one `state/log` line with a reason code (#37).
- The status-line capture cleans its temp file (#38).
- Run-scoped temp dir under `state/`, cleaned on every exit (#40).
- Quota probes are time-bounded; generated units carry Nice/IO/CPU/Timeout
  settings (#41).
- An invalid staged plan is quarantined instead of stopping the fleet (#42).
- Read-modify-write of `state/` key-value files is locked (#44).

### Internal
- CI runs the shell and unit suites on push and PR (#35).
- `actions/checkout` to v7 (#43). Renovate configured (#26, merged 2026-11-09).

## Milestone 4: container review and publish, PRP-004 phases 1 to 2 (2026-09-22 .. 2026-09-30)

PRP-004 Phases 3 to 7 (Codex observation, review stage, publish, GitHub MCP,
Fable spec stage) were not built; see the roadmap.

### Added
- PRP-004 phase 1: the schema for the container path: manifest fields `runtime`,
  `image: {tag, digest}`, `network`, `push`, `auto_merge`, plus log columns (#23).
- PRP-004 phase 2a: `lib/container.sh`, the self-contained scratch clone and
  `meute container probe <repo>` (#27). `meute image bump <repo>`, which pins
  an image digest into `repos.local.yaml`, arrives with the phase 1 schema (#23).
- PRP-004 phase 2b: the engine runs inside the container boundary and the
  phase 1 abort is removed, so a timer fire can dispatch a container for a repo
  with `runtime: container`; `state/log` carries `runtime`, `image`, `stage` (#28).
- Claude in a container authenticates only through the `atelier-claude-token`
  podman secret; its absence is a refusal, not a fallback (#29).

### Fixed
- `status=error detail=success` is no longer logged for a claude failure with no
  API status; LFS repositories work on a host without git-lfs (#30).
- The ignore rules cover every copy of the private manifest, not two names (#24).

### Internal
- Audit of the cross-provider dispatch PRP, filed as PRP-004 (`AUDIT.md`) (#22);
  Atelier pin verified against a real image (#25).
- `meute status`, `discover`, `doctor`, `timers` and `statusline` moved out of
  `bin/meute` into `lib/` (#21).

## Milestone 3: portfolio plan and triage inbox (2026-09-07 .. 2026-09-20)

### Added
- The triage inbox, PRP-003 screen 1: `meute tui` in the terminal and `meute web`
  in a browser (Textual app and `textual-serve`); promote, dismiss, resolve;
  `meute branches --json` (#19).
- `meute plan`: portfolio inventory with explicit read-only staging (#20).

### Internal
- Docs: suggest-features proven live; first run found and fixed real data loss
  (#18).

## Milestone 2: fleet manifest, policy and tasks (2026-09-01 .. 2026-09-06)

### Added
- Tier-2 tasks: `architecture-review` (#5) and `market-comparison`, on a new
  web-reaching tier (#6); `suggest-features`, with findings keyed on content
  rather than one task name (#15).
- `meute discover [dir]`: scan a directory and add repos interactively (#7).
- `meute resolve`: record a finding fixed directly, not promoted (#8).
- A blocked run can say why, not just that it was blocked (#9).
- `worktree_files`: carry gitignored build plumbing into worktrees (#14).
- Timer cadence comes from the manifest (`policy.daily_calendar`) rather than a
  constant in `install-timers` (#16).

### Changed
- The quota gate now measures the subscription pool it exists for (#12).

### Fixed
- The unit `PATH` is derived from what the manifest needs, not a fixed list (#3),
  keeping the caller's own precedence (#4), and from every allowlist level (#11).
- `meute promote` warns when the repo has no task to draft the ticket (#2).
- The `quota-llm-usage-tracker` adapter defaulted to the wrong port (#1).
- The tests are hermetic against an ambient `MEUTE_ROOT` (#10).
- Web tools are allowed under `dontAsk`, and the agent is told where it is (#13).
- `discover` records the repo's real default branch rather than the checked-out
  one (#17).

## Milestone 1: foundations, runner and timers (2026-08-28 .. 2026-08-31)

About 28 commits straight to `main` (dated by commit), before pull requests were used. Reconstructed
from commit subjects only.

### Added
- The fleet runner, `bin/run.sh`, PRP-001 phase 1: one queue item per invocation
  (e555321). `bin/meute` review CLI with report lifecycle and `promote` (67a6acb);
  the tier-3 `draft-ticket` template (319b2d6); tier-1 maintenance templates
  (lint, docs, deps, conventions) (d0ecf0c); the community track `scout`,
  `reproduce`, `draft` with an enforced agent gate (d21cf2d).
- `meute doctor`, which checks the fleet against cron's real environment (56babfb).
- Private fleet config via `repos.local.yaml` (0d27b71).
- Self-budget quota source (daadcfc); weekly ceiling declared in the manifest,
  not the crontab (2ed324b).
- Scheduling through systemd user timers where cron does not exist (22f491d).
- `meute branches --prune`, by content rather than by ancestry (e9a0181);
  findings, not reports, are what is triaged (f2b7cad).
- `meute pause` / `resume` (3c9540c); auto-pause on a real provider rate limit
  (8cafa4c).
- Write tiers must mutate their own guards (b032d49).

### Fixed
- The quota gate fails closed and says when it is only a stub (4b9229d).
- Fleet output is never published: `reports/` and fleet state are gitignored
  (30952ce).
- Timer checks assert a timer will fire, not just that it is enabled (cb76b20).
- A tier-3 ticket is retired once it has produced a branch (59754a5); the weekly
  ceiling was recalibrated against real cost (a6338ef); `doctor` checked binaries
  against a PATH nothing used (cf52879).

Docs filed in this period: PRP-001 (accepted for phase 1), PRP-002 (proposed,
gated on a measurement) and PRP-003 (screen 1 later built in Milestone 3).
