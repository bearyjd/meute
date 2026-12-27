# Feature roadmap

What to build next, and in which order. It joins the open work in [ROADMAP.md](ROADMAP.md) with the gaps found in
[COMPETITIVE-LANDSCAPE.md](COMPETITIVE-LANDSCAPE.md). Rules that no item may break: Meute never merges, a human approves
what is built, it runs on your own subscriptions, and there is no hosted service.

An open box is something Meute can build itself, in this order:

```sh
meute roadmap import <this repo's name in your manifest> docs/FEATURE-ROADMAP.md
```

The import only proposes. Read each item, then approve, edit or skip it. A plain bullet needs a person first.

## First, by hand

Every box below is built by a pipeline that has only run against stub engines and a stub GitHub. So before anything else:

- **Pilot the pipeline once for real.** One small item, one unimportant repo, real engines, `push: false`; then the same
  with `push: true` and a token limited to that repo (PRP-004 phases 4 and 5).
- **Give Codex a quota source.** Without `MEUTE_CODEX_QUOTA_CMD` the reviewing engine has no reading, and an item waits at
  review (PRP-004 phase 3 and section 8).
- **Check issue #90** line by line against #104 and #106, then close it.
- **Set the `meute pressure` thresholds.** They decide PRP-002, and with it the remaining PRP-003 screens.

## Now: less work for the person who reviews

- [ ] A draft PR opens with a reviewer's brief
  Write the PR body from what the runner recorded: the ticket text, the review verdict, the test commands with their
  exit status, what the build report lists as risk or blocked, and the reviewed commit. Never from a model's summary alone.
  Leave the push and the PR's draft state alone.
  Done when: a fixture whose review cites a failing or missing test shows it as failing or missing, and never as passed;
  text from a report cannot close the section it sits in.
  Seen in: GitHub Copilot PR summaries, PR-Agent. Size S.
- [ ] `meute status` says when a quota-blocked engine can run again
  Show the window that blocks, its reset time when the source reports one, and the age of the reading. The gates stay as they are.
  Done when: a fresh Claude snapshot shows its window and reset time; a stale or percentage-only reading shows no reset time.
  Seen in: CodexBar. Size S.
- [ ] A minimum time between runs of one task on one repo
  An optional `min_days:` on a repo or task. An entry that succeeded more recently is stepped over, like the quota floor does,
  so the next repo gets the slot. A failed run does not count.
  Done when: with `min_days: 7` a task that succeeded yesterday is passed over without an engine call while another repo runs.
  Seen in: Renovate schedules. Size S.
- [ ] Review rules for the paths a change touches
  Optional `review_rules:` in the owner's manifest: a path pattern and a text. The review stage adds the matching ones to the
  reviewer's prompt and the report names them. Rules come from the manifest, never from the branch under review.
  Done when: a change under `migrations/` gets the migrations rule and a docs-only change does not.
  Seen in: CodeRabbit path instructions. Size S.
- [ ] A per-repo limit on drafts that wait for you
  An optional `max_drafts:` per repo beside `policy.tier3_max_in_flight`. `meute status` and `meute roadmap` name the limit
  that is in the way and the drafts that fill it.
  Done when: a repo at its limit is passed over while another repo builds, and merging one draft frees the slot.
  Seen in: Renovate and Dependabot PR limits. Size M.
- [ ] A GitHub issue becomes a proposed roadmap item
  `meute roadmap import-issue REPO NUMBER`, through the existing `gh` collector. Keep the issue's number and a hash of the text
  that was read. The issue's text is untrusted and is quoted as such.
  Done when: importing an issue twice makes one item, and approving it after the issue was edited is refused.
  Seen in: OpenHands, Claude Code GitHub Action. Size M.

## Next: stronger evidence, and drafts that do not rot

- [ ] Your own acceptance commands decide, at the reviewed commit
  Optional `accept:` commands per repo in the owner's manifest. The runner, not a model, runs them on the reviewed head before
  publish and records command, exit status and commit.
  Done when: a non-zero exit blocks publishing although the reviewer approved, and a moved head needs a new run.
  Seen in: Factory validation, CodeRabbit pre-merge checks. Size M.
- [ ] The checks of open drafts are refreshed on a timer
  Do what `meute prs --refresh` does, hourly and read-only, and alert once when a draft's checks turn red.
  Done when: two passes over one red draft send one alert, and a `gh` failure leaves the ledger as it was.
  Seen in: ROADMAP.md, PRP-004 phase 5 "not built". Size S.
- [ ] One approved follow-up on a published draft
  From a red check or a review comment, propose one roadmap item that continues the draft. It needs approval, goes through the
  second engine again, and the push refuses a head that is not the one reviewed. The PR stays a draft.
  Done when: a red check alone starts nothing, an approved follow-up runs once, and a remote head that moved stops the push.
  Needs: the refreshed checks, and the pilot with `push: true`. Seen in: Agent Orchestrator, Sourcegraph. Size L.
- [ ] Forecast against what an item really used
  Per roadmap item: the forecast, and the cost each engine reported for build, review and resolve. Unknown stays unknown.
  Done when: an item built by Claude and reviewed by Codex shows both, and a run without a cost is left out of the average.
  Needs: the repo picker's forecast. Seen in: ccusage. Size M.
- [ ] Import an OpenSpec change as proposed items
  One format first. Keep each task's identity, so a second import updates a proposal and never an item that was approved.
  Done when: importing twice adds nothing, and a changed task shows as changed and needs approval again.
  Seen in: OpenSpec, GitHub Spec Kit. Size M.
- [ ] Take over a blocked item by hand
  `meute roadmap take R-n` prints the repo, branch, last failure and the command to open it, and keeps the driver off the item
  until `give-back` or `skip`.
  Done when: a taken item is never started by the driver, and an item that is running cannot be taken.
  Seen in: workmux, Agent Orchestrator. Size M.

## Later: only with evidence that it is needed

- **Canary campaigns.** One change, one repo first, then the rest after its merge and a second approval. Worth it once the
  same change has been wanted in several repos a few times. Seen in: Sourcegraph Agentic Batch Changes. Size L.
- **Codemod previews.** Run a pinned recipe over a campaign's repos and show the patches before any model runs. Needs
  campaigns. Seen in: OpenRewrite, Moderne. Size M.
- **Proposals from GitHub activity.** A merged PR or a new issue proposes a follow-up at the next scan. Needs the issue import. Size M.
- **Parallel read-only runs.** Only if `meute pressure` shows that waiting for a slot, and not your own time, is the limit. Size L.
- **Review stages in containers, and demotion.** PRP-004; after the host pilot. Size L.

## Not planned

- **Merging, or taking a PR out of draft.** The merge is your release decision and what moves the roadmap on.
- **Falling back to metered API keys** when a subscription is used up. Waiting is the intended result.
- **An issue label or a webhook that starts a build.** It may propose; a person approves.
- **Retrying until a model says it is done.** One resolve and one second review, then it is yours; a repo may ask for one more of each (`resolve_rounds: 2`), and no more.
- **Dependency updates.** Renovate and Dependabot do that well.
