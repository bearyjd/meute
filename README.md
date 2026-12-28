# meute

Spends leftover Claude Code / Codex **subscription** quota on scheduled,
unattended work across a portfolio of local git repositories, plus a small
capped track of contributions to open-source projects.

No daemon and no database. `bin/run.sh` does one unit of work and exits.
Scheduling is your cron's (or systemd's) job. An optional local triage inbox
runs separately, in the terminal (`meute tui`) or a loopback web page
(`meute web`); the runner never needs it.

Licence: AGPL-3.0. Spec: [`docs/prp/PRP-001-meute.md`](docs/prp/PRP-001-meute.md).

## Project status

There are no tagged releases: `main` is the only line of development. What has
changed and when is in [CHANGELOG.md](CHANGELOG.md); what is in progress and
what is still open is in [docs/ROADMAP.md](docs/ROADMAP.md). The container path
(`runtime: container`, PRP-004 phases 1 to 2b) is merged. It needs an
Atelier-built pinned image and, for `network: proxied` runs, an egress proxy
and a Claude token secret (see
[Container runtime and run flags](#container-runtime-and-run-flags)). None of
that is in this repository, and none was present on the maintainer's host when
it was checked on 2026-12-18, so the path is unverified end to end. Do not set
`runtime: container` until they exist; `runtime: host` is the default. The
review stages (review, resolve, review-2) run on host repos, stub-tested only;
the publish stage (a draft PR; needs `review: true` and `push: true`, off by
default) is wired and stub-tested only. Phases 3, 6 and 7 are not built.
`docs/HANDOFF.md` is a dated 2026-09-27 record and is superseded.

## Requirements

`bash` 4+, `git`, `jq`, `python3` with PyYAML, and `claude` and/or `codex`
signed in to a subscription.

## Your fleet config is private

The harness is public; the list of your projects and what they do is not.
`repos.local.yaml` is gitignored and takes precedence over `repos.yaml`, so you
never have to choose between committing your project list and using the tool.

```
MEUTE_MANIFEST  >  repos.local.yaml  >  repos.yaml
```

`reports/*/` and everything under `state/` except its tracked `.gitkeep` are
gitignored too: reports name your repos and carry unfixed findings, and `state/`
names your repos and holds this machine's switches, so never force-add them (see
*Output*).

## Quick start

In a fresh clone, use a **trusted** local Git checkout with at least one
commit. Host jobs run as your user, without a sandbox. Run
`./bin/meute init --interactive` for guided setup, **or** use flags like these
(replace the example path and choose your own limits):

```sh
./bin/meute init --repo ../example --engine claude --weekly-cost 10 \
  --weekly-codex-runs 3 --weekly-at 'Sat 09:00'
./bin/run.sh --validate
./bin/meute budget show
./bin/meute doctor
./bin/run.sh weekly --dry-run
```

This sets up one weekly architecture review. Init creates the ignored,
owner-only `repos.local.yaml`, preserves an existing file and starts no jobs
or timers. Use an unscheduled clone, since existing schedules can pick up a
new manifest. With no arguments, init seeds an empty fleet. Edit that file
to add more projects. The optional weekly calendar uses local time for
systemd. Check the generated schedule before installing timers.

Change limits later with `./bin/meute budget set --weekly-cost 10` or
`./bin/meute budget set --weekly-codex-runs 3`. The dollar ceiling checks
reported spend between launches and can overshoot. Codex reports no
dollar cost. Its separate attempt limit defaults to unlimited (0 pauses it).
For `--engine codex`, configure `MEUTE_CODEX_QUOTA_CMD` even with that limit.
Check provider sign-in and quota probes before expecting an eligible job.

When ready for a real run, use `./bin/run.sh weekly`. For recurring runs
check the scheduler advice from `./bin/meute doctor`.

### If your machine has no cron

Immutable Fedora variants and many minimal images ship without `cronie`, and a
crontab there is instructions that silently never fire. `meute doctor` detects
which scheduler you actually have. For systemd:

```sh
./bin/meute install-timers        # writes, enables *and arms* both .timer units
loginctl enable-linger "$USER"    # REQUIRED, or timers only fire while you are logged in
systemctl --user list-timers 'meute-*'
```

The units set `Persistent=true`, so a slot missed while the machine was off runs
at next boot rather than being skipped — which plain cron does not do. Output
goes to the journal (`journalctl --user -u meute-daily`) as well as `state/log`.

**Enabled is not armed.** `systemctl --user enable` writes a symlink;
`--now` is what starts the timer, and a unit can hold both states at once —
enabled on disk with no next firing, so it never runs. `is-enabled` reads the
symlink and calls that "enabled". `install-timers` and `doctor` therefore assert
the next elapse instead, and an enabled-but-inert timer is reported as such:

```
warn  meute-daily.timer is enabled on disk but NOT armed: no next firing, so the daily slot will not run
warn  arm it with:  systemctl --user start meute-daily.timer
```

That state self-heals at your next login, when `systemd --user` restarts and
pulls `timers.target.wants` in. Until then the slot is dead.

**Being told when it stops.** `./bin/meute health` prints one line per reason
the fleet may have stopped and exits 1 if there is any: no `state/log` line
within twice the daily cadence, no `status=ok` for 3 days, 3 errors in a row,
an automatic (rate-limit) hold, a claude run refused with an `api 401` in the last 3 days
(one line per runtime, naming the engine and the re-auth command, cleared by a later
`status=ok` run), the run lock held by a live run past the unit's
timeout, a timer not armed or lingering off, `state/` under `policy.min_free_mb`,
leftovers of killed runs, a quota snapshot over a day old, a policy override in
force, and, with a `scan:` section, the
[repository scan](#scanning-open-issues-and-prs) stopping. A healthy fleet prints
nothing. `install-timers` also writes
`meute-health.timer` (hourly, `meute health --alert`) and adds
`OnFailure=meute-alert.service` to both run units. Under `--alert` the text goes
on stdin to `policy.alert_cmd`, a command line you choose; empty (the default)
sends nothing. The text never names a repository. For example:

```yaml
policy:
  alert_cmd: "notify-send 'meute' \"$(cat)\""     # or: curl -fsS --data-binary @- https://ntfy.sh/<topic>
```

Turn it off with `systemctl --user disable --now meute-health.timer`.

**If you run meute from inside a container** (toolbox, distrobox, devcontainer),
the *user* bus is usually reachable while the *system* bus is not — so
`systemctl --user` works and `loginctl` fails with `Host is down`. The units then
execute on the **host**, with the host's `PATH` and not the container's. `doctor`
reports lingering as *cannot tell* rather than guessing, because the remedy it
would otherwise print cannot run there. Check it on the host:

```sh
loginctl show-user "$USER" --property=Linger
```

And confirm the host has everything a run needs, under the `PATH` the *unit*
sets — not the wider one the user manager hands out, which is how you verify a
more permissive environment than the one that runs:

```sh
systemd-run --user --wait --pipe \
  --setenv=PATH=$HOME/.local/bin:$HOME/.npm-global/bin:/usr/bin:/bin \
  /bin/sh -c 'command -v jq python3 git claude codex; python3 -c "import yaml"'
```

`jq`, `python3` and `PyYAML` are as load-bearing as the engines — `meute` exits
immediately without `jq`, and the manifest will not parse without `PyYAML`. On
an immutable host those are exactly the packages that tend to live in the
container and not outside it.

**Set `PATH` in your crontab.** `claude` and `codex` are usually installed
outside cron's default `PATH` (`/usr/bin:/bin`), so a crontab without it fails
every run with `the 'claude' CLI is not on PATH`. `doctor` prints a block you can
paste, along these lines:

```cron
PATH=/path/to/bin:/path/to/npm-global/bin:/usr/bin:/bin
17 3 * * *   cd /path/to/meute && ./bin/run.sh daily  >> state/cron.log 2>&1
41 4 * * 6   cd /path/to/meute && ./bin/run.sh weekly >> state/cron.log 2>&1
```

Overlapping fires are safe: the runner takes a non-blocking `flock` and exits 0
if another run holds it. `--wait-lock SECS` waits up to SECS for it instead. Subscription auth works headless — credentials live in
`~/.claude/.credentials.json`, not a keychain agent that a cron job could not
reach.

### Exit codes

By default `run.sh` exits 0 on every skip and 1 on a failure, so cron and the
installed units behave as they always have. `--strict-exit` (or
`MEUTE_STRICT_EXIT=1`) makes the status name the outcome, so a loop can branch
on `$?` alone:

| status | meaning |
|-------:|---------|
| 0 | ran ok (a dry run included) |
| 1 | ran and failed |
| 2 | usage error |
| 10 | hold |
| 11 | another process holds the run or staged queue lock |
| 12 | budget (meute's own ceiling) |
| 13 | quota (below the floor, or the probe failed) |
| 14 | nothing eligible (or no queue) |
| 15 | host not healthy (load, disk) |
| 16 | already done: a forced staged item another fire finished (`--once`) |
| 17 | staged-only run stopped because the staged plan failed validation |
| 70 | the runner itself died |

The `code=` field of the `state/log` line uses the same vocabulary (`hold`,
`lock`, `budget`, `quota-floor`, `quota-unknown`, `nothing-eligible`,
`no-queue`, `load`, `disk`, `already-done`, `plan-invalid`, `ok`, `failed`, `died`).

`meute drain <daily|weekly> [--source plan|staged|manifest] [--max N] [--until HH:MM] [--repo R]...`
is that loop, written once. It runs the slot unforced, one fire after another
(each waits up to 900 s for the lock), so the cursor, the community share, the
tier-3 cap and the pool still apply; `--repo` narrows the queue without forcing,
on a cursor of its own, so the timers' rotation is not moved.
It ends with 0 after one full rotation, when the staged plan is drained, or at
`--max`/`--until`; with 1 after three failed fires in a row; and otherwise
with the status of the fire that declined. Use `--source staged` to limit the
drain to staged work even after a queue is exhausted or removed. Each fire
reads the current staged queue, so an authorized replacement can change the
work available to later fires. The default `plan` source allows manifest
fallback. Use `--source manifest` to drain configured repositories.

## Subscription-only

meute never runs on metered API billing. Claude Code silently prefers an API key
over subscription auth when one is present in the environment, so every
invocation is scrubbed of API credentials, Anthropic/OpenAI endpoint overrides,
Claude provider-routing flags, and upper- and lower-case proxy variables (with
a warning if any were set), and a zero-cost preflight
refuses to start unless the engine resolves to a real subscription:

```
meute: preflight: claude is not logged in. Run:  claude auth login
```

There is no API-key mode.

## Early GitHub triage

An opt-in `triage:` entry in your manifest puts one account-wide `gh-triage` run
at the head of the daily queue. It covers the source repos you and your orgs own,
public and private (forks and archived repos skipped), and files the open issues
and PRs that need you as findings, so they show up in `meute findings` and the
inbox. Forks and collaborator repos are not triaged: the ones a GitHub search
turns up are named under the report's *Coverage*, and any it does not turn up are
not seen at all. To list every open issue and PR, forks and collaborator repos
included, use [`meute scan`](#scanning-open-issues-and-prs), which needs no model.

```yaml
# repos.local.yaml
triage:
  - name: github
    tasks: [gh-triage]
    account: your-github-login   # recommended: the account to triage
```

`repos.local.yaml` and `MEUTE_MANIFEST` select standalone manifests. If your
existing private manifest does not declare `tier2-triage` and `gh-triage`, add
both before the `triage:` entry, keeping your other declarations. First under
its `tiers:` mapping:

```yaml
  tier2-triage:
    tools: "Read,Grep,Glob"
    permission_mode: dontAsk
    writes_code: false
    collect: github
    runtime: host
```

Then under its `tasks:` mapping:

```yaml
  gh-triage:
    tier: tier2-triage
    template: tasks/gh-triage.md
    slots: [daily]
    engine: claude
    model: sonnet
    portfolio: false
```

Run `./bin/run.sh --validate` after editing. A manifest that fails validation
stops every daily and weekly run, not only triage.

**Which account.** Set `account:` to the login to triage; it is recommended.
Without it the collector asks `gh auth token --hostname github.com` once at the
start for the token `gh` would use at that moment (an exported `GH_TOKEN` or
`GITHUB_TOKEN`, else the active login's) and holds it for every later call of the
run, so a `gh auth switch` while it runs changes nothing it reads. Which login that
is still depends on the shell and on `gh`'s active account when the run fires, so
`account:` stays the way to name one. Either way the collector's `gh` calls run on
github.com only: an enterprise `GH_HOST` in the runner's environment is not
honoured (the run triages github.com, or fails if the token is not valid there),
and `GITHUB_TOKEN` is not passed on. With `account:` it reads that account's token
with `gh auth token --hostname github.com --user <login>` and uses it for its own
`gh` calls, in place of those three variables. The token stays in the collector process
and those calls: meute does not put it in the runner's shell, the engine's
environment, a log, a report or an error. A pinned run also drops `GH_TOKEN`,
`GITHUB_TOKEN` and their enterprise forms from the engine's environment. Only
those names: a copy of the token you export under another one is still inherited
by the engine. The `gh`
calls that carry the token get only `PATH`, locale, time zone and `TMPDIR` from
your shell, and an empty folder as home and `gh` config: no proxy, certificate
override, pager or `gh` setting of yours applies to them, so a host that needs one
to reach GitHub cannot use a pin. While collection runs the token is in memory and in
the environment of the `gh` processes, readable by your own user. Core files are
switched off for them, but a system crash handler may not honour that. The collector then asks GitHub who the
token belongs to, and unless that is the pinned login (compared without regard to
case) no engine starts. The same happens when `gh` holds no token for the login.
`gh`'s active account is never switched.

Sign the account in first (`gh auth login --hostname github.com`) and write the
login exactly as `gh auth status` shows it, capitals included, because `gh`'s own
token lookup is case-sensitive. This needs `gh` 2.40 or later, and `github.com`
accounts only. `account:` is allowed on a `triage:` entry only; the validator
refuses it on a `repos:` or `community:` entry, whose `gh` calls are unchanged. A
`triage:` entry takes known keys only, so a misspelt `acount:` fails, and an
entry that pins an account takes no `worktree_files`.

Limits of the pin, worth knowing:

- An `account:` written outside the entry (under `defaults:`, say), or lost to a
  key written twice in YAML, is ignored without an error. Check the `Authenticated
  user` line of a report after changing the manifest.
- Do not repin an existing triage entry to another account. A complete run
  supersedes earlier findings under the same entry name whoever collected them,
  so use a new `name:` for another account.
- The engine's environment is filtered by variable name, as above.
- A failed organization list that prints nothing reads as no organizations, and
  an item opened while collection runs can be missed; both runs still say
  `complete`.

**What the model can do.** Issue and PR text is written by other people, so the
model that reads it gets `Read`, `Grep` and `Glob` and nothing else: no shell,
no network, no edits. Before the engine starts, the runner makes every GitHub
call itself with a fixed script (`lib/gh_triage.py`: `gh auth token`,
`gh api user` for your login, `org list`, `repo list`, `issue
list`, `pr list` and `search`, all reads) and writes the result into the run's
worktree. The collector's GitHub calls are budgeted at half the task's timeout;
the watchdog around it allows 60 seconds more and a 30-second grace before
killing it. The validator refuses a `tier2-triage` that has any other tool, an
`allowed_tools` list or an engine other than claude, and a `triage:` entry that
carries any task not on such a tier, tickets, an image or a container runtime.
Its `name` must differ from every `repos:` and `community:` name.

**When it runs.** On the host, with your `gh` login (the pinned one when
`account:` is set). Like every queue entry it
takes its turn in the round-robin: it goes first only while the daily cursor is
unset or after the rotation wraps, and a staged plan takes precedence. To run it
now without moving the daily cursor:

```sh
./bin/meute drain daily --source manifest --repo github --max 1
```

**Its findings.** Dismiss or resolve them; they cannot be promoted (there is no
checkout to draft a ticket against) and `findings verify` answers `unknown`. The
line under `meute findings` says so: it offers `resolve` in place of `promote`
when only triage findings are listed, and adds the exception when both kinds
are. A finding is identified by its `owner/repo#N` alone, so a dismissed item
stays dismissed in later reports even if what is said about it changes. The
runner records `coverage: complete` or `partial` in each report; only a complete
run supersedes earlier findings it no longer raises.

Reports name your private repos' issues and PRs. `reports/*/` is gitignored;
never force-add `reports/github/`.

## Scanning open issues and PRs

`meute scan` lists every open issue and pull request in the repositories you own,
reach through an organisation or collaborate on, private repositories and forks
included, and says what is new since you last looked. A fixed script
(`lib/scan.py`) does it: no model, no quota, and only reads. It ignores
`meute pause`, the quota gates and the run lock.

```sh
./bin/meute scan            # scan, then: New, Activity, No longer open, the rest, Coverage
./bin/meute scan --new      # scan, then the new items and Coverage
./bin/meute scan --json     # the same scan as one JSON document (also with --new)
./bin/meute scan --notify   # the timer's form: a summary, then the notification
```

Every invocation reads GitHub; there is no cached view. Within each section other
people come first, then bots, then you, newest first. Each item shows who opened
it, its age and idle days and, for a PR, draft, review state, whether your review
is requested and the check state. Only the first ten reviews and review requests
come back: when GitHub gives no review decision and says there are more reviews,
the review state is the last one known (`unknown` at first), since a change
requested on a later page would outrank every approval shown. Titles and logins are other people's text, so
control, escape and direction characters are removed before they are kept or
printed.

The JSON has `version`, `account`, `started`, `verdict`, `coverage` and `items`,
each with `repo`, `private`, `fork`, `number`, `kind` (`issue` or `pr`), `url`,
`title`, `author`, `who` (`other`, `bot` or `us`: the login that scanned and any
in `scan.own_logins`), `created`, `updated`, `age_days`, `draft`,
`review`, `review_requested` (your login by name; team requests are not
resolved), `checks`, `new`, `found_this_scan`, `changes`, `closed_at` and `as_of`.

### Enable it

The command needs no configuration. The timer, the notification and the health
checks need a `scan:` section in your manifest:

```yaml
# repos.local.yaml
scan:
  account: your-github-login   # recommended: see "Which account" under triage
  include: ["*/*"]             # the default; owner/name globs (* and ?), case aside
  exclude: ["acme/legacy-*", "*/*-mirror"]   # default none; wins over include
  own_logins: [your-second-login]   # your other accounts; default none
  calendar: hourly             # OnCalendar for the timer; the default
  notify: counts               # counts only; leave out to send nothing
policy:
  alert_cmd: "curl -fsS --data-binary @- https://ntfy.sh/<topic>"
```

`scan: {}` takes every default. Then:

```sh
./bin/meute scan                 # the first scan is the baseline: nothing is "new"
./bin/meute install-timers       # adds meute-scan.service and meute-scan.timer
```

The scan unit carries `PATH`, not `MEUTE_MANIFEST`, so it reads the checkout's
default manifest (`repos.local.yaml`, else `repos.yaml`). Put the `scan:` section
there: `install-timers` refuses, before it writes any unit, when `MEUTE_MANIFEST`
names another file and the scan timer would be installed. Without a `scan:`
section, `MEUTE_MANIFEST` installs the other timers as before.

`account:` means what it means on a [`triage:` entry](#early-github-triage):
the scan's `gh` calls run as that login whichever one `gh` has active, with the
same limits. Without it the scan first asks `gh auth token --hostname github.com`
for the token `gh` would use at that moment (an exported `GH_TOKEN` or
`GITHUB_TOKEN`, else the active login's) and holds it the same way for every
later call of that scan, so a `gh auth switch` while it runs changes nothing it
reads. Either way the scan's `gh` calls get the pinned environment described
there (no proxy or `gh` setting of yours), and the state
belongs to one account: a scan authenticating as another login is refused and the
state is left as it is (move `state/scan.json` aside to start a new baseline; a
renamed account needs that too). So is a pinned scan whose token turns out to
belong to another login, and neither sends anything queued.

The token, and any you export, is in the scan's memory and environment while it
runs. `meute scan` sets the soft core file limit to 0 on its first line, before it
starts any other process, and `meute-scan.service` sets `LimitCORE=0`, so no core
file from it or its children holds the token. That cannot cover the shell that
started `meute`, nor a system crash handler that ignores the limit.

`own_logins` lists your other GitHub accounts, compared without regard to case.
Their items count as yours: ordered and reported as `us`, not notified, and held
back from a notification already queued (sent after all if you remove the login
first). It is applied whenever the state is read, so a change reaches items already
stored; an item first found while its author was listed is never queued. It changes
nothing about which login or token scans, or which account the state belongs to,
and a review requested of one of them is not "your review requested".

`include` and `exclude` match the owner and the name separately, so `*` never
crosses the `/`. Archived repositories and those GitHub has disabled are always
left out. Belonging to an organisation brings in every repository of it that your
token can see, which in a large one may be many: `exclude:` is the remedy.

A mistake in `scan:` does not stop the fleet: `run.sh --validate` only warns.
`meute scan` and `install-timers` refuse it before doing anything, and `health`
and `doctor` report it. Removing the section and running `install-timers` again
disables and removes the scan units.

### New, activity, no longer open

- **New**: an item filed since its repository's cutoff (below) and not yet shown
  to you. It stays new until `meute scan` or `meute scan --new` prints it with
  **stdout on a terminal**. That is the whole test: a script that runs either one
  on a terminal marks what it printed. `--json`, `--notify` (the timer), a pipe and
  a redirect never mark anything (a plain run says so on stderr). For the strict
  "since the previous scan" view, read `found_this_scan` in the JSON.
- **New but closed**: an item closed, merged or gone before you saw it is still
  new. Both views keep it under New, marked
  `NO LONGER OPEN since <time> (new, not shown before)` (in the JSON, `new` with
  `closed_at` set), however long that takes. The full view marks it seen and done
  with; `--new` clears only its new mark, which leaves it under No longer open for
  what remains of its 14 days. Only open items are read, so one opened and closed
  between two scans is never seen.
- **Activity**: a known item with a later update, or a change of check state,
  review state, review request or draft state; also a reopened item, and an older
  one that was moved in. Changes accumulate until shown.
- **No longer open**: closed, merged, deleted or moved. Listed until shown, for at
  most 14 days (new ones as above). An item that comes back is never marked new a
  second time.

An item missing from a complete read is not yet called closed: pages are read one
after another, and items closing and reopening in between can hide an open one.
Each is first looked up by its number (at most 200 a scan, 50 a query; those
asked least recently first, and an item counts as asked only once its query is
sent, so a scan stopped part way leaves the rest first in line). Closed,
merged, or nothing under that number (deleted, moved) records it closed. Open
leaves it as it was. So does no clear answer, and then Coverage names the
repository and the scan is `partial` until a later one gets an answer.

### What counts as new in a repository that comes into view

The first scan is the baseline and announces nothing. A repository first seen
later, or one you stop excluding or unarchive, announces the items filed since its
**cutoff** (less 5 minutes); older ones stay silent. The cutoff is the earliest
time among the listings (your own, an organisation's) that now return it, and
those that did not answer to their end and might have shown it. Each listing's
time is the last one it counted:

- **Everything working**: the previous scan. A newly joined organisation or a
  re-included repository brings no backlog.
- **GitHub says something is hidden** (a token without the `repo` scope, results
  withheld by single sign-on): no listing's time moves, so a repository first seen
  during the shortfall or just after it counts from the last scan without one, or
  from the first scan if there never was one.
- **A listing that stops short or fails** keeps its time. An organisation whose
  listing has never succeeded counts from the organisation check before its first
  failure, or from the first scan.
- **The organisation check fails**: an organisation first listed once it works
  again counts from the last check that worked before, or from the first scan.
- **While a listing is failing**, its older time also covers a repository that
  appears some other way: your own listing for any repository, an organisation's
  for the repositories it owns, and the organisation check for any owner but you.
  So being given a repository directly, while its organisation's listing fails,
  announces what was filed since that listing last worked.

When the listing shows a repository left out by the filters, archived or
disabled, the ledger remembers its ID and the scan time in `excluded_at`.
On inclusion its cutoff cannot predate that observation, even if the
organisation listing is stale. The five-minute margin still applies.
The record is cleared on inclusion or when a complete listing with scopes and usable
rows omits the repository. Partial listings can retain records indefinitely.
Older ledgers start recording these times on their next scan.

The scan prefers announcing an old item once to never announcing a new one. After
a lapse, and for as long as a shortfall or a failing listing lasts, a repository you have only now been
given (a newly joined organisation, say) can therefore announce everything filed in
it since that cutoff. With a permanent shortfall the cutoff never moves: fix the
token or authorise single sign-on. A repository that left the listing and returns
keeps the cutoff it had. What GitHub hides **without saying so** (an organisation
that restricts the token and is missing from your organisations from the start, a
repository not granted to a fine-grained token) cannot be told from new access:
when it first appears, what was filed before the previous scan stays silent. Except
for a token with no `X-OAuth-Scopes` header (fine-grained or app), the one that
lists only what it was granted: the ledger then keeps `limited`, where your listing
counted from before the first such scan and the repository ids it has shown since.
A repository the ledger has not held and no such listing showed counts from that
time, so what was filed in it meanwhile is announced when it appears. The record ends
with a whole listing by a token with scopes and no row the scan cannot use. A ledger
written before this has no record: it starts at the first such scan, and what a
hidden repository gained earlier stays silent.

### What a failed read does

An item is called closed only when its repository was read completely and the
lookup above agrees. A failed,
rate-limited or truncated read (at most 2,000 open issues and 1,000 open PRs are
read per repository, newest first) applies what it did read, closes nothing, and
shows the rest `(as of <date>)`. Item numbers are never forgotten, so nothing is
marked new twice, and an item filed during an outage is announced when it is first
read, if it is still open then. The verdict is `complete`, `partial` or `failed`.

**Coverage** is part of every report, by name: repositories left out by choice
(archived, disabled, excluded, not included) and by failure (with the age of what
is shown), listings that stopped short, organisations whose listing failed or was
empty, results withheld by single sign-on, and what the token's scopes leave out.
The timer's summary carries the failures, organisations and token lines only.
A repository that disappears from a complete listing is named as no longer listed,
and its history is kept in case it returns. While the listing is incomplete (a
token without the `repo` scope and unauthorised single sign-on included),
nothing is taken to be gone, so a deleted repository stays shown as unread until
the listing is whole again. Only repositories the token can see are covered: an
organisation that restricts it may not appear at all. A fine-grained or app token
(no `X-OAuth-Scopes` header) cannot list your organisations, as GitHub answers
that request with an empty list: the organisation check counts as failed, so such
a scan is never `complete`, a repository you reached through an organisation stays
shown as unread rather than no longer listed, and after 24 h health reports the
list as incomplete. Issues and PRs you opened in other people's repositories are
not covered.

Exit status: 0 scanned (`complete` or `partial`); 1 failed (configuration, login,
pin or state; no repository listing; or nothing readable); 2 usage; 11 another
scan held the lock for 600 s. A failed scan marks nothing as seen.

### Notification

With `notify:` set, each new item opened by someone else (not a bot, not you or
one of your `own_logins`) is queued when it is first found, whether or not you
have looked at it.
`meute scan --notify` sends the queue to `policy.alert_cmd` on stdin, the same
command `health` uses, with a 60 s limit, as one line of counts:

`meute scan: 3 new items from other people (2 issues, 1 PR) in 2 repositories. See: meute scan`

`counts` is the only form: no message names a repository, an author, a title, a
number or a link. A manifest that asks for `notify: detail` is refused with an
error rather than quietly downgraded, and a state file from before this rule loads
with whatever it had queued dropped unsent.

If the repository list has been incomplete for over 24 h (as `health` counts it,
below), a message that is being sent says so in a last line. `--notify` sends no
message for that alone; `meute health --alert` does.

A scan reads the `scan:` section again once it holds the scan lock. When it comes
to send, it reads the manifest once more, and both whether to send (the `scan:`
section and its `notify:`) and where (`policy.alert_cmd`) come from that one
reading: a manifest changed while GitHub was being read is followed whole, so with
`notify:` removed meanwhile nothing is sent, whatever the new destination, and the
queue is dropped, so turning it back on sends no old counts. That needs a `scan:`
section with `notify:` left out, still the same two seconds later in a copy at least
that old (a manifest being saved in place can read as a prefix): otherwise the queue
waits for the next scan. It is also dropped only for the account the scan verified,
which is the ledger's and the one `scan.account` pinned at the start and at the end.
The manifest is copied without blocking and only if it is a regular file. A scan
that cannot reach GitHub still sends what is queued, but nothing is sent while
`scan.account` names another login than the state's, or after the pinned token
authenticated as someone else. The command runs without `GH_TOKEN`,
`GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN` and `GITHUB_ENTERPRISE_TOKEN`; anything else
in the scan's environment it inherits.

Items leave the queue only when the command exits 0, so **make it exit non-zero
when it fails to send**: `curl -fsS`, not `curl -s`, which exits 0 on an HTTP
error and would drop the message. Delivery is **at least once**: a message already
sent is sent again after a crash or a timeout once the command had sent it, and
when the state cannot be written afterwards (a full or read-only `state/`), on
every run until a write succeeds. Without `notify:`, nothing is queued, so
enabling it later sends no backlog; removing it drops what was queued at the next
scan that gets past checking the login, even one whose repository listing fails.

### Timer and health

`meute-scan.timer` runs `meute scan --notify` on `scan.calendar` (a missed slot
runs at next boot; start jitter 5 minutes). Its output, which names repositories,
goes to your journal: `journalctl --user -u meute-scan`. With a `scan:` section,
`meute health` also reports an invalid section, a `scan.calendar` that
`systemd-analyze calendar` refuses (the test `install-timers` applies; `doctor`
reports it too), an unarmed scan timer, no successful scan for 24 h (or three times the calendar's longest gap, if that is
more), repositories not read completely for over 24 h (a count, no names), a
repository list incomplete for over 24 h and an unreadable state. The list counts
as incomplete when a listing or the organisation check stopped short or failed
(always, for a fine-grained or app token), the token lacks the `repo` scope, or
single sign-on withheld results. Such a scan still
succeeds, so health speaks only once scans more than 24 h apart have both found it
so, with no complete listing between: one short scan is never reported. A failing
`alert_cmd` is noted in the journal only.

### Cost

One scan of *N* repositories makes, in REST requests (limit 5,000 an hour): 1 for
your login, 1 for your organisations, 1 per 100 repositories listed, and 1 per
100 per organisation (at least 1 each). In GraphQL calls (limit 5,000 points an
hour): 1 per 50 repositories to count what is open, then the items. A call
carries up to 20 lists (one repository's open issues, or its open PRs), weighing
at most 200 with an issue as 1 and a PR as 4; a list past 100 issues or 50 PRs takes
a further call per page. Items to be confirmed gone take 1 call per 50, 200 items
a scan at most. For about 100 repositories with a few
hundred open items that is an estimated 15 calls and under 15 points, well under
1% of either limit hourly. Measured on 79 public repositories with 2,532 open
items: 37 GraphQL calls, 39 points, 70 to 95 s. A repository at both caps costs
about 40 calls by itself.

The scan keeps 1,000 GraphQL points in reserve, stops at a rate limit (GitHub's
message, an HTTP 429, or a 403 carrying `retry-after` or no requests remaining) and
spends at most 600 s. Two limits follow. Each scan lists from page 1 again and
follows at most 50 pages (5,000 repositories) of each listing, so any beyond that
are never seen. And listing, counting, reading items and confirming closures draw
on the same time and points, in that order: an account large or slow enough to
spend them every scan can leave some items unread, or closures unconfirmed, scan
after scan. Repositories tried longest ago go first, so one that was not reached
goes ahead of those that were; that guarantees none a turn.

A rate limit, including one on the very first request (your login), also writes
`state/scan-cooldown`, the time GitHub said to wait
(`retry-after`, the reset header or the point reset; five minutes when it said
nothing, two hours at most). Until then `meute scan` makes no request and exits 1;
queued notifications still go out. A scan that is not throttled removes the file.
A repository that has dropped out of a complete listing (access revoked, or gone)
keeps its queued notifications held, and describes nothing, until a scan lists it
again.

### State, and triage

`state/scan.json` (owner-only, replaced whole on each write) holds the account, the
repository names, item titles and logins, and the unsent notifications. It names
private repositories: it is covered by the `state/*` ignore rule, so never
force-add it. Moving it aside starts a new baseline.

`meute scan` and the [`gh-triage` task](#early-github-triage) are independent.
Triage has a model judge severity over the source repositories you and your orgs
own and files findings in the inbox; it costs quota and runs when the rotation
reaches it. The scan lists everything open across a wider set, hourly, with no
judgement, no findings and no inbox entry. They share the `gh` wrapper and the
pin, not configuration or state: `scan.account` is separate from the triage
entry's `account:`, so set both alike.

## Triage

Findings wait for one human decision each. The CLI is the reference interface;
the inbox is the same thing with a cursor:

```sh
./bin/meute findings                 # undecided findings, grouped by repo, severity first
./bin/meute show <report-id>         # the full report (marks it read)
./bin/meute promote <id> -f <n>      # -> a tier-3 draft on the next weekly slot
./bin/meute dismiss <id> -f <n> -r <reason> [-m why]
./bin/meute resolve <id> -f <n> -m "fixed in PR #12"

./bin/meute pressure                 # PRP-002 section 0: is review or quota the constraint? (read-only, no model call)
./bin/meute tui                      # the inbox in the terminal
./bin/meute web                      # the web inbox + Run tab in a browser, loopback only
```

A decision can be made durable and safe to retry. Give `resolve` or `dismiss`
a finding (`-f`), a request key and the finding's revision, as
`meute findings --json` lists it (`revision`; `r1:absent` while it has no
decision):

```sh
./bin/meute dismiss <id> -f <n> -r <reason> --request-key K --expected-revision REV [--operator OP]
./bin/meute resolve <id> -f <n> -m "fixed in PR #12" --request-key K --expected-revision REV
```

`--request-key` (8-128 of `A-Za-z0-9._:-`) and `--expected-revision` go
together and need `-f`; `--operator` (else `$MEUTE_OPERATOR`, else `local`) is
a label, not a login. The result is one JSON line, `{"receipt": {...},
"replayed": false}`. If the finding changed since REV the decision is refused
(exit 3, `stale_revision`, with `current_revision`); a retry of the same key and
text returns the same receipt without looking at the revision, even after the
finding moved (`replayed: true`); the same key with other text is exit 4
(`key_conflict`). Exit 5 (`indeterminate`) means a pending receipt's row was
since changed by someone else: read the finding again and use a new key. Exit
75 (`busy`) means retry with the SAME key; so does exit 70 (internal error, e.g.
a crash), except `receipt_unreadable` (also 70): the receipt for that key is
damaged, it is never deleted or rewritten, and every retry with that key fails
until its owner repairs or removes the file. Exit 2 (`invalid`) is a bad argument
and writes nothing. `-r` must be exactly one of the
listed reasons. Receipts live under `state/receipts/decisions/` for 30 days
(`MEUTE_RECEIPT_TTL_DAYS`, 1-365); `MEUTE_DECISIONS_LOCK_WAIT` (1-60 seconds,
default 10) bounds the wait for `state/reports.lock`. Without `--request-key`
both commands behave exactly as before, except that `--expected-revision` or
`--operator` given without `--request-key` is now an error (exit 1).

### Run selections — `meute select` (staged intent; starts nothing)

```sh
./bin/meute select stage --repo R --task T --slot daily|weekly --operator O --key K [--ttl 15m] [--product-task P]
./bin/meute select show <id> [--json]
./bin/meute select cancel <id> --operator O
```

A run selection records that operator `O` wants manifest task `R/T` run in a
slot. **Staging starts nothing**: it does not run, queue or schedule the task,
it never touches `state/plan-queue.json`, the cursor, the log, the hold or any
lock, and `bin/run.sh` never reads selections. Starting a staged
selection is done by a managed run (see the web Run tab below), not by this
command. **Start managed run** needs `meute web --managed-credentials FILE` and
an operator token with the read and start scopes; without them the ordinary Go
button runs the existing plan queue and leaves the selection unconsumed. A
managed start also refuses a selection that:

- was staged by a different operator than the token's;
- was staged with `--product-task`;
- is for a task whose runtime is not `host` (container tasks);
- has expired or been cancelled, or whose manifest, policy or task template
  changed since it was staged.

`stage` is refused with `writes-disabled` unless `state/fleet-writes.enabled`
is a passing owner record (the same default-off gate as the other receipt
writers); `show` and `cancel` are not gated. The task must be the manifest's
own queue entry for that repo and slot, read-only (`writes_code: false`), not a
ticket or stage, and on a tier whose tools stay inside the checkout
(`Read`/`Grep`/`Glob`; a portfolio task). Rejections write nothing:
`not-enrolled`, `task-not-allowed`, `slot-not-allowed`, `bad-input`,
`writes-disabled`, `key-conflict` (`not-enrolled` also covers a manifest that
does not load).

The selection id is the first 32 hex of `scope_hash(O, "run.select", K)`, with
the operator and key grammar of the durable decisions above. Retrying the same
key with the same request returns the stored selection (`created: false`),
even after it expired or the manifest changed; the same key with a different
request is `key-conflict`. `--ttl` is 1s-1h (`90s`, `15m`, `1h`; default 15m);
`--product-task` is `<name>/<number>`.

Each selection is one file, `state/run-selections/<id>.json` (directory 0700,
files 0600), written once and never rewritten. It carries the operator, the
request, the engine, `config_rev` (the manifest bytes, the policy override's
bytes and path) and `entry_digest` (the queue entry with its path and template
as written, plus the template's sha256). Its status is derived: `consumed` once
`state/runs/<run id>/` exists, `cancelled` once its operator cancelled it
(`<id>.cancelled`, idempotent; another operator gets `operator-mismatch`, a
consumed selection `consumed`), `expired` after its ttl, else `staged`. Every
verb prints one JSON object; exit 0 ok, 1 rejected (`error` names why), 2 usage,
70 internal error (nothing to retry differently; e.g. `state/` is not writable).

`tui` is a Textual app (PRP-003): `j`/`k` move, `Enter` shows the
finding with its evidence, `p` promotes, `d` dismisses (a reason is required —
it is the sole promoted-vs-dismissed signal per lens), `r` resolves, `/`
filters on any column, `g` jumps to the next repo, `a` shows decided findings
too. Every action goes through the CLI commands above, so the two can never
disagree. Tabs for the tier-3 drafts awaiting merge and for every report.

The Textual UI lives in its own uv venv under `tui/`, created on first use.
**The runner has no dependency on it**: `bin/run.sh` succeeds on a machine where
that venv was never created, and the suite pins that.

`meute web` is a separate, real web page (design:
`docs/superpowers/specs/2026-11-15-web-inbox-design.md`) served by the
stdlib-only `tui/webserver.py` under plain `python3` -- no venv, no Textual. It
has an inbox tab (triage findings) and a **Run tab** that launches the fleet's
work:

1. **Plan** -- read-only; lists the repos/tasks `meute plan` proposes. Copies
   of a repository are not offered: a line under each repo says how many
   duplicate copies were hidden (the paths are in its tooltip), and a summary
   above the list counts the copies collapsed and the repos skipped; the
   skipped paths are listed under it.
2. **Tick repos** -- nothing is ticked by default, and Enqueue stays disabled
   until at least one is.
3. **Enqueue** -- stages only the ticked repos, *adding* them to any staged
   queue (`--append`), so unattempted work and completion marks survive. A
   repo the CLI refuses is named in the notice; the others are still staged.
   To list a GitHub account's repositories in the project selector, start the
   server with `meute web --gh-account LOGIN`; a repository can be ticked only
   when the last plan scan found a local checkout of it.
4. **Start** (after a confirm click) -- Go runs the daily slot, then the weekly
   slot, for the staged items only (staged read-only tasks are mostly
   weekly-only; repos.yaml lists at least one read-only task for both slots), one
   item at a time. The staged source runs through the ordinary scheduler
   gates, including the quota floor, pause, lock and budget. Choose the
   manifest source to run configured repositories. Stop lets the current
   item finish.
5. **Progress** -- the page polls the run status (current item, done/remaining,
   recent outcomes).
   A read-only line above it shows the weekly ceiling, what is spent, what is left, the
   reset day and whether an override is in force, labelled "own estimate, not an
   invoice". After a run stopped on the weekly ceiling it reads "weekly budget spent,
   resets DAY". The page cannot change the budget: there is no write route behind the
   line (`GET /api/budget` only, behind the page token, cached for a few seconds, and
   never logged). Change the ceiling with `meute budget set`.

Resolve and Dismiss on the inbox tab are durable decisions: the page sends
the same transaction as `meute resolve|dismiss --request-key` (above), under the
operator label `web`, which the server chooses (an `operator` in the request is
ignored). `POST /api/act` takes `{verb, id, n, message?, reason?,
request_key, expected_revision}`: `id` is the report id (`<repo>/<name>`),
`request_key` is 8-128 of `A-Za-z0-9._:-` and `expected_revision` the
finding's `revision` from `GET /api/inbox`. Both are required for `resolve`
and `dismiss`; missing or malformed fields are 400 and write nothing. Replies:

| Status | Body | Meaning |
|---|---|---|
| 200 | `{ok, message, receipt, replayed}` | applied (or, `replayed: true`, a retry of an applied request) |
| 400 | `{error: "invalid", message}` or `{ok: false, message}` | bad request; nothing written |
| 409 | `{error: "stale_revision", current_revision}` | the finding changed: review it, decide again with a new key |
| 409 | `{error: "key_conflict"}` | the key was used for a different decision: inspect the finding |
| 409 | `{error: "indeterminate", receipt, current_revision}` | an earlier attempt may have applied and the finding changed since: inspect it |
| 503 | `{error: "busy"}` | `state/reports.lock` is busy: retry with the SAME key |
| 500 | `{error: "receipt_unreadable"}` | the stored receipt for this key is damaged and left untouched for the owner |
| 500 | `{ok: false, message: "internal error"}` | retry with the SAME key |

The page makes one request key per decision. When a reply is lost or
retryable (no reply, 503, other 5xx) it offers **Retry**, which resends the same
key, revision and text, so the decision applies at most once. On
`stale_revision` it reloads the inbox, shows the finding again and waits for
**Reviewed** before a new decision (with a new key). Reloading the page only
reads the current state; it never resubmits. Promote is unchanged.

Safety model: it binds `127.0.0.1` by default (loopback only). Every request
needs the exact Host (below), but a client chooses its own Host header, so that
is not authentication. The per-process token is: every GET except `/` and
`/static/` (the inbox, finding bodies, the plan, run status and the page's
beacons) needs the token in an `X-Meute-Token` header, and every POST needs it
too plus the Origin check. So another local user, or anyone who can reach a
public bind, reads and changes nothing without the token.

How the page gets the token: only `/?t=<token>`, the startup link, returns the
page with the token in it. The page keeps it in the tab's `sessionStorage`,
removes `?t=` from the address bar, and sends the header on every request it
makes. A reload therefore keeps working; any other `/` gets the page without the
token, which says to open the startup link. `sessionStorage` belongs to the tab:
a tab you open yourself and point at the address needs the link again (it is
printed in the terminal), while a duplicated tab, or one the page opens, starts
with a copy and works. A tab left open across a server restart needs the link
again: the token changes each start. If the page script does not run (scripts
disabled, `app.js` failed to load), `?t=` stays in the address bar; the page then
says so, and the address should not be bookmarked or shared. No cookie is set or accepted: browsers send a
cookie to every port on the same hostname, so any other service on
`127.0.0.1` (or the bound address) would have received the token, while
`sessionStorage` belongs to this scheme, host and port only. What it does not
protect against: a script running inside the page could read the token from
storage, as it could already read it from the page itself. That is why report
text, which is untrusted, is only ever rendered as text and the
Content-Security-Policy allows no inline script. A cookie left by an older
`meute web` is ignored; it held that process's token, which no longer works. Start refuses while the fleet is
paused or a run is already going, and the runner's own quota floor still
applies. To bind off loopback, pass both `--host <addr>` and `--insecure-public`
(IPv4 only; IPv6 hosts are rejected). `<addr>` must be the specific address the
browser will use, such as a LAN or tailnet IP: wildcard binds (`0.0.0.0`, `0`,
`*`) are rejected, because the Host check would refuse every request. The
`--insecure-public` flag acknowledges that the server speaks plain HTTP with
no login: the token in the startup link and in every request header crosses
the network unencrypted, and anyone who sees them can read and triage findings **and start
fleet runs that spend your Claude/Codex quota**. A tailnet address (encrypted
by the tailnet) is the sensible way to use it from a phone.

Host rule: the server accepts only the exact bound `host:port` as the Host
header. With the default bind, browse to `127.0.0.1:<port>`; with
`--host localhost` the browser must use `localhost:<port>` (`127.0.0.1:<port>`
then returns 403); a non-loopback bind must be browsed at the same address.

Managed host runs (`meute managed-run`, `install-timers --managed-host`) and
their token-protected API for the Paseo plugin are described in
[docs/managed-api.md](docs/managed-api.md): threat model, credentials
(`meute managed-token`), recovery and the error-code reference. See
[Managed run operations](docs/MANAGED-RUN-OPERATIONS.md) for backup, upgrades
and rollback.

An authenticated gateway can use the separate managed Fleet listener:

```sh
meute web --port 8643 --fleet-finding 'repo/report#1'
```

It binds to `127.0.0.1`. Restrict access to the listener to the gateway
trust domain and authorize each request at the gateway. Its GET routes are
`/`, `/static/fleet.js`, `/api/fleet/status`, and the exact finding URL
(`/fleet/finding/repo/report/1` in this example).
The status is the serving process's controller observation. It includes
staged queue counts and the configured finding reference. The finding opens
as plain text from a regular report of up to 4 MiB. This listener has no
token by design (it refuses the inbox's token header and its old
`meute_t_<port>` cookie): the gateway is
its authentication, so anything that can reach the loopback port past the
gateway can read that one finding and the status. Continue to use
`meute web` for interactive triage and run controls.

To keep the page up without a terminal, install the user unit in
`contrib/systemd/meute-web.service` (its header has the three commands). It
listens on 127.0.0.1 only, and the access token it prints to the journal changes
on every start: `journalctl --user -u meute-web -n 3 -o cat`. It is separate from
the managed API listener (`meute web --paseo-managed-credentials`), which has
its own unit and no browser page.

Known limitation: if a scheduled timer finishes the same staged item between
the page's pending check (a `lib/manifest.py` subprocess) and `run.sh` taking
its lock -- a window of tens to hundreds of milliseconds -- one duplicate
read-only run can occur. Closing it needs a `run.sh` change, so it is accepted.

Browsers mark requests another site starts (an `<img>`, a no-cors fetch) with
`Sec-Fetch-Site: cross-site` or `same-site`; the server refuses those with 403
on every route, so a web page cannot make it run `meute plan` scans. A second
`meute web` on a busy port exits with `meute web: port <p> is already in use`.

## Choosing repos

`meute repos`, the web page's **Repos** tab (`meute web`) and the Paseo plugin show the
same list: every repo is **in scope**, **off** (configured, resting) or **not added**.

```sh
meute repos                          # the list, and how often each repo gets a run
meute repos --github                 # also your GitHub repos that have no checkout here
meute repos off old-app              # rest it; its settings and reports stay
meute repos on old-app
meute repos add ~/src/new-app --spec "What it is, in one line"
meute repos add you/far-repo --spec "What it is"     # no checkout needed
meute repos fit 2                    # which repos to keep for a run every 2 weeks
meute repos fit 2 --apply
meute repos review far-repo --task audit-security    # one report now
```

One timer fire runs one item. Adding repos therefore does not raise the weekly cost;
it lengthens the wait for each repo. The list shows that wait, what a run has cost on
average, and whether the timers or the weekly ceiling is the limit. `fit` keeps the
most recently active repos that get a run within the weeks you name. It only
suggests until you add `--apply`, and never adds a repo.

For a GitHub repo with no checkout, meute keeps its own clone under
`state/checkouts/` and refreshes it before each run. Listing GitHub repos needs
`scan.account` or `meute web --gh-account LOGIN`. A review here is a report on the
whole repo, not on a pull request. **Review now** in the page and plugin also needs
managed starts enabled (`state/fleet-writes.enabled`).

Changes go to `repos.local.yaml` only, keep your comments, leave a `.bak` and are
logged in `state/scope-changes.log`. A Paseo token needs the `repos` scope to make them.

## Quota gates

"Quota" is your plan's rolling 5-hour and weekly allowance, not a dollar budget.
Scheduled chores must never eat the window you wanted for interactive work —
that is the one constraint the whole design is shaped around. A run has to
clear **two** gates, and they answer different questions:

| Gate | Answers | Reads |
|---|---|---|
| subscription | *is there room in the pool I share with the fleet?* | the plan's own 5h/7d windows, snapshotted by the status line (Claude) or a probe (Codex) |
| self-budget | *has the fleet taken its agreed share this week?* | meute's own `state/log` against `policy.weekly_cost_usd` |

### The subscription gate

Quota is per engine: Claude's pool and Codex's pool are measured separately,
and the runner probes each candidate's engine while selecting, so a fleet that
mixes engines does not stall on the first entry whose engine cannot be measured.

#### Claude

Nothing on the CLI reports the balance (`claude auth status --json` gives the
plan tier, not the pools) — but the JSON Claude Code feeds its **status line**
does, for Pro/Max seats: `rate_limits.five_hour` and `rate_limits.seven_day`,
each with `used_percentage` and `resets_at`. So the source is a wrapper that
snapshots those fields every time you work interactively, which is exactly
when they change:

```sh
./bin/meute install-statusline
```

That puts `contrib/statusline-capture.sh` in front of whatever status line you
already have (kept verbatim as its argument; backup in
`settings.json.meute-bak`), and from the next turn on `state/rate-limits.json`
holds the real windows. `bin/quota.sh --engine claude --with-source` reads it
through `contrib/quota-subscription.sh`, reporting the **scarcer** of the two
pools. Below `policy.quota_floor_percent` the runner declines. A window whose
`resets_at` has passed counts as fresh — the fleet runs at 03:17, long after
your last session, and refusing until you next open one would idle it exactly
when the capacity is going spare; the 429 auto-pause is the backstop.

Until you install it the probe answers from a **stub returning 100**, and both
`meute status` and `meute doctor` say so in as many words. Every log line
records which source answered:

```
quota=100:stub                     ← the gate measures nothing yet
quota=61:quota-subscription.sh     ← the gate is real
```

Other Claude sources, in precedence order — an explicit `MEUTE_CLAUDE_QUOTA_CMD`
(`MEUTE_QUOTA_CMD` is its legacy alias) wins over the snapshot, which wins over
`state/quota-override`, which wins over the stub:

```sh
MEUTE_CLAUDE_QUOTA_CMD='my-probe --percent' ./bin/run.sh daily   # any command printing 0-100
echo 45 > state/quota-override                                   # or pin it by hand
MEUTE_CLAUDE_QUOTA_CMD='contrib/quota-llm-usage-tracker.sh' ./bin/run.sh daily  # llm-usage-tracker, if you run it
```

**A configured source that fails makes the runner decline the slot.** It does
not fall back to the stub — falling back would silently disable the gate at
exactly the moment you asked for it. Fail closed, always. That includes a
`state/rate-limits.json` that exists but cannot be read.

**Probes run bounded, with errexit on.** Each configured probe command runs
under `timeout 30` in `bash -Eeuo pipefail`, so a hung probe declines the slot
instead of stalling the fire. Because errexit is on, a probe whose earlier
command fails now declines even if its last command prints a value
(`false; echo 50` declines; before, it reported 50). This is a deliberate
fail-closed behaviour change: write probes so every command succeeds, or chain
them with `&&` or `||` where a failure is expected.

#### Codex

Codex has no built-in balance source, and none of the Claude sources — the
snapshot, the override, the stub — is ever presented as a Codex balance. Codex
jobs run only when `MEUTE_CODEX_QUOTA_CMD` names a probe; otherwise they decline:

```sh
MEUTE_CODEX_QUOTA_CMD='my-probe --percent' ./bin/run.sh daily
./bin/quota.sh --engine codex --with-source     # what the runner will see
```

The probe must be a trusted local command that prints one integer 0-100 — the
real remaining ChatGPT/Codex percentage. Do not point it at a constant
`echo 100` merely to enable Codex jobs: that defeats the human-quota protection
the gate exists for. The timers read the user session's environment, so
persist the variable there rather than in the repository —
`~/.config/environment.d/meute.conf` with one `MEUTE_CODEX_QUOTA_CMD=...` line
is read by `systemd --user` at login. `install-timers` does not do this for you.

### The self-budget gate

Declare a ceiling in the manifest and it applies with no environment at all:

```yaml
policy:
  weekly_cost_usd: AMOUNT  # or weekly_runs: COUNT — one or the other
```

`AMOUNT` and `COUNT` are placeholders: put your own number there.

Cost per run scales with repo size far more than with task type, so a ceiling
calibrated on your smallest repo will trip mid-week. `meute status` shows the
week's burn against the ceiling. The floor does not apply here: the ceiling is
already meute's allocation, so exhausted means 0 and 0 is what stops it.

`meute budget set --weekly-cost AMOUNT` (or `--weekly-runs COUNT`) writes the ceiling
for you. With no `repos.local.yaml` yet it creates one as a copy of `repos.yaml`
(owner-only, gitignored) and puts the ceiling in it; `repos.yaml` is never written. An
existing `repos.local.yaml` is edited in place and the old one is kept as
`repos.local.yaml.bak`. `MEUTE_MANIFEST` pointing at `repos.yaml` is still refused.

#### Limit Codex launches independently

Codex reports no dollar cost to Meute. Set the fleet's reported cost ceiling
and the Codex launch limit separately. For example, with illustrative values:

```sh
meute budget set --weekly-cost 20          # fleet cost reported by Claude, in USD
meute budget set --weekly-codex-runs 5     # up to five Codex launches per week
meute budget show                          # both limits, usage and reset time
```

Use `--weekly-codex-runs 0` to pause Codex or `--weekly-codex-runs unlimited`
to remove its cap. The Codex setting accepts integers from 0 to 2147483647.
Changes use the same private manifest, backup and audit log as other budget
edits. To avoid overwriting a concurrent edit, pass `--expect codex:5` or
`--expect none` for the Codex setting. The corresponding manifest key is
`policy.weekly_codex_runs`. An omitted or null key disables the limit.

The fleet ceiling still gates **all** launches. Changing it from dollars to
`--weekly-runs` replaces the dollar ceiling and preserves the Codex limit.
Codex also needs its own quota probe. The web Run tab displays configured
Codex usage alongside spend. Use the CLI to change this limit.

`meute status` shows reservations against the limit for the current budget
week. The runner shares one count across slots, tasks and review stages in
this checkout. A forced selection or engine override must also fit. At the
limit, normal rotation skips Codex and can still select Claude.

With the limit enabled, Meute reserves one launch immediately before invoking
Codex or its container. Dry runs and failures before reservation (such as
a failed login check) use no slots. Container startup failures count.
A failed launch, interruption or retry after reservation still counts.
This limits attempts, not their duration or cost. The runner appends one
timestamp per reservation to `state/codex-runs`. Preserve this file with
the rest of the state. A missing file starts at zero, and attempts made
while the limit was disabled are never backfilled. An unreadable or malformed
record blocks Codex until repaired. A timestamp in the future blocks
Codex until the clock catches up or the record is corrected.

#### When the budget week resets

By default the "week" is the ISO week (`%G-%V`) of the host's local date: it
turns over Monday 00:00. To reset at another moment, name it in the manifest:

```yaml
policy:
  week_reset: "mon 15:00 America/New_York"   # <weekday> <24h HH:MM> <IANA zone>
```

The window starts at that wall-clock moment in that zone and lasts to the same
moment a week later, so a DST change makes one window an hour shorter or longer
and never moves the reset. A reset time that a spring-forward skips happens at
the first instant after the gap. Anything that is not a weekday, a 24-hour time
and a known zone is refused with a `policy.week_reset` error, by every command
and by the self-budget adapter (which exits non-zero rather than read a full budget). With the key absent
nothing changes: ISO week, host-local, byte-for-byte.

Every reader (`meute pressure`, `meute status`, `meute budget show`, the weekly runs count, the
self-budget gate, `contrib/quota-self-budget.sh`) takes the label from
`lib/week.py`. The label keeps the `%G-%V` shape; under a rule it is the ISO week
of the local date the window *started* on, so one window has one label.

Under a rule, a row is in the current window when its own timestamp lies
between the window's start and end, whatever label it carries (a row whose
timestamp cannot be read falls back to its label). Without a rule, a row counts
when its label is this ISO week's or when the host-local date of its timestamp
falls in this ISO week, so removing the rule mid-week keeps the spend stamped under
it visible. Changing the rule mid-week therefore neither hides nor double-counts
spend: rows written earlier in the window under the ISO default still count in
it, and rows from before the window start are never pulled in by a coinciding
label. A run takes its label when it starts, so a run that
crosses the reset belongs to the window it began in. `meute budget show [--json]`
prints `window started` and `resets` (`window_start`, `resets_at`, `week_reset`
in JSON). The reset is a manifest-only setting; `meute budget set` changes
the ceiling alone.

### `meute policy` — an override that cannot be forgotten

To lower the floor or cap for a night without editing the manifest (and
remembering to put it back):

```sh
./bin/meute policy set quota_floor_percent=1 weekly_cost_usd=AMOUNT --for 8h -r "night run"
./bin/meute policy show
./bin/meute policy clear          # lift it early
MEUTE_QUOTA_FLOOR=1 ./bin/run.sh daily   # one invocation, nothing written
```

The override lives in `state/policy-override`, is read after the manifest, and
is checked by the manifest's own rules (a bad value is refused at `set`, judged
against the rows already in force; a non-finite number such as `nan` or
`inf` is refused, and a hand-edited one is ignored like an expired row). There is one weekly ceiling at a time:
setting `weekly_runs` drops a `weekly_cost_usd` row, and the reverse.
`--for` is mandatory and capped at 7 days; an expired row, or a hand-edited one
past the cap, is ignored. Every run
line carries `policy=override` while one is in force, and `status`/`doctor`
say so first. Overridable: `quota_floor_percent`, `weekly_runs`,
`weekly_cost_usd`, `community_share`, `tier3_max_in_flight`.

### `meute pause` — the gate cannot protect you from yourself

The gates read what they can measure. The snapshot is only as fresh as your
last interactive turn, a window that rolled over since then counts as fresh
whatever you have used in it, and no reading knows that you are *about* to
need the pool for something that matters. So there is a manual override:

```sh
./bin/meute pause --for 3d -r "saving the week for my own work"
./bin/meute resume        # lift it early
```

Every slot then declines, logged as `status=skipped`, before it takes the lock
or reads the manifest — and a declined run consumes none of the weekly budget.
`status` and `doctor` both lead with the pause, because a paused fleet reading
`quota 100% · ok` is how you conclude it is about to run.

**A hold always expires** (default 24h; `45m`, `6h`, `3d`, `2w`, up to a year)
and lifts itself when it does. There is deliberately no `forever`: a fleet
paused into silence is indistinguishable from a broken one, and `resume` already
says "indefinite, and I know I did it." The hold lives in `state/`, which is not
committed, so it is local to the machine that set it.

## How work is chosen

`repos.yaml` flattens into an ordered queue. Everything under `repos:` comes
before anything under `community:`, so your own projects always have first claim;
the community track runs only while it stays under `policy.community_share`
(0.20) of the week's runs. `state/cursor` remembers the last item executed per
slot and the next run resumes after it.

Each run creates a worktree on `meute/<task>-<date>`, so your working checkout is
never touched. Read-only tiers leave nothing behind. Write tiers commit to the
scratch branch and **never push** on their own — the branch is the deliverable,
and you decide what happens to it. The one exception is a host repo that sets
`push: true` and has the review stages on: the publish stage then pushes a
create-only branch and opens a DRAFT PR (see the publish stage below).

## Staging a read-only portfolio plan

`meute plan` takes a read-only inventory of every git checkout under a directory
(default: this checkout's parent), compared to the manifest. Repo identity is
`device:inode`, so a symlinked and a real-path spelling of the same tree
agree. Linked worktrees, submodules, repos with no commits yet, and repos whose
git dir lives outside the scan root are skipped. The depth limit is
`MEUTE_PLAN_MAX_DEPTH` (default 4, max 16).

```sh
./bin/meute plan                        # inventory this checkout's parent; writes nothing
./bin/meute plan /path/to/scan          # inventory a specific directory
./bin/meute plan --enqueue              # stage exactly that plan for the timers
./bin/meute plan --enqueue --allow-web  # also stage tasks that use WebSearch / WebFetch
./bin/meute plan --enqueue --only /path/to/repo  # stage just that repo; no tree walk
./bin/run.sh daily --dry-run            # see which staged item the next fire would take
```

Without `--enqueue`, the command prints what it found and exits. With it, the
plan is staged in `state/plan-queue.json` — which lists every unconfigured repo
by absolute path, and is gitignored for that reason, as is the `state/.kv.*`
scratch its bookkeeping uses — and the runner prefers it until every entry is
attempted (or found missing), then archives it and returns to the manifest.
Enrollment in `repos.local.yaml` is never a side effect.

Staging over a queue that still has unattempted items is refused: pass
`--append` to add to it (completion marks kept) or `--replace` to discard it and
its marks. `--only` checks each named path without walking the tree, reports
every bad one in one run (`rejected<TAB>path<TAB>reason` on stdout) and stages
nothing; with `--skip-invalid` it stages the good ones and exits 3. Each repo's
root-commit identity is cached in `state/plan-cache` by path and HEAD, so an
unchanged repository costs one `rev-parse`; deleting the file is always safe.
`--only` dedups against enrolled repos, the other named paths, and copies a
previous scan recorded in that cache.

A scan usually finds the same repository more than once — scratch clones under
`output/` or `build/`, vendored upstream checkouts, a `--separate-git-dir`
checkout. `plan` keys each repository by its set of root commits (never its remote URL,
which can embed a credential; the whole set, so a repo that merged another
project's history is not mistaken for that project) and plans one copy per key. A copy of an enrolled
repository is not planned at all. Otherwise the canonical copy is the first by:
not scratch-looking (a path component such as `output`, `build`, `vendor`,
`upstream`, `tmp` or `.local-research`; the list is in `lib/plan_dedup.sh`), not
a `.git`-file checkout, fewest path components, shortest path, then byte order —
so the same tree always picks the same copy. The other copies are listed under
"Duplicates collapsed" and in `--json`'s `duplicates`, and never staged;
`--only` on one is refused with the canonical path to pass instead (or enroll
the copy to audit it separately). A copy whose HEAD commit the kept copy lacks
is *diverged*: it is kept and planned too, and listed under "Diverged copies
(kept)" and in `diverged`. A repository whose history cannot be read is listed
as skipped, with a hint (`git fsck`, a dangling alternates entry). A repository with no copies
is always kept, whatever its path looks like.

A staged plan only includes tasks whose tier tools are a subset of `Read,Grep,Glob`.
`--allow-web` adds tasks that also use `WebSearch,WebFetch` — note that this sends
queries derived from private, un-enrolled code to third parties, which is why it is
opt-in and recorded in the plan as `allow_web`. Tasks with `Bash` or any other tool
are never staged by `plan`; enroll those repositories in the manifest instead. The
runner re-validates every staged entry against the manifest on each fire and refuses
writing tiers and un-allowed web tiers even if state is hand-edited.

A staged run is read-only analysis, but it still creates a `meute/<task>-<date>`
branch and a temporary worktree in that repo (removed on exit). A killed run can
leave them behind.

`--dry-run` selects and renders without invoking an engine. It is not entirely
free of side effects: it records a vanished staged repo as missing, logs a repo
whose HEAD cannot be resolved as an error and steps past it (the cursor moves),
archives a plan whose every item has been attempted, and — as it always has —
appends a `status=skipped` log line when one of the gates before selection
declines.

`meute status` shows `staged plan: n of m attempted` when a plan is active, and
`next <slot>` reflects the plan while one is staged.

## Tiers

| Tier | What it does | Touches code |
|---|---|---|
| 1 | Tests, lint sweeps, doc regen, dependency audits — self-verifying | yes, scratch branch |
| 2 | Security audits, architecture reviews, market comparisons — reports only | no |
| 3 | Bug fixes and features, `specced: true` tickets only, 3 in flight max | yes, scratch branch |

Tier 3 (`tasks/draft-ticket.md`) must reproduce the defect with a failing test
before it may change anything. If it cannot reproduce, it changes nothing and
reports why — a run that guesses at a fix is a failed run, not a productive one.

Tier tool lists are hard availability filters: a tier-2 session has no Write tool
and physically cannot modify the repo.

Write tiers additionally get an `allowed_tools` allowlist of pre-approved command
prefixes, because `acceptEdits` alone denies shell execution — without it a
"self-verifying" task cannot run the suite it just wrote. Treat the allowlist as
a blast-radius reducer, not a sandbox: `pytest` runs test code the agent wrote
seconds ago, and on the host that code can do what you can. Only
`runtime: container` confines it.

The runner adds two commands for a claude run that may write code: `git rm`, and
`git clean -fd --` for untracked files. What such a run leaves is committed, so it
must be able to delete, and git refuses any path outside the checkout.

No list names `git diff`, `git log` or `git show`. A rule for them also approves
`--output=<path>`, which writes anywhere, even from a tier that may not edit.
Claude runs their read-only forms without a rule and refuses that option
(observed with Claude Code 2.1.332; not checked on the container image's
version). The validator refuses every git rule except `git status`, `git
ls-files` and `git rev-parse`, so delete the others from a private manifest made
earlier. It reads plain spellings only, and other commands on a list (test
runners, linters, scanners) may have output options of their own.

## Output

- `reports/<repo>/<task>-<date>.md` — the report, with a metadata header
- `state/log` — one line per invocation, including every skip
- `state/cursor` — round-robin position and lens rotation counters
- `state/scan.json` — what [`meute scan`](#scanning-open-issues-and-prs) has seen; its `last_ok` is the last successful scan, which `meute health` reads wherever HOME points
- `state/timers-armed` — when `install-timers` last ran: `meute health` counts "never fired" and "never succeeded" from it when the timer unit files are out of reach

```
2026-08-28T15:22:54-04:00	week=2026-35	slot=weekly	status=ok	kind=personal
repo=sample-repo	task=gen-tests	tier=tier1	engine=claude	auth=claude.ai/max
branch=meute/gen-tests-2026-08-28	commit=64c180d	report=reports/...	cost=0.31	turns=29	dur=263s
```

A failed run still writes a report (with the engine's stderr tail) and still
advances the cursor — a poisoned entry must not stall the whole fleet.

Nothing under `state/` or `reports/` is ever committed. The runner appends to
`state/log` after every invocation (including skipped runs), which means your
checkout is never dirty from meute. It does not push, except for the publish
stage of a host repo with both `review: true` and `push: true`.

## Task catalogue

| Task | Tier | Slot | What it does |
|---|---|---|---|
| `lint-sweep` | 1 | daily | runs the repo's **own** linter/formatter; caps the diff at 300 lines |
| `gen-tests` | 1 | weekly | writes tests, then breaks the code to prove they have teeth |
| `doc-regen` | 1 | weekly | regenerates derived docs and corrects source-backed factual errors without rewriting authored prose |
| `dep-audit` | 1 | weekly | dependency risk, sorted by whether the vulnerable path is actually reachable |
| `conventions` | 1 | weekly | conformance against the repo's **written** conventions only |
| `audit-security` | 2 | daily/weekly | security audit through one rotating lens |
| `audit-intent` | 2 | weekly | compares documented product claims with evidence at the audited commit, by explicit enrollment |
| `draft-ticket` | 3 | weekly | fixes a `specced: true` ticket, reproduction first |
| `roadmap-plan` | 2 | on request | turns a repo's own roadmap into items you approve; only `meute roadmap plan` runs it |
| `roadmap-features` | 2 | on request | researches comparable products on the web and proposes new features; only `meute roadmap discover` runs it |
| `roadmap-build` | 3 | roadmap | builds one approved roadmap item, acceptance test first; only the roadmap's driver runs it |
| `scout` / `reproduce` / `draft` | community | weekly | the contribution pipeline |

Each maintenance task has a condition under which the right answer is to change
nothing — no linter configured, neither a doc generator nor a convention-derived
reference, or no written conventions — and
the templates state that declining is a successful run. Otherwise an unattended
agent under implicit pressure to look productive finds something to do, and for
maintenance work that means a large diff nobody asked for.

### Enable an intent audit

Add `audit-intent` to the chosen repository's `tasks` list in your active
manifest. With `meute discover`, select the task by number. The default
selection leaves it off, and portfolio plans leave it out of their queues.

`repos.local.yaml` and `MEUTE_MANIFEST` select standalone manifests. In an
existing private manifest, add this declaration under its `tasks:` mapping
and keep its existing task declarations. Use the shipped read-only `tier2`
definition from `repos.yaml`.

```yaml
  audit-intent:
    tier: tier2
    template: tasks/audit-intent.md
    slots: [weekly]
    portfolio: false
```

```sh
./bin/run.sh --validate
./bin/run.sh weekly --source manifest --repo YOUR_REPO --task audit-intent --dry-run
```

The rendered prompt in `state/dry-run-prompt.md` includes the exact Git
commit the runner resolved. Free-form audits file a normal Markdown report
with unvalidated claim references. If you have État-Major progress
evidence for the same commit, you can supply a brief record with its full SHA
and evidence identifiers in the repository's private manifest `spec`. The
runner includes `spec` in every task prompt for that repository.

To compare exact claim IDs across runs, supply a version 1 JSON claim list to
an explicitly enrolled, read-only `audit-intent` task.

```sh
./bin/run.sh weekly --source manifest --repo YOUR_REPO --task audit-intent \
  --audit-claims /path/to/claims.json --strict-exit
```

The `revision` must be the full commit ID the runner resolves for the repo.
Each claim needs a tracked, repo-relative regular file `path`, a stable
`section` and `key` in lowercase hyphenated form, and a display `title`.
Optional `start_line` and `end_line` specify an inclusive range in the pinned
file. Optional `id` preserves an operator's requirement ID verbatim. IDs can
use up to 128 ASCII letters, digits, and `._:/#-`, starting with a letter or
digit. With `id` omitted, Meute derives it from the exact path, section and
key. Use `root` for unheaded source material. See the
[six-claim Meute fixture](tests/fixtures/meute-audit-claims.json) for the shape.
The list may have 1 to 25 claims and must fit in 16 KiB both before and after
normalization. The rendered audit prompt must fit in 96 KiB. Pinned audits
use the Git checkout without copying manifest `worktree_files` into it.

The Markdown report includes a versioned JSON result block and the runner's
`audit_claim_ids` status. `verified` means the exact ID set matched, including
one record per ID. A missing, duplicate, unknown or malformed result marks
the audit unverified and fails the run. You can check a saved report with
the original claim list. Older reports remain readable and replay reports
their IDs as `unvalidated`.

```sh
python3 lib/audit_intent.py verify /path/to/claims.json reports/YOUR_REPO/REPORT.md
```

## Reviewing the output — `bin/meute`

The runner produces; `bin/meute` is how you consume. The failure mode of a fleet
like this was never "the runner breaks" — it's forty unread audits rotting in
`reports/`. So reports carry triage state, and `--new` is the default view.

```sh
./bin/meute doctor              # is this deployable? checks cron's real environment
./bin/meute status              # quota, what runs next, this week, unread count
./bin/meute reports             # unread reports (--all for everything)
./bin/meute findings            # one row per FINDING — the actual unit of decision
./bin/meute show <id>           # print a report, mark it read
./bin/meute promote <id> -f 1   # finding 1 becomes a tier-3 specced ticket
./bin/meute dismiss <id> -f 2 -r false-positive -m "guarded upstream"
./bin/meute branches            # scratch branches, with what each still holds
./bin/meute branches --prune    # delete only the ones whose work is already in the base
```

A report id is its path under `reports/` without the `.md`
(`netlens-android/audit-security-2026-08-28`). Anything printed as an id can be
passed straight back in. `show` writes only the report to stdout, so
`./bin/meute show <id> | bat` works.

`promote` is the loop that makes the tier system worth having: a tier-2 audit
finds something, one command turns it into the `specced: true` ticket that tier 3
is allowed to fix. It refuses when the tier-3 in-flight cap is already reached.

The ticket's `notes` carry the finding's own text (its block in the report, up to
the first line that starts with `## `), so the build agent gets what the report
says and not a pointer to it. The cut is plain on purpose: a `## ` line inside a
fenced code block in a finding ends the copy early, because telling it from a real
heading would need fence tracking, and an unclosed fence would then let the next
report section into the ticket. It errs on the side of copying less. No model call
is made. The copy is cleaned: control characters and invisible format characters
(bidirectional overrides, zero-width characters, the tag block) are removed,
credential shapes are redacted (the same filter as reports), and `{{` / `}}` are
broken so the text cannot name a template variable. Every copied line is prefixed
with `> ` and the notes end with a closing line of their own, so a finding cannot
fake the end of the quote. The body is capped at 4000 characters (`NOTES_BODY_CAP`
in `lib/report.py`), and only its first 8000 are read before cleaning, so one huge
finding cannot stall the command; a longer finding is cut and ends with a
`[truncated: ...]` line (it gives the full cleaned length when the body was short
enough to clean whole, and says only how much was kept otherwise), and a run of
more than 8000 characters with no whitespace in it is dropped. The title, the
location and the report name that head the notes are cleaned, folded onto one
line and cut to 200, 300 and 200 characters (a longer one ends in `...`; with no
whitespace in it, it is cut hard). A `-t` title gets the same cleaning; when the
title is empty after cleaning, the ticket is titled `Finding N`. Promoting a
finding that is already promoted prints its ticket id and writes nothing; that
check reads the finding's row in `state/reports`, so it holds only while that row
exists (a dismissed or reset finding can be promoted again). Tickets written
before this change keep their old one-line notes.

### Validate feature readiness

```sh
./bin/meute readiness validate readiness.json --owner-policy owner-policy.json
```

Use two UTF-8 JSON documents. Each takes integer `version` set to `1`.

| Document | Required fields besides `version` |
| --- | --- |
| Readiness record | `repo` (enrollment name), `ref` (literal `refs/heads/…`), `base_commit` (full commit ID), `slice_id`, `intent_ref`, `plan_revision`, and `evidence` |
| Operator policy | `repo`, `slice_id`, `plan_revision`, `record_sha256`, `manifest_path`, `manifest_sha256`, `checkout`, `report_inventory`, `evidence_root`, `attested_digests`, `assessment`, `deferrals`, and `accepted_conditions` |

The record's `evidence` object has arrays for `docs`, `codemap`, `baseline`,
`acceptance`, and `audits`. Use empty arrays for missing evidence. Each supplied
reference has `ref`, `revision`, and either the lowercase `sha256` digest or a
full `git_blob` ID. An optional `command` appears in output as text.

Supply the policy from an operator-controlled path. Use the canonical absolute
paths for `manifest_path` and `checkout`, and lowercase SHA-256 digests of the
record and manifest bytes. The effective manifest is `MEUTE_MANIFEST` if set
and nonempty, otherwise `repos.local.yaml` if present, then `repos.yaml`.
`report_inventory` maps report paths relative to `reports/` to lowercase
SHA-256 digests. An empty inventory is `{}`.

Every policy field is required and no other field is accepted:

- `evidence_root`: the absolute directory evidence files are trusted from.
- `attested_digests`: SHA-256 digests of evidence files outside
  `evidence_root` that the operator vouches for. Use `[]` for none.
- `assessment`: `security` and `cleanup`, each `{"affirmed": true|false,
  "findings": {"<report id>#<n>": {"fingerprint": "<40 hex>", "applicable":
  true|false}}}`. Both must be affirmed and every finding of the repo's
  reports must be listed with its current fingerprint.
- `deferrals`: a list of `{finding, fingerprint, repo, slice_id,
  plan_revision, reason, expires_at}`. `expires_at` is a UTC timestamp
  (`…Z` or `…+00:00`) and is exclusive: at that instant the deferral has
  already expired.
- `accepted_conditions`: a list of `{condition, repo, slice_id,
  plan_revision, reason}` where `condition` is `codemap_missing` or
  `baseline_preexisting_failure`.

Blockers: every finding the assessment marks `applicable` blocks readiness,
whatever its severity, until this record clears it. Only two things clear it: a
live deferral naming the finding, its fingerprint and the record's scope, or the
finding's own `meute resolve` row together with `acceptance` or `audits`
evidence whose `fixes` name its id and fingerprint. A decision inherited from an
earlier report with the same fingerprint, and a whole-report `meute resolve`
with no per-finding row, both leave the finding open.

Reports fail closed:

- Anything unreadable or ambiguous at `reports/` or under the repo's own
  directory (a symlink, a non-directory, a permission error) is
  `report_unreadable`.
- An unreadable or non-UTF-8 path in another repo's directory might claim this
  repo, so readiness stays pending with `ignored_unreadable_paths`, and the
  paths are listed relative to `reports/` under `ignored_unreadable`. The policy
  has no field to acknowledge such a path: make it readable or remove it.
- A report is `report_malformed` when it may show a finding the inbox does not
  list. The inbox lists exactly the `### [SEVERITY] title` lines, and readiness
  accepts those only inside a `## Findings` section. Any other line naming a
  severity (`critical`, `high`, `medium`, `low`, `crit`, `med`, in any case) is
  judged by its shape:
  1. Structure. After indentation, `>` and list markers the line starts with
     `#`, `<`, `=` or a link or footnote definition; or it is underlined as a
     heading; or it holds an HTML heading tag (`<h1>` to `<h6>`) anywhere, even
     in the middle of a sentence; or it is a table row with a cell that is only
     a severity, with an optional trailing parenthesis (`| High (confirmed) |`).
     A row that opens with a pipe is checked in every cell; a row without one
     (`CRITICAL | SQL injection`) in its first cell only, because a pipe inside a
     sentence is prose. Always malformed.
  2. Title. The line starts with `[SEV]` or `(SEV, qualifier)` followed by
     anything but the word `finding`, in any emphasis and after any list
     marker, `A)` and `I.` included. Always malformed.
  3. Field or label. `Severity: High`, or running text that opens with
     `HIGH - ...` or `High: ...`. Always malformed.
  4. Reference. A list, quote or emphasis line that leads with a severity
     (`- **HIGH:** ...`, `- **LOW finding:**`), brackets one
     (`- **Finding 1 (HIGH):**`), or is bold from end to end (`**Why LOW:**`).
     Malformed only when no parsed finding in the same report has that
     severity.
  List markers include task-list boxes (`- [ ] **HIGH** x`, `- [x] HIGH x`),
  and emoji before a severity are ignored (`- **🔴 CRITICAL:** x`, `⚠️ HIGH: x`,
  `| 1 | **🔴 Critical** | x |`), so both are judged as the same line without
  them. Only Unicode categories `So` and `Sk` (emoji, dingbats, emoji
  modifiers) are dropped, not every symbol; see "Not caught" below.
  A severity in the middle of a list item or a field value
  (`- **Consequence:** ... a high-privilege account`) and in running text is
  accepted. The report templates put severities in exactly these places: the
  `Consequence`, `Why now` and `Why LOW` fields, the per-finding bullets under
  `## Verification notes`, and the `Summary`, `Coverage` and `Out-of-lens
  sightings` sections. An earlier rule refused every such line and kept about
  one clean report in five pending.
- Rule 4 is a trade-off. `- **HIGH:** second SQL injection` in a report that
  already has a parsed `[HIGH]` finding is read as a reference to it, so a
  second finding written that way, at a severity the report already lists, is
  not caught. At a severity the report does not list, it is.
- Severities are matched on a folded copy of each line: Unicode compatibility
  forms (fullwidth `ＨＩＧＨ`, `Ⅰ.`), zero-width and other format characters,
  combining marks, emoji and other symbols, and a fixed table of 33 Cyrillic and
  Greek letters drawn like the letters of the severity words (capitals
  included). No other lookalike is folded.
- A heading that holds a `[` is malformed whatever it names (`### [SEVERE] x`,
  `### [P0] x`), unless it is indented as code. Under `## Findings` every
  `###` heading must be a finding the inbox reads, except a heading starting
  with `Not ` or `No ` that holds no severity and no bracket
  (`### Not a finding: ...`). Fenced code blocks are not exempt, because the
  inbox parser does not exempt them.
- Deliberately not caught: a severity mid-sentence or after a title
  (`Note: [HIGH] SQL injection`, `SQL injection (HIGH)`); running text opening
  with a severity and no dash or colon; a rating under another field name
  (`Risk: High`); an unknown label outside a heading (`- [SEVERE] x`); a
  severity spelled with digits or spaces, or split across lines outside a
  heading; lookalikes outside that table; a severity cell after the first one
  in a table row with no leading pipe.
- This check is a best-effort shape screen, not proof that a report holds no
  unlisted finding. Readiness stays pending, never ready, whenever it flags
  anything. Not caught (each verified to leave readiness ready):
  - Symbols outside `So` and `Sk` before a severity: `• **CRITICAL:** x` (a
    `Po` bullet), `‼️ CRITICAL: x`, `→ CRITICAL: x` (`Sm`), `– **CRITICAL:** x`
    (a `Pd` dash), `1️⃣ CRITICAL: x` (keycap). These classes are not dropped
    because the pipe, colon and label rules depend on them.
  - Task boxes that are not GFM: `- [ ]HIGH x`, `- [-] HIGH x`.
  - Table cells that are more than a severity and an optional parenthesis:
    `| High: | x |`, `| High - confirmed | x |`, `| High (see a) (b) | x |`.
  - The gaps listed above: a severity with no dash or colon (`High SQL injection`)
    or no space after the colon (`Critical:SQL injection`), a bracketed
    severity mid-sentence, `Risk:`, `Priority:` and `Impact:` fields, a trailing
    `(HIGH)`, a severity in a non-first cell of a row without a leading pipe,
    lookalikes outside the 33-letter table, and a severity split across lines
    outside headings.
  - Known false positive, which fails closed: `Low | latency is the goal of this
    design` is flagged by the first-cell table rule.
- A report in another repo's directory whose front matter names this repo
  only once a byte order mark, key case, value case and quotes are set aside
  (`repo: "sample"`, `Repo: sample`) is `report_repo_mismatch`. The inbox reads
  the same file differently: it files it under the literal value or the
  directory, never under this repo, so its findings do not appear among this
  repo's. Readiness stays pending until the front matter is corrected or the
  file removed.
- A symlinked directory under `reports/` is `report_unreadable` here and is
  skipped, and named, by the inbox.

The result is versioned JSON containing individual checks and a UTC timestamp.
Exit `2` means invalid input. Exit `1` means readiness is pending: a check
names the reason. A deleted or moved branch also exits `1` and reports the
expected and observed commits. Exit `0` means ready.
The command reads local inputs, leaves runner state untouched, and never
executes commands from the record.

### Where tickets live

`promote` writes to `state/tickets.yaml`, never to `repos.yaml`. The manifest
merges both sources through the same `specced: true` gate, and a ticket id
present in both is a hard error.

The reason is narrow and worth stating: PyYAML cannot round-trip a file without
destroying its comments, and `repos.yaml` is mostly hand-written documentation.
Rather than take a dependency so a machine can rewrite hand-curated config,
machine-written state gets its own file. `repos.yaml` is yours alone.

## Dependencies

Every run works in a fresh checkout, which holds only what git tracks: no `node_modules`, no `.venv`. Engines may not install
anything, so without help the tests of such a repo cannot run, and a tier-3 ticket or roadmap item on it ends Blocked. Name the
command that makes them runnable on the repo's `repos:` entry:

```yaml
    setup:
      run: npm ci                      # one shell command
      test: npm test                   # optional: the runner runs it before each review and gives the reviewer the result
      timeout_seconds: 900             # optional, 1-3600; for run and for test, each
      env: {MY_TEST_TMPDIR: "{tmp}"}   # optional, for the tests; {tmp} is a directory they may write to, with a short path
      path: [.venv/bin]                # optional: where run put commands this host lacks
```

For Python, for example: `run: uv venv -q .venv && uv pip install -q -p .venv -e . pytest` with `path: [.venv/bin]`; the engine can
then run `pytest`. Without uv, `python3 -m venv .venv && .venv/bin/pip install -e . pytest` does the same (Debian and Ubuntu need the
`python3-venv` package for it).

- **The runner runs it, not an engine,** before every host run whose tier has a shell: tier 1, tier-3 builds, and each review and
  resolve. The engines get no new permission. A run that only reads and reports skips it.
- **It is not sandboxed.** Installing runs the packages' own install scripts, as you, with the network. Use it on repos whose
  dependencies you already install on this machine; `npm ci --ignore-scripts` is safer where it is enough.
- **`run` only ever runs your base commit's code.** A review works on a branch an engine wrote; setup runs on the base first, and the
  branch is checked out over the result. So a branch that adds a dependency is tested without it, and its review will say so: add
  the dependency yourself first.
- **It must leave no trace.** The run stops, before any engine starts, if setup fails, takes too long, leaves a file git does not
  ignore, or changes the repo's shared `.git/config` or hooks. The ticket stays, and the log line says `setup-failed` and why.
- `env` takes no credentials and nothing that steers the engine (`PATH`, `HOME`, `*_TOKEN`, ...). `path` is searched last, so it
  can add a command but never replace one of yours.
- A Codex review cannot write to the checkout. If the tests do, point them at `{tmp}` through `env`.
- `{tmp}` is `~/.cache/meute/<pid>` (`MEUTE_TESTS_TMPDIR` moves the parent), short because a Unix socket's path is limited to about
  107 bytes, and removed after the run. In a Codex review it is inside the run's own, longer, temp directory.
- **Set `test` if your tests open a socket**, a local one included. Codex's sandbox refuses them all, so a Codex reviewer can never
  see such a suite pass, and may block good work over it. With `test`, the runner runs the suite on the reviewed commit just before
  each review, outside that sandbox, and gives the reviewer the exit status and the end of the output; the report names both. A
  failing suite does not end the ticket by itself: the reviewer decides whether the change caused it. The review starts later by as
  long as your suite takes. Name one plain command that the review tier's `allowed_tools`
  covers (`npm test`, not `CI=1 npm test` or `a && b`): only such a run may a reviewer cite. If your suite is slow, run `meute install-timers` again so that the timers allow for it.
- **`test` is the one step that runs an engine's branch unsandboxed,** as you, with the network but without Meute's tokens. Claude's
  own test runs already do that in a build, a resolve or a review; leave `test` out if you do not want the runner to. It may not
  change the repo's shared `.git/config` or hooks. Before the review the runner ends what the suite left running and puts back
  every file git does not ignore. What git ignores, or `lib/artifacts.gitignore` names, stays as the suite left it (installed
  dependencies, build output, caches), and a process in a group or session of its own is not found.

Not available with `runtime: container`, whose image carries the dependencies.

## Delivering a roadmap

`meute roadmap` takes a list of items and delivers them one after another: build, review by the other engine, fixes, a
second review, a draft pull request. When you merge it, the items that waited for it start. **You approve every item before it
is built, and only you merge.**

> Tested against stub engines, a stub `gh` and a local remote. It has not run with real engines or against GitHub yet: start
> with one small item in a repo that does not matter.

**1. Set up the repo** in `repos.local.yaml`. Copy the `roadmap-plan`, `roadmap-features` and `roadmap-build` tasks from `repos.yaml` if your
manifest does not have them. `meute roadmap` names whatever is still missing.

```yaml
repos:
  - name: my-app
    path: ~/code/my-app
    spec: what it is, in a line
    repo: me/my-app            # with push: where the draft PR goes
    default_branch: main
    review: true               # required: nothing is delivered unreviewed
    # resolve_rounds: 2        # a second fix round before an item ends Blocked (default 1)
    push: true                 # false: you get a reviewed local branch, and merge it yourself
    tasks: [roadmap-plan, roadmap-features, roadmap-build]
```

If the repo's tests need installed packages, give it a [`setup:`](#dependencies) step, or every item ends Blocked. Publishing also needs the token file described under `push:`; reviewing needs both engines to have a [quota source](#quota-gates).

**2. Fill it.** Any of these only proposes items:

```sh
meute roadmap plan my-app                 # an engine reads the repo's own roadmap and splits it up
meute roadmap discover my-app             # an engine researches comparable products and proposes new features
meute roadmap import my-app TODO.md       # the open `- [ ]` lines; indented lines under one are its details
meute roadmap add my-app --title "Export as CSV" --spec "Add --csv to report. Done when: a test reads it back."
```

`discover` uses the manifest's default engine; set `engine: codex` on the `roadmap-features` task to have Codex do it with live
web search. It reads strangers' web pages, so treat its proposals as such: read an item before you approve it. Items already on the
roadmap, skipped ones included, are shown to the engine so that it does not propose them again.

**3. Approve and start.**

```sh
meute roadmap                             # read them
meute roadmap approve R-1 R-2             # or --all; `edit` changes one, `skip` leaves it out
meute roadmap install                     # once: the systemd user service that does the work
meute roadmap start                       # and later: pause (finish this step) or stop (end it now)
```

Without systemd, run `meute roadmap run` in a terminal: it works until something needs you or more quota.

What to expect:

- **The usual limits hold.** Every step is an ordinary unforced `bin/run.sh` fire for that one ticket, so `meute pause`, the
  weekly ceiling, the quota floor, the load check and `tier3_max_in_flight` all apply. When one says no, the roadmap waits,
  shows why, and tries again within 10 minutes. The daily and weekly timers never pick up a roadmap item.
- **An item waits for you** when it is proposed, blocked, or ready to merge. Others that do not depend on it go on. Up to
  `tier3_max_in_flight` drafts (blocked ones included, until you delete their branch) can wait at once.
- **`retry`** builds a blocked item again on a new branch and tells the builder why the last attempt failed. If only publishing
  failed, only publishing is repeated.
- **A merge counts once your local base branch has it,** because that is what the next item is built on. Pull it yourself, or
  use `start --sync on` to let Meute fast-forward the base branch when the checkout is clean.
- **Did you change the work before merging it,** or merge it in another pull request? Then Meute cannot see that the item is done.
  `meute roadmap deliver R-1 --pr 42` tells it. Meute asks GitHub (read-only, with your `gh` login) that the pull request is merged
  into the item's base branch; it cannot check that the work in it is this item's. It works on an item that is blocked, ready to
  merge or skipped, and cannot be undone. A caller with no GitHub login, such as the Paseo plugin, adds `--later`: the request is
  only noted, the driver checks it, and `status` shows it as waiting or refused. An item that waits for this one starts once your local base branch has the merge.
- **The delivered draft's local branch is deleted,** if it is still at the commit Meute recorded; `deliver` prints that commit. Branches on GitHub are left alone.

The state is in `state/roadmap.json`. The Meute Fleet plugin for Paseo shows and controls the same roadmap through these commands.

## Adding a task

1. Write `tasks/<name>.md`. It must define the job, stop conditions
   (file budget, scope boundaries), falsifiability requirements (concrete exploit
   payloads or run-it-then-break-it checks, never vibes), and an output contract
   naming the exact sections — including what to say when nothing was found.
2. Register it under `tasks:` in `repos.yaml` with a tier and its slots.
3. Add it to a repo's `tasks:` list.

Templates are rendered with `{{REPO_NAME}}`, `{{REPO_SPEC}}`, `{{REPO_PATH}}`,
`{{TASK}}`, `{{TIER}}`, `{{DATE}}`, `{{BRANCH}}`, `{{FILE_BUDGET}}`, `{{LENS}}`,
`{{REPORT_PATH}}`, `{{DEFAULT_BRANCH}}`, `{{ALLOWED_COMMANDS}}`, `{{UPSTREAM}}`,
`{{ETIQUETTE}}`, `{{TICKET_ID}}`, `{{TICKET_TITLE}}`, `{{TICKET_NOTES}}`.
Rendering fails loudly on an unknown placeholder.

Reports are the engine's **final message** — templates must tell it not to write
the file itself. That is what lets a read-only tier produce a report at all.

## Community track

Each allowlisted project needs `etiquette/<project>.yaml`
(see [`etiquette/example-project.yaml`](etiquette/example-project.yaml)):
`ai_policy`, `cla`, `pr_size_preference`, `comment_before_pr`. No etiquette file,
no contribution. The entry's `etiquette:` path is relative to the meute checkout,
or absolute if you keep the file elsewhere; `~` and `$VARS` are not expanded.

Three stages, each refusing work the previous one did not clear:

| Stage | Runs on | Produces |
|---|---|---|
| `scout` | any allowlisted project | ranked shortlist of issues, plus rejects with reasons |
| `reproduce` | tickets **not** yet `specced: true` | a failing test, or a verdict that it does not reproduce |
| `draft` | tickets you marked `specced: true` | a minimal fix on a local branch, plus a draft PR body |

`draft` **never pushes and never opens a PR** — it stops at the local branch and
you submit by hand.

**No stage runs `gh`.** An allowlist is a command prefix and cannot constrain
`gh`'s arguments, so the runner makes the GitHub calls itself, with a fixed
script (`lib/gh_community.py`) and your host `gh` login, before the engine starts:

- `scout` gets the project's open issues, open and closed pull requests (newest
  500 closed) and labels as files in its worktree, and only `Read`, `Grep` and
  `Glob`. Its report records what was collected. Pull requests are linked to
  issues by `#N` in their titles and bodies only.
- `reproduce` and `draft` get the ticket's issue, and the pull requests that
  mention it, quoted in the prompt. A ticket whose `id` is not an issue number
  (one made by `meute promote`, say), or an entry with no `repo:`, runs on the
  ticket's title and notes alone; the prompt and the journal say so. An id that
  looks like a mistyped issue number (`#7`, a URL) fails instead.

If a `gh` call needed for this fails, no engine starts. The validator refuses
`allowed_tools` rules for `gh` and unrestricted `Bash`. That check catches the
plain spellings and old manifests; it does not detect another pattern or a
script that ends up calling `gh`.

A private manifest is standalone, so one made before this change fails
validation until you copy the current definitions from `repos.yaml`: the
`verify_and_install` list, the `tier2-scout` tier, and the `reproduce` and
`draft` tasks. A `repos:` entry that lists `scout` also needs `repo: owner/name`
now, or drop the task; `meute discover` no longer offers it. Run `./bin/run.sh --validate`, then re-run
`./bin/meute install-timers` if you use timers.

`reproduce` and `draft` run the project's own code. On the host that code can do
anything you can, including running `gh`; only `runtime: container` confines it.

Flipping a ticket to `specced: true` after reading the reproduce report is a
deliberate manual step. Contributing to someone else's project should not be
something that happens while you are asleep.

### Findings, not reports

A report is a row; a decision is made per finding. An audit that turns up a
CRITICAL and two HIGHs is three decisions, and acting on one must not hide the
other two — which is exactly what report-level state did.

`meute findings` lists them grouped by repo, most severe first inside each group,
because three findings in one codebase cost less to review than three context
switches. A report closes only once every finding in it has a decision.

Dismissing takes a reason from a fixed set — `false-positive`, `wont-fix`,
`out-of-scope`, `duplicate`, `too-large`, `other` — plus optional free text. The
enum is not bureaucracy: it is the only signal for which audit lens to retire.
Twenty-eight dismissals tell you nothing if they are all free text, but twenty-
eight `false-positive` under one lens says stop running it.

### Pruning scratch branches

Tier-1 tasks commit to a branch and nothing deletes it, so unreviewed lint sweeps
and doc regens accumulate. `--prune` removes only branches that add nothing their
base lacks, and reports the rest with a line count so you can look before
deciding.

The check is content-based on purpose. Squash-merge — the normal way these land —
rewrites the commit, so the branch is not an ancestor of the base and
`git branch --merged` will never list it, however completely its work was
absorbed. Asking "does this branch add any line the base lacks" is the only
question with a reliable answer.

### `autonomous_agents` — the gate that matters

Set it in the etiquette file. Some projects welcome AI-assisted contributions
from a human but forbid agent-authored ones — ripgrep's `AI_POLICY.md` says
exactly that. With `autonomous_agents: banned`, the queue builder refuses every
contribution stage for that project and leaves only scouting. It is enforced in
code, not in prompt text.

Clone the project yourself before adding it; every stage runs in a worktree of
that clone.

## Container runtime and run flags

> **Unverified end to end (host checked 2026-12-18).** A `runtime: container`
> dispatch needs pieces that are not in this repository:
>
> - always: a pinned `agent-<name>` image whose digest `meute image bump` has
>   recorded;
> - for `network: proxied` runs: a podman network `atelier-internal` and a
>   running egress proxy container `atelier-egress`;
> - for Claude, which must use `network: proxied`: a podman secret
>   `atelier-claude-token`.
>
> None of them was present on the maintainer's host when it was checked. The
> runner refuses a run that lacks one (no pin, digest mismatch, no proxy or
> proxy address, missing secret, a Claude entry that is not proxied). What
> phases 2a and 2b measured is recorded in PRP-004. No review or publish stage
> runs in a container. Do not set `runtime: container` until these exist:
> it is opt-in and `host` is the default.

A repo with `runtime: container` runs its tasks in an Atelier image pinned by
tag and digest (see the commented example in `repos.yaml`). It is
opt-in: the default is `host`. The runner asserts the digest before every
dispatch, so a rebuilt image is a step-over, not a silent change.

```sh
./bin/meute image bump <repo>        # record the digest podman has for image.tag, into repos.local.yaml
./bin/meute container probe <repo>   # start the pinned image over a clone of the default branch
                                     # and report uid, capabilities, /work, /out and the network
./bin/run.sh daily --runtime host|container   # override the manifest's runtime for one run
```

Claude in a container authenticates only through the `atelier-claude-token`
podman secret; if it is missing the run is refused, with no fallback. Design,
contract and open items: `docs/prp/PRP-004-container-review-publish.md`.
`auto_merge: true` is rejected by validation: meute never merges. `push:` (off
by default; a `repos:` entry with `repo: owner/name` only) lets a reviewed-and-approved
tier-3 branch be published as a DRAFT pull request, see the publish stage below.
`review:` (a `repos:` entry only; a `community:` entry rejects it) is off by
default, and a manifest that never sets it true behaves as before. When true, a
tier-3 build (a `requires_specced_ticket` task on a tier that writes code) that finished ok and committed
writes one `state/stages` row (`stage=review`, branch, base, build report,
engine) and leaves the ticket queued instead of retiring it. No row is written
when the build committed nothing, when its engine did not finish ok (the ticket
is rebuilt). When the branch tip is not the commit the run made, or the row
does not read back as written, the entry is logged as an error
(`review-row-skipped:` or `review-row-failed:`) and the ticket stays queued;
it is not retired. `mark-delivered` moves a retired machine ticket's row to
`done`. The next fire runs the ticket's review (see below). To undo, set
`review: false` and delete the ticket's line from `state/stages`. `review: true` is refused at validation
unless a `tier3-review` tier exists, no `community:` entry shares the repo's
name (rows are keyed `<name>/<ticket>`), and none of the repo's ticket ids
contains a control character or a backslash.

With `review: true` a ticket advances one stage per fire (PRP-004 section 4.3),
on `runtime: host` repos: `review` by the engine that did NOT build it, then,
on `changes`, `resolve` by the builder and a second review in a new session, which also sees the first review's findings and the builder's answers. By default that is the only round. `resolve_rounds: 2` on the repo (1 or 2; nothing higher is accepted) lets a second review that says `changes` send the branch back once more: `resolve-2`, then `review-3` by the reviewing engine, which sees both earlier reviews and is the last. A repo pays for it only when the second review asks: one more run of each engine, under the same hold, budget, quota, load and cap gates as any stage. Turning it off while a ticket waits at `resolve-2` ends that ticket Blocked; a ticket already at `review-3` still gets its review. Before going back to an older Meute, let second rounds finish (or delete their lines from `state/stages`): it does not know these stage names and refuses to build a queue. The
reviewer is told to try to break the change and to run the repo's tests; its
verdict is read by `lib/report.py verdict` (strict: the message must end with
the one verdict block), and it only stands if the report also cites a test run
(a `## Test evidence` section, `lib/report.py evidence`). An `approve` ends the
ticket in `done` (`push:` off) or moves it to the publish stage (`push: true`); reject, no verdict, no evidence, a failed review or login, a
moved branch and a `changes` with no round left end it `done` with a Blocked note in the
report and no PR. A review engine below the quota floor, or a 429 (which sets
the 24 h hold), leaves the ticket waiting; `--engine` cannot change which
engine reviews. A hand-written ticket stays `specced: true` after `done` until you flip it.
A stage on a `runtime: container` repo is aborted; demotion is not built.

The publish stage (PRP-004 phase 5; host repos; stub-tested only, never run against
real GitHub) runs no engine. Only a repo whose manifest says `push: true` gets one, and
only after an `approve` with cited test evidence. It asserts the branch tip is still
the commit the reviewer judged, freezes that commit, and hands it to `lib/publish.sh`:
a create-only push to `https://github.com/<repo>.git` (the manifest's `repo:`, never
`git remote`) and a draft PR with one checks snapshot (`pending|pass|fail|none`; `none`
is "no CI, not mergeable"). It never merges. The credential is a token file, one line,
mode 0600, yours: `MEUTE_PUBLISH_TOKEN_FILE`, default `~/.config/meute/publish-token`.
It is handed to the publish subshell as `GH_TOKEN`, never in argv, the log or a report,
and there is no fallback to your own `gh` login: no file, no publish (the entry is
logged and retried). A fine-grained token limited to the `push: true` repos is the
intended scope. A failed publish keeps the row at `publish` and a rerun resumes.
`meute prs [--refresh]` lists `state/prs` (`--refresh` re-reads state and checks with
your own `gh`, read-only), `meute status` counts them, and `meute branches --prune`
deletes a local branch whose recorded PR is merged.
`meute results [--json] [--limit N]` is the read-only view of every tier-3 ticket: stage,
review verdict, reviewed head, branch, draft PR and its last checks snapshot, from
`state/stages`, `state/prs` and `state/log` (no `gh`, no model). Text output shows the current
stage for active tickets and the recorded outcome (`blocked`, `approved` or `published`) for
finished tickets. The head is abbreviated to 12 characters. For a draft PR, use
`meute prs --refresh` to request updated checks for open PRs still at the recorded head.
The full `--json` document includes both stage and outcome and is also served
by the managed API at `GET results`; see [docs/managed-api.md](docs/managed-api.md#results).

Other `run.sh` flags not described elsewhere: `--ignore-load` skips the host
load check for a forced run (disk is always checked; thresholds are
`policy.max_load_per_cpu`, default 2.0, and `policy.min_free_mb`, default 512;
0 disables either), and `--record-evidence` with `--product-task` records one
read-only run for `meute evidence export`.

## Engines

`--engine codex` swaps `claude -p` for `codex exec` with equivalent semantics:
read-only tiers map to `-s read-only`, write tiers to `-s workspace-write` on
the host and `-s danger-full-access` inside a container, where the container is
the boundary, and the final message is read from `-o` rather than a JSON envelope. Set
`MEUTE_CODEX_MODEL` to pin a model. Codex previews and reports use
`codex-default` or `codex-override` to describe how the CLI selects the model.
The preview shows the requested sandbox. A dry run cannot verify enforcement.

Both engines get the prompt on stdin, on the host and in a container
(`podman run -i`), so it is not on the engine's or podman's command line. If
`MEUTE_PODMAN` names a wrapper, it must pass stdin through to `podman run`
unchanged: one that closes it fails the run, and one that reads part of it
hands the engine a cut-off prompt that can still look like a successful run.
Neither that nor the default `distrobox-host-exec` route has been tried; the
next section is how to try it. An
empty rendered prompt is refused rather than run. For either engine, the short-lived step that
renders the template still takes those values as arguments.

### Checking the stdin route (refs #51)

Two steps, the first needs no credential. Both are the owner's to run and to
judge: #51 was closed on 2026-12-17, and nothing here reopens it, writes a
state marker, or adds a command.

**Step 1: does the wrapper pass the prompt through?** Run from the repo root,
with `IMAGE` exported as the `image.tag` of any pinned image on this host (the
command stops at once if it is unset, and never overwrites it). It sends a
fixed, synthetic prompt of about 70 KB (awkward first line, no real content)
through the same podman the runner resolves (`MEUTE_PODMAN`, else
`distrobox-host-exec podman` inside a container, else `podman`) with the
runner's `run -i` flags and no network, and has the image count and hash what
arrives. It runs `sh`, `cat`, `wc` and `sha256sum` in the image, not an engine,
so it holds no credential.

<!-- stdin-passthrough:begin -->
```sh
( . lib/container.sh; read -ra P <<< "$(podman_cmd)"
  : "${IMAGE:?export IMAGE as the image.tag of a pinned image}"
  f="$(mktemp)"; trap 'rm -f "$f"' EXIT
  { printf -- '--not-a-flag "quoted" $(not run) `nor this`\n\n'
    head -c 70000 /dev/zero | tr '\0' 'x'; printf '\nLAST-LINE-OF-PROMPT\n'; } > "$f"
  want="$(wc -c < "$f") bytes sha256 $(sha256sum < "$f" | cut -d' ' -f1)"
  rc=0
  got="$(timeout 120 "${P[@]}" run --rm -i --detach-keys= --init --pull=never --network=none \
    --read-only --tmpfs /tmp --cap-drop=ALL --security-opt=no-new-privileges \
    --userns=keep-id:uid=1000,gid=1000 --entrypoint sh "$IMAGE" \
    -c 'cd /tmp && cat > p && echo "$(wc -c < p) bytes sha256 $(sha256sum < p | cut -d" " -f1)"' < "$f")" || rc=$?
  [ "$rc" = 0 ] || { echo "podman run failed (exit $rc): no passthrough result, check IMAGE and podman"; exit 1; }
  echo "local: $want"; echo "image: $got"
  [ "$got" = "$want" ] && echo "wrapper passthrough ok" || { echo "wrapper passthrough FAILED"; false; } )
```
<!-- stdin-passthrough:end -->

The two lines carry the same count and hash, and the last line printed is
`wrapper passthrough ok`. That proves the wrapper hands the bytes through
unchanged, at a size above a 64 KiB pipe buffer. It does not prove that
`claude` or `codex` reads stdin to the end: it is not "stdin verified". A
wrapper that closes stdin, or reads part of it, shows a different count or
hash and ends in `wrapper passthrough FAILED`. If podman itself fails (for
example the image is not on this host), it says `podman run failed` instead: that
is not a passthrough result either way.

**Step 2: does a real engine read all of it?** One real run in the pinned
image, with the engine's credential (the claude podman secret or the codex
volume), over a prompt of the same size whose last line is a canary the engine
can only know by reading to the end. For example, with a throwaway read-only
task: a template under `tasks/` that is about 70 KB of filler (a long
HTML comment) and ends with a line that asks the engine to quote the line
`CANARY-` followed by a random string. Enroll it in `repos.local.yaml` in both
places ("Adding a task" above): define it under the top-level `tasks:` mapping
(`tier: tier2`, `template: tasks/YOUR_CANARY_TASK.md`, `slots: [daily]`), and
add its name to `YOUR_REPO`'s own `tasks:` list. A task that is defined but not
listed under the repo is never queued, so the run below finds nothing to do.
Then run:

```sh
./bin/run.sh daily --source manifest --repo YOUR_REPO --task YOUR_CANARY_TASK --runtime container
```

If the report quotes the canary line, the engine got the whole prompt through
the real route. Delete the template and both entries afterwards; none belongs
in a commit. The run itself is not scripted and is not exercised by any test.

Closing #51 was a judgment made by hand on 2026-12-17; step 2 has not been
recorded for either engine. Run it for each engine you rely on. Nothing in
meute reopens #51 or records the result.
