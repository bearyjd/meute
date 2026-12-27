# PRP-004 — Container execution, a review stage, and publishing

**Status:** Proposed; **Phase 1 built** (2026-09-22, §11); **Phase 4's dispatch slice and Phase 5's publish wiring built, stub-tested only** (see those sections; a read-only results surface over them is built too, fixture-tested only) — hardened from the 2026-09-20 "Cross-Provider Agent
Dispatch Fleet" PRP by `AUDIT.md`, then rewritten after an adversarial
review of the first draft (§12). **Phase 2's remaining blocker is the
owner's `just auth`** (§5 item 1, §8): Atelier's side is delivered —
`691e067`, `agent-base` on the host, `tests/smoke.sh` present — and what is
left is putting real credentials into the volumes, which Atelier is holding
because copying one could invalidate the owner's live token. The earlier
wording here ("blocked on Atelier producing `agent-base` and
`tests/smoke.sh`, zero commits there at filing") was true at filing and is
not now; a status line that names a blocker which has cleared is how a
document starts lying about the thing it exists to track.
**Created:** 2026-09-21
**Depends on:** PRP-001 (complete); Atelier (`../atelier-harness`, contract
in its `AUDIT.md` §3.2, §4.1–4.4, with the four changes §5 sends back)
**Blocks:** nothing — every phase leaves the host runner working with the
new path absent. Shares one measurement with PRP-002 (Phase 3 here is the
Codex population PRP-002 §0 also needs). Adds a `pr=` column PRP-003's
screens can render.
**Amends:** PRP-001 §3 step 10 ("Never push") for repos that opt in, from
Phase 5: the runner may push a **tier-3, reviewer-approved** scratch branch
and open a **draft** PR. It still never merges. PRP-001 §2's "no servers"
is unchanged for Meute; Meute gains a dependency on one long-lived process
Atelier owns (`atelier-egress`).
**Licence:** AGPL-3.0

---

## 0. Provenance — what survived the audit and what did not

The source PRP was written as a greenfield design. `AUDIT.md` measured it
against the running fleet (75 slots, 25 repos, both timers armed) and
sorted it. This document is the surviving part, in the order the
measurements dictate. Where a decision below was one of the audit's §8
items, its stated default is taken; the owner can overturn any of them
before the phase that depends on it starts.

| Source PRP | Here | Why (`AUDIT.md` §) |
|---|---|---|
| tmux `fleet` session, 2-minute `fleet-ensure` timer | dropped — `lib/timers.sh` already generates the units | 3, 4.8 |
| Pi + pi-flow as coordinator | out of the dispatcher's critical path; may return inside the container for tier 3 later | 4.6 |
| Ephemeral podman container per task | **Phase 2**, behind `runtime:` with `host` as default, on a self-contained scratch clone | 4.4, 4.5, 6 |
| One task = one PR, "merge when green" | one task = one scratch branch → one **draft** PR, tier 3 with verdict `approve` only; `auto_merge` reserved, rejected if set | 4.1 |
| Cross-provider review mandatory | mandatory **for tier 3**, enforced by the runner, after a week of observed Codex runs | 4.3, 5.2 |
| Merge gate = `gh pr checks` | kept (as built: host repos only), as a **snapshot** written into the report; zero checks = *no CI*, never green; it reports, it does not merge | 4.2 |
| Fable spec/critique gate | **Phase 7**, tier 3 only, output is a ticket the owner still flips | 4.3 |
| `plan.md` | dropped — its columns exist in `state/`; new columns added | 5.5 |
| `ATELIER_VERSION` root file | per-repo `image: {tag, digest}` in `repos.local.yaml`, written by `meute image bump` | 5.4 |
| Egress allow-list from Atelier | kept: **every engine run is `proxied`** — there is no model-free run in Meute, so Atelier's "`none` as Meute's default" is returned as a finding (§5). `none` is used only for the in-container auth preflight | 4.5, corrected by §12 |
| container-use / Dagger / docker-ce | backlog, unchanged | 3 |
| GitHub MCP in review profiles | **Phase 6**, `tasks/review.md` only, on its own read-scoped credential | 3 |
| Repo layout `scripts/dispatch/`, `pi-flow/profiles/`, `systemd/` | additions go in `lib/`, `tasks/`, `repos.local.yaml` | 7 |

## 1. Problem — the delta over PRP-001

PRP-001 runs. Three things it does not have, each anchored in its own
record:

1. **Isolation is a tool permission, not a sandbox.** PRP-001 §11: the
   allowlist is "a blast-radius reducer, not a sandbox — `pytest` executes
   test code the agent wrote seconds earlier." A tier-1 run has the host's
   network, `$HOME`, SSH keys and every other repo one `../` away. What a
   container can honestly give: egress limited to the provider and GitHub
   hosts on an allow-list, no capabilities, and a filesystem that holds
   only the scratch clone and the one credential the stage needs.
2. **There is one provider.** `state/log`: 52 of 52 engine runs are
   `engine=claude`. Codex cannot run from the timer — under the unit's
   PATH on the host `node` does not resolve, so the `codex` shim dies —
   and even where it could, `bin/quota.sh` has no Codex probe, so
   `eligible()` steps over every Codex entry. `lib/engines.sh:11` admits
   its failure shape "is not yet observed".
3. **There is no review stage and no publishing** (as filed; see Status). Tier-3 output is a
   local `meute/*` branch the owner must check out to read. PRP-003 §1
   names review capacity as the bottleneck; the one tier-3 draft in three
   weeks was reviewed by nobody but the owner.

The constraint that shaped PRP-001 still shapes this: **scheduled work must
never compete with interactive work.** Every one of the fleet's 23 declined
slots was `quota below floor`; week 2026-37 declined 41 %. Nothing here may
raise per-task quota on tiers 1 and 2.

## 2. Non-negotiables

Kept from the source PRP:

- **Rootless Podman** for the ephemeral per-task containers, off images
  Atelier publishes. Meute never builds an image, never owns a
  Containerfile.
- **One task = one discrete scratch branch**, and from Phase 5 one draft
  PR. No long-lived shared branches.
- **Cross-provider review** on the autonomous path: the engine that built
  a tier-3 branch never reviews it. The runner derives the review engine
  as the other one; nothing in the manifest, a template, or the `--engine`
  CLI override can make them equal. If the review engine is unavailable
  (quota, preflight, 429), the ticket surfaces as *review unavailable* —
  **never** a same-engine fallback.
- **The merge gate is a deterministic script**, never a model call — and
  so is the decision to open the PR (build exited 0, branch has commits,
  reviewer verdict is `approve`, repo has `push: true`).
- **Fable is reserved for the spec stage** (Phase 7). Never build, test,
  review.
- **Egress is allow-listed at the container level.** Every engine run
  goes through Atelier's `proxied` profile; nothing in Meute runs a
  container with unrestricted egress.

Changed from the source PRP:

- **The runner never merges.** "Merge when green" becomes "publish as a
  draft PR and report the checks snapshot". `auto_merge` is parsed and
  rejected if `true`; it gets its own PRP after Phase 5 has a track record.
- **The full pipeline (spec → critique → build → review → resolve) applies
  to tier 3 only.** Tiers 1 and 2 stay single-call; their review is the
  inbox.
- **No coordinator process.** A stage is one queue item; each timer fire
  advances a ticket by one stage (§4.3). pi-flow is not on the host.
- **No long-lived session.** The scheduler stays oneshot timers.

Preserved from PRP-001, restated because this PRP touches them:

- The harness is public; everything about the fleet is local
  (`repos.local.yaml`, `state/`, `reports/`).
- Machine-written state never touches hand-curated config.
  `repos.local.yaml` is the one machine-writable manifest, through
  `lib/manifest.py`'s validated, backed-up path that `discover` already
  uses.
- A decline is a successful run with a stated reason — and a decline that
  belongs to one entry steps over that entry; only a fleet-wide condition
  (quota, hold) stops the fire.
- The engine never writes a Meute state file. The runner parses the final
  message.
- Check the property the system acts on, not the one that is easiest to
  read.

## 3. Architecture

| Layer | Today | After this PRP |
|---|---|---|
| Scheduler | `meute-daily`/`meute-weekly` oneshot timers from `lib/timers.sh` | unchanged |
| Runner | `bin/run.sh`: lock, scrub, preflight, gates, queue, worktree, render, invoke, capture, report, cleanup, cursor, log | + `runtime:` dispatch; image-digest and egress-proxy checks as queue step-overs; in-container preflight; stage advance for tier 3; publish step |
| Scratch tree | linked `git worktree` under `.worktrees/` | `runtime: host`: unchanged. `runtime: container`: a self-contained clone (§4.2) mounted at `/work` |
| Execution | `claude -p` / `codex exec` on the host, cwd = worktree | or `podman run --rm` off `agent-<project>` with the clone at `/work`, one auth volume, `proxied` egress |
| Engines | `lib/engines.sh` adapters run the command | adapters build an argv; `run.sh` runs it on the host or hands it to `lib/container.sh` |
| Isolation | tier tool filter + `--allowed-tools` | the same filter, inside `--cap-drop=ALL`, allow-listed egress, no `$HOME`, one credential |
| Review | none | `tasks/review.md` on tier `tier3-review`, opposite engine, verdict parsed by `lib/report.py` |
| Publishing | none | `lib/publish.sh`: push over HTTPS with a publish-only token, draft PR, checks snapshot; as built, host repos only (publishing from a container repo is not built) |
| GitHub | `tier2-scout` read-only `gh` | + GitHub MCP in `review.md` only, on a read + PR-comment token |

The runner stays on the host. Rendering, report parsing, `worktree_files`,
cursor, log, and `commit_worktree` stay host-side. What moves into a
container: the auth preflight, the engine invocation, and the publish
step.

## 4. Schema and mechanics

This is what the source PRP wanted from `plan.md`, put where PRP-001
already keeps each concern. Everything here is "from the text" for the
phase that builds it.

### 4.1 Manifest fields

```yaml
defaults:
  runtime: host              # host | container   (CLI --runtime overrides; see rule 5)

tiers:                       # existing blocks gain one key; no other override level
  tier1:       { …existing…, network: proxied }
  tier2:       { …existing…, network: proxied }
  tier2-web:   { …existing…, runtime: host }     # WebFetch(domain:*) is a wildcard;
                                                  # a CONNECT allow-list cannot express it
  tier2-scout: { …existing…, network: proxied }
  tier3:       { …existing…, network: proxied }
  tier3-review:                                   # new; the review stage's blast radius
    description: Reads a tier-3 branch and renders a verdict. Never edits.
    tools: "Read,Grep,Glob,Bash"
    permission_mode: dontAsk
    allowed_tools: "Bash(git diff:*) Bash(git log:*) Bash(git show:*)"
    writes_code: false                            # codex gets -s read-only
    network: proxied

repos:                       # repos.local.yaml — private
  - name: netlens-android
    runtime: container
    image:
      tag: agent-netlens-android:g3f9a1c2      # Atelier's immutable tag; <project> is this name:
      digest: sha256:<64 hex>                  # asserted before every dispatch
    push: true               # Phase 5: tier-3 branches with verdict approve → draft PR
    auto_merge: false        # reserved; validation rejects true
    tickets:
      - id: NL-14
        specced: true
        engine: claude       # build engine; review engine is derived as the other
```

Rules, enforced by `lib/manifest.py validate`:

1. `image:` with both `tag` and `digest` is required when the resolved
   `runtime` is `container`; `digest` matches `^sha256:[0-9a-f]{64}$`.
   Missing → validation error, not a default.
2. `network` is a tier key only. No repo, task, or ticket override.
   `runtime: host` on a tier (`tier2-web`) wins over any repo `runtime`.
3. `push: true` is legal only under `repos:`, never `community:`, and only
   affects tier-3 branches whose review verdict is `approve`. Tier-1
   branches are never pushed by this PRP.
4. `auto_merge: true` is a validation error.
5. `--runtime container` from the CLI on a repo with no `image:` fails
   closed at run time with the same message as rule 1.
6. Per-ticket `engine:` is honoured in `expand_tickets` (ticket > task >
   repo > defaults) — `setting()` runs inside `build_entry`, which has no
   ticket in scope. A ticket's review engine is not a field; it is derived
   there too, and written into the stage entry's `engine`, because
   `eligible()` and `main` gate quota on the entry's engine.
7. Stage state lives in **`state/stages`**, a machine file keyed by
   `<repo>/<ticket>` (`stage`, `branch`, `base`, `build_report`), through
   `lib/state.sh`. It applies to hand-written and machine-written tickets
   alike; neither ticket source is modified. `expand_tickets` consults it
   and emits the ticket's next stage entry instead of a build entry.
8. A repo with no Atelier overlay pins `agent-base:g<sha>`.
9. `repo: owner/name` is required under `repos:` when `push: true`, and
   is the only source of the push URL, the `-R` for `gh`, and the
   publish-token scope test. It is never derived from `git remote`.

`meute image bump <repo>` records the current `podman image inspect`
digest for the repo's `tag` into `repos.local.yaml` through the same
validated, backed-up write path `add-repo` uses. It refuses to write
`repos.yaml`. It is the only writer of `image.digest`.

`state/log` gains `runtime=`, `image=` (12-hex digest prefix or `-`),
`stage=` (`preflight|build|review|resolve|publish|-`), `pr=` (URL or `-`).
`state/stages` and `state/prs` are added to `.gitignore` in the phase that
creates them: every `state/` file is listed there individually.

### 4.2 The scratch tree under `runtime: container`

A linked worktree's `.git` is a file pointing at
`$REPO_PATH/.git/worktrees/<name>` — a host path that does not exist
inside the container, so `git status`, `git diff` and every template's
output contract fail there. Two ways out were weighed:

- **Mount `$REPO_PATH/.git` into the container** at its host path,
  read-only. Rejected: it puts the owner's real refs, including `main`,
  inside the agent's namespace; it relabels the owner's `.git` on every
  run; and the label collides with Atelier's persistent `agent-<project>`
  container, which mounts the same project directory `:Z` with its own
  MCS category.
- **A self-contained clone.** Chosen.

Mechanics, build stage: `git clone --no-local --single-branch [--branch
<default_branch>] "$REPO_PATH" "$SCRATCH"`, then `git -C "$SCRATCH"
checkout -b meute/<task>-<date> <BASE_SHA>`. `--branch` is passed only
when the manifest's `default_branch` resolves; otherwise the clone takes
the source's `HEAD` and `BASE_SHA` is that commit, matching today's
fallback. `--no-local` is deliberate and load-bearing: a local-path clone
copies the **entire** object store — every branch, and purged history of
the kind PRP-001 §10 had to rewrite out of a public repo — whereas the
transport path honours `--single-branch` and cannot hardlink, so
relabelling the clone touches no owner inode. `BASE_SHA` is recorded in
`state/stages` as `base`. `worktree_files` are copied into the clone
exactly as into a worktree. The clone is mounted at `/work:Z`; the
owner's checkout and its `.git` are never mounted and never relabelled.

Later stages clone `--branch <branch>` from the main repo and set
`BASE_SHA` from the recorded `base`, so `cleanup()`'s empty-branch delete
(which compares the branch tip to `BASE_SHA`) never fires on a stage that
adds no commit. If the branch no longer exists in the main repo (deleted
by hand or by `meute prune`), the clone fails and the ticket goes to
`done` as *Blocked — branch missing*, with a report and `mark-delivered`.

After the run, host-side: `commit_worktree` commits inside the clone
(host user can read `container_file_t`; host uid is 1000, matching
`keep-id`). If the branch has commits, the runner imports it: `git -C
"$REPO_PATH" fetch "$SCRATCH" <branch>:<branch>`. That fetch is **refused**
when the branch is checked out in the owner's checkout or any worktree —
the expected way to read a draft today — and on a non-fast-forward. So:
before the run, `git worktree list --porcelain` is checked and an entry
whose branch is checked out is stepped over with a stated reason; after
the run, a refused fetch imports with `+<branch>:refs/meute/import/<branch>-<date>`
instead — a non-branch ref is never checked out, the `+` and the date make
a second refusal on the same branch importable too — logs
`detail=branch-imported-aside`, reports the ref under *Blocked*, and takes
the ticket to `done`: a stage must not advance onto a `branch` that lacks
the commits. Work is never left only in the clone `cleanup` removes. `tier3_in_flight`
counts `meute/*` branches and not aside refs; that is acceptable because
an aside ref is a ticket the owner already has to touch. Cost of the
clone: a pack transfer of one branch per run, recorded in §11 when first
measured. `--rm` plus the digest assert means drift is exactly one bit.

Under `runtime: host`, a stage entry re-creates its tree with `git
worktree add "$WORKTREE" "$BRANCH"` — no `-b`, and the branch-uniqueness
rename that gives a fresh build a `.2` suffix is skipped.

### 4.3 Stages as queue items

A tier-3 ticket advances one stage per timer fire. `state/stages` holds
the ticket's `stage`, `branch`, `base` and `build_report`; the queue
builder puts in-progress tickets ahead of new work in their repo's
position and exempts stage entries from `tier3_max_in_flight` — the cap
gates **new builds** only; at cap, which is the designed steady state, a
`resolve` must still be able to run on a branch that is itself one of the
counted ones. Each fire: re-create the scratch tree from `branch` (§4.2),
run the stage, record it, advance `stage`. The review stage's diff is
`git diff <base>...HEAD` with the recorded `base` SHA, which resolves in a
single-branch clone because it is an ancestor; the default branch's ref
is not there and the template must not name it.

```
build   (ticket.engine)        → commits → stage: review
                               → commit=none → done; report *nothing to review*; no PR
review  (the other engine)     → approve → stage: publish   (or done, if push is off)
                               → changes → stage: resolve
                               → reject  → done; report Blocked; branch kept; no PR
resolve (ticket.engine, findings injected, same branch) → stage: review-2
review-2                       → approve → publish / done
                               → anything else → done; Blocked; no PR
publish (no engine)            → done; pr= recorded
```

Opt-in, `resolve_rounds: 2` on a `repos:` entry (default 1, the table above;
nothing higher is accepted):

```
review-2                       → changes → stage: resolve-2
resolve-2 (as resolve)         → stage: review-3
review-3                       → approve → publish / done
                               → anything else → done; Blocked; no PR
```

The round is in the stage's name, so no counter or sidecar can be lost and let a
ticket loop. `resolve-2` asks the manifest again: with the setting off it is
Blocked before an engine is spent. `review-3` is told it is the last and sees
both earlier reviews. An older Meute refuses a row naming either new stage
(unknown stage, no queue), so let them finish before a rollback.

Why per-fire rather than one fire running the loop: it keeps PRP-001 §3's
one-unit-of-work model, so the quota gate is checked **per engine, per
stage** (a build-engine reading says nothing about the review engine's
pool), a review-engine 429 sets the hold exactly as any run does, and the
lock is never held for four `timeout_seconds`. `mark-delivered` fires at
`done`, not after build.

The verdict is a fenced block the template must emit:

```
verdict: approve | changes | reject
findings:
  - <numbered, file:line, one sentence>
```

`lib/report.py verdict` parses it. Missing, malformed, or duplicated →
the stage is an error, the ticket goes to `done` as *Blocked — no
verdict*, no PR.

### 4.4 Per-stage container profile

| Stage | Tier | Engine | Network | Auth volume mounted | Mounts | Tools |
|---|---|---|---|---|---|---|
| preflight | — | build or review engine's CLI | `none` | that engine's volume, `:ro` if tolerated | none | `claude auth status --json` / `codex login status` |
| build | tier1 / tier3 | `ticket.engine` | `proxied` | that engine's volume only | `/work:Z`, `/out:Z` | tier's `tools`/`allowed_tools` |
| tier-2 report | tier2 / tier2-scout | repo default | `proxied` | that engine's volume only (+ `atelier-auth-gh-review` for scout) | `/work:Z`, `/out:Z` | tier's |
| review, review-2 | tier3-review | the other engine | `proxied` | that engine's volume (+ `atelier-auth-gh-review` from Phase 6) | `/work:Z` (`:ro` if the CLI tolerates it), `/out:Z` | tier3-review's |
| resolve | tier3 | `ticket.engine` | `proxied` | that engine's volume only | `/work:Z`, `/out:Z` | tier3's |
| publish | — | none | `proxied` | `atelier-auth-gh-publish` only | `/work:Z`, `/out:Z` (`pr-body.md`, written host-side from the build report and the verdict) | `git`, `gh` |

No stage mounts more than one engine credential. No engine stage mounts a
GitHub credential except scout and review, which get the read-scoped one
— scout's allowlist uses only its read half; one review token rather than
a third is deliberate. A preflight failure logs `stage=preflight` so the
demotion counter (§7) can exclude it.
The publish stage mounts no engine credential. `/out` receives Codex's
`-o` file and any capture files so nothing the runner reads lands in the
branch (`commit_worktree` runs `git add -A`).

## 5. The Atelier contract Meute consumes — and four changes it needs

Fixed by Atelier's audit; Meute does not re-decide them:

| Item | Value | Atelier § |
|---|---|---|
| Image name | `agent-<project>` where `<project>` is the repo's manifest `name:`; no `localhost/`, no registry prefix | 3.3 |
| Tag Meute pins | `agent-<project>:g<atelier-short-sha>` — immutable | 3.2 |
| Digest assert | `podman image inspect --format '{{.Digest}}'` must equal the manifest's `digest` | 3.2 |
| Run flags | `--userns=keep-id:uid=1000,gid=1000 --volume "$SCRATCH:/work:Z" --cap-drop=ALL --security-opt=no-new-privileges --init --pids-limit=2048 --rm` | 4.3 |
| Podman wrapper | `distrobox-host-exec podman` when `/run/.containerenv` exists; `MEUTE_PODMAN` override | 4.4 |
| Egress proxy | `atelier-egress` on the internal network; all four of `HTTPS_PROXY`, `https_proxy`, `HTTP_PROXY`, `http_proxy` injected at `podman run`; the internal subnet is pinned in Atelier's Justfile and the proxy's `Allow` is narrowed to it. Measured on `agent-base:g691e067` in Phase 2a: curl honours either spelling of the **https** pair, and of the **http** pair only the lowercase one — it refuses uppercase `HTTP_PROXY` by design, because a CGI request header named `Proxy:` arrives in the environment under that name. An earlier draft of this row scoped that refusal to `HTTPS_PROXY`, which is wrong; other clients read the spelling curl will not, so all four are set | 4.2, response below, Phase 2a measurement |
| Proxy name resolution | `atelier-internal` is created with `--disable-dns` (podman ordered the proxy's nameservers non-deterministically on two networks; ~1 start in 4 lost public DNS), so container names do not resolve there. Every `proxied` run passes `--add-host atelier-egress:<ip>`, `<ip>` read at run time: `podman inspect atelier-egress --format '{{(index .NetworkSettings.Networks "atelier-internal").IPAddress}}'`. `HTTPS_PROXY=http://atelier-egress:3128` unchanged; `none` unaffected | 4.2, Atelier Phase 2 finding 2026-09-21 |
| Tag availability | `g<sha>` is emitted only from a clean committed tree. **Atelier's first commit is `691e067` (2026-09-22)**, so the tags exist: `agent-base:g691e067` = `sha256:9ac5558d3ffd…`, `agent-example:g691e067` = `sha256:10878437f596…`. `agent-example` is the reference overlay, not a fleet project; per-project images come from `containers/<project>/` as they are added | response below, verified on the host |
| Credential import | **Superseded, 2026-09-23.** `just auth` copied the host's credentials into volumes; the refresh collision (§11, Phase 2b) proved that wrong for Claude and Codex, and Atelier now documents it as gh-only. The replacement, agreed but **not yet built**: `claude setup-token` mints a long-lived subscription token with no refresh to collide, held as a Podman secret and injected as `CLAUDE_CODE_OAUTH_TOKEN`; `codex login --device-auth` gives the codex volume its own refresh pair by logging in **inside** a container rather than by copying; `gh auth login --with-token` covers gh from a PAT on stdin | response below |
| **Claude token secret** (built by Atelier `317b951`, 2026-09-27; Meute side merged in PR #29) | Proxied runs that call claude add `--secret atelier-claude-token,type=env,target=CLAUDE_CODE_OAUTH_TOKEN`; **not** on `--network=none` runs. Populated by the owner with `just auth-login claude` (pastes `claude setup-token` output; long-lived, no refresh in the container, so the 401 race cannot recur). Resolved at container start: rotation is `secret create --replace` plus a restart, and a container naming a deleted secret fails to start. The token sits in plaintext in the container's `config.json` and `/proc/<pid>/environ` for its lifetime; revoke a leak at claude.ai. The `atelier-auth-claude` volume stays mounted rw with its revoked `.credentials.json` left in place — the env var takes precedence. **That safety rests on Claude Code's credential precedence staying as it is** (env token over the config-dir file); a CLI release that reversed it would put the revoked file, or a valid one and its refresh, back in front of the run, so re-check it on any image bump that moves claude. Codex: `just auth-login codex` re-logs the volume with device-auth inside a container; never `codex logout` against it. **Never copy `auth.json` between the host and any codex volume**: a later `codex login` on either side revokes the tokens it replaces (`oauth/revoke`), and a copy means the other side was holding those same tokens. Moving a volume off a copied credential therefore costs one host `codex login` -- measured 2026-09-27, when the first `just auth-login codex` left the host CLI at `401 workspace routing discovery unauthorized` (Atelier AUDIT §4.1, `159cf5a`). After that the two sessions are independent. gh: `just auth-login gh <volume>` from a PAT on stdin, **refused while any container, stopped ones included, mounts the target** — remove Meute's containers on that volume first. `just auth` now copies only the owner's gh `hosts.yml`. Image content unchanged; `g9d76449` still stands | Atelier AUDIT §4.1 "Built", README "Claude token secret" row |
| Smoke test | Atelier's `tests/smoke.sh` is Phase 2's precondition | 5 |

Four things go **back** to Atelier, raised by this PRP's review (§12).
Only the first blocks Meute's Phase 2. The second is two volume names in
Atelier's README plus two PATs the owner mints — Meute can create the
volumes itself. The third is a test result. Of the fourth, only the
`--read-only` root is Atelier's; `/work:ro` is a Meute mount flag:

1. **`none` is not Meute's default.** Atelier §4.2 assumed "build/test
   runs that only need the worktree and the toolchain". Every Meute run
   is a `claude -p` or `codex exec` call and needs the provider's API
   hosts. Meute uses `none` only for the in-container auth preflight; every
   engine run is `proxied`. The base allow-list Atelier §4.2 lists is
   therefore load-bearing for Meute on day one, and the exact OAuth
   refresh hosts it marks *unverified* must be verified before Phase 2's
   gate.
2. **Two GitHub credentials, two volumes.** `atelier-auth-gh` as one
   volume holding the owner's interactive `hosts.yml` gives an unattended
   process full-scope push to every repo the owner can write to. Meute
   needs `atelier-auth-gh-publish` (fine-grained PAT, fleet repos only,
   `contents: write` + `pull_requests: write`) mounted only by the publish
   stage, and `atelier-auth-gh-review` (`contents: read`, `pull_requests:
   write` for comments, `checks: read`) for scout and review. Neither is
   the owner's token. **Minted 2026-09-27** (owner, `just auth-login gh`),
   expiring 2026-12-27 -- rotate before then. Measured from a proxied
   `agent-base:g691e067` container with Meute's run flags, each volume
   mounted `:ro,z` at `/home/agent/.config/gh`: `gh api user` returns
   `bearyjd` and the rate limit reads 5000 (authenticated; 60 would be
   anonymous). Without `--userns=keep-id:uid=1000,gid=1000` gh cannot read
   its 0600 `config.yml` and exits before any request, so a probe of these
   volumes must use the run's own flags. What a fine-grained token can
   *write* is not visible to gh (`.permissions` on a repo reports the
   user's role, not the token's grant); the first publish is the test.
3. **The OAuth refresh race.** `state/log` 2026-09-18: `Failed to refresh
   OAuth token: another Claude Code process is refreshing it`. Atelier
   §4.1 copies credentials into a volume; if the provider rotates refresh
   tokens on use (*unverified*), the volume and the host copy will
   invalidate each other. Phase 2 tests it with one interactive session
   open during a run; the result decides whether the volume is a copy or
   a bind of the single file.
4. **Read-only root.** Whether `claude` and `codex` tolerate `--read-only`
   with Atelier §4.3's tmpfs mounts, and whether the review stage can take
   `/work:ro`. Phase 2 reports; Atelier's smoke test adopts what holds.

**Atelier's response, 2026-09-21** (cross-session, recorded here as the
agreed contract): all four accepted. (1) `none` is documented as
auth-preflight only; every engine run is `proxied`. The OAuth-refresh
hostnames stay *unverified* until real credentials go into a volume, which
is a `just auth` run Atelier will not do unilaterally because of item 3 —
**it is the owner's call, and it blocks Meute's Phase 2 gate, not
Atelier's Phase 1.** (2) `atelier-auth-gh-publish` and
`atelier-auth-gh-review` reserved with the scopes above; `atelier-auth-gh`
is owner-interactive only and never mounted by an unattended run. (3)
Open; Atelier's preferred design if rotation-on-use is real is **no copy
at all** — each volume gets its own token from the CLI's headless login
run once inside a container (`just auth-login`, planned as their Phase 2
follow-up if Meute's test shows invalidation). (4) Carried on both sides;
whichever result lands first, the smoke test adopts it.

## 6. Phases

Build and review assignments follow the source PRP. Each phase leaves the
host path working with the new path absent, and each gate is a runnable
check, not a claim.

### Phase 1 — Schema, plumbing, and log columns
*Build: Sonnet, from §4.1 directly — no design judgment left. Review:
Codex, light pass.*

`lib/manifest.py`: the fields and the eight rules in §4.1; `build_entry`
carries `runtime`, `image`, `network`, `push`, `repo`; `expand_tickets`
honours per-ticket `engine`, consults `state/stages`, and emits stage
entries with the derived engine and the cap exemption. `bin/run.sh`: the
four log columns, written as `-` until the phase that fills them, and
`eligible()` reading the stage-entry flag to bypass the tier-3 cap. The new
`tier3-review` block in `repos.yaml`. `meute image bump`. `state/stages`
(rule 7) and its `.gitignore` line. `meute doctor` gains, per container
repo, "image present at pinned digest", and fleet-wide "`atelier-egress`
running" — a step-over is visible only on stderr under the timer, so
`doctor` and `status` are where drift and a stopped proxy surface to the
owner. Tests: one per rule, including the rejections (`push` on
community, `auto_merge: true`, bad digest, `--runtime container` without
`image:`, `push: true` without `repo:`).

**Gate:** `meute validate` accepts a manifest containing the §4.1 example
merged into the existing tier blocks, and rejects each rule's violation
with a message naming the field; `state/log` lines on `main` and on this
branch differ only by the four appended columns; `meute image bump` on a
repo refuses `repos.yaml` and writes `repos.local.yaml` with a backup.

### Phase 2 — Container execution path
*Build: Sonnet. Review: Codex, mandatory adversarial — this is the
isolation boundary.*

`lib/container.sh`: resolve the podman wrapper; assert the egress proxy
container is running and the image is present at the pinned digest — both
as **step-overs in `eligible()`**, so the queue moves past the repo and
the next fire selects a different entry (`skip()` exits without
`advance_past`; a per-entry condition must not use it); build the flag set
from §5 and the stage's row in §4.4; inject `HTTPS_PROXY`/`NO_PROXY` for
`proxied` **inside** the container (the host-side `ENGINE_ENV` scrub of
those variables stays and applies to the `podman` process, not the
engine); mount one auth volume per §4.4; `/out` for captures; `--timeout`
from `timeout_seconds`, with a SIGKILL'd run reported as
`detail=timeout`, distinct from "non-json output".

`lib/engines.sh`: `invoke_*` become argv builders (`cd`, `--cd`, `-o`,
`timeout` were host-side assumptions); `run.sh` executes the argv on the
host or through `container.sh`.

Preflight moves inside the container for `runtime: container`: `podman
run --network=none` with the engine's auth volume, `claude auth status
--json` / `codex login status`, zero cost. Failure routes through
`abort_entry` so a `state/log` line is written and the cursor advances —
today's host-side `die` writes nothing, and the credential it checks is
not the one the run would use.

The scratch tree per §4.2. `{{REPO_PATH}}` renders as `/work`.
`worktree_files` copied host-side before `podman run`.

**Gate:** on one repo, `lint-sweep` and `audit-security` run under
`runtime: host` and `runtime: container` with **structural parity**: same
report frontmatter keys, same section headings per the template contract,
`status=ok`, same `commit=` class (`none` vs a sha), same log column set —
not byte equality, which lens rotation, `cost=` and `dur=` preclude. A
deliberately wrong `digest` is a **step-over**: the entry is passed in
`eligible()` with a note on stderr, no `state/log` line is written for it
(one line per fire is the contract `week_runs` and the inbox consume),
no container starts, and **this fire runs the next eligible entry** —
asserted with the suite's stub-binary harness (`$root/stub` on PATH: a
`podman` stub returning a wrong digest, two synthetic repos, `--dry-run`
showing `would run: key=<other>`, and after a real fire the drifted key
absent from `state/log`). `meute doctor` names the drifted repo. With
`atelier-egress` stopped, the same, and `doctor` names the proxy. Inside a tier-1
container `gh auth status` reports not logged in and `curl
https://example.com` fails. Atelier's `tests/smoke.sh` passes on the image
used. The OAuth-race test has a recorded result in §11. A Codex preflight
failure produces a `status=error` line with the CLI's message in
`detail=`.

### Phase 3 — Codex observed
*Build: Sonnet. Review: none — this phase produces data, not code.*

Precondition, an owner decision (§8): a Codex quota source. `bin/quota.sh`
exits 1 for `codex` without `MEUTE_CODEX_QUOTA_CMD`, and `eligible()`
steps over the entry. Either a real probe is named, or the observation
week runs with an explicit self-budget cap (`policy.weekly_cost_usd`
already exists) and the Codex probe stubbed to a fixed reading, logged as
such so the reading is never mistaken for a measurement.

One week of the existing tier-1 and tier-2 tasks with `engine: codex`
under `runtime: container` on two repos. `lib/engines.sh`'s "failure shape
not yet observed" comment is replaced by the observed cases;
`extract_codex` handles each; a non-ok run's `detail=` carries the CLI's
message (this also fixes the non-429 `is_error` line for Claude, `AUDIT.md`
4.7).

**Gate:** `state/log` has ≥ 10 `engine=codex` runs across both tiers;
every `status=error` line has a `detail=` a reader can act on; PRP-002 §0's
reading is re-taken with the Codex population included.

### Phase 4 — Review stage
*Design: Opus, interactive — the stage model in §4.3 is the design; the
interactive part is walking its failure modes before building. Build:
Sonnet. Review: Codex, mandatory adversarial — this is the stage that
decides whether unattended code change proceeds.*

`tasks/review.md` on `tier3-review`: prompt carries the ticket, the build
report, and `git diff <base>...HEAD`; output ends with the verdict block
(§4.3). `run.sh`: the stage advance, the `--engine` CLI override confined to
the build stage, stage-entry tree re-creation without `-b` and without
the uniqueness rename, `mark-delivered` at `done`. The review-engine
derivation and the cap exemption are already in `expand_tickets` from
Phase 1; this phase is the first to exercise them. **Demotion** (§7) was planned here, after Phase 3 has shown which
errors exist to count. It is not built.

**Built, dispatch slice (stub engines only; NOT exercised against a live
fleet, real engines or a real remote).** `bin/run.sh` runs `review`,
`resolve` and `review-2` stage entries on `runtime: host` with the merged
verdict parser (`report.py verdict`, strict rule) and `tasks/review.md`
(`tasks/resolve.md` is new). The transitions are §4.3's: approve ends in
`done`; changes goes to resolve, then review-2; reject, and anything but an
approve from review-2, ends in `done`, *Blocked*, no PR; every `done` fires
`mark-delivered`. What differs from the text above, on purpose:

- **Stricter adversarial bar.** The review stage's reviewer is told to try
  to break the change and to run the repo's tests (`tier3-review` now carries
  the same verify allow-list as `tier3`). A verdict only stands if the report
  cites a test run: a `## Test evidence` section with `Command:`,
  `Exit status:` and quoted output, the command a test or lint run on the
  stage's allow-list, and for an `approve` at least one run that exited 0
  (`report.py evidence`). Without it the ticket is *Blocked — no test
  evidence*, whatever the verdict, so a `changes` without evidence never
  reaches resolve. This is a structural check on the final message, not
  proof the command ran; a model set on fabricating a citation can, and the
  human reading the draft is the backstop.
- **review-2 settles the first review.** Its prompt is the ticket, the original
  build report and the diff (now with the resolve's commit in it), then the first
  review's findings and the resolve's answers, as untrusted text and with the
  order to judge the diff first. Until 2026-12-23 it was fresh and saw neither. The
  first run with real engines showed the cost: review 1 asked for one consistent
  rule, the resolve chose one, and review-2 asked for the other, which blocked the
  ticket with no second resolve to answer it. The price is some anchoring on
  review 1. Findings and answers travel in `state/stage-findings/` until the
  ticket is done.
- **A review may write to its own temp directory** and nowhere else, so that it can
  run tests that use one. codex gets a permission profile for it and not
  `-s read-only`; the network stays off.
- **A resolve that changes nothing is Blocked** rather than sent to review-2
  (the findings would stand unanswered), and a resolve must build on the
  reviewed commit (history the reviewer judged is never rewritten).
- **Waiting is not Blocking.** A review engine below the quota floor, or a
  429 (which sets the 24 h hold as for any run), leaves the row untouched and
  the ticket waits; no report is written and nothing falls back to the build
  engine. The gate sentence below asks for a *Blocked* report in that case;
  this build follows §4.3 ("the ticket waits") and asserts no engine ran, no
  PR, and the row unchanged. Blocked is for a ticket that cannot proceed:
  no verdict, no evidence, a failed or non-zero review, a failed preflight,
  a branch that moved or vanished, a diff over 200 kB (a partial diff is
  not reviewed).
- `--engine` cannot retarget a stage (refused, logged); the stage's engine is
  derived from the row.
- `approve` ends in `done` when `push:` is off, and moves to the `publish` row
  when it is on (Phase 5 wiring, below). The review stages themselves push
  nothing, open no PR and read no token.
- Not built: stages on `runtime: container` (a stage entry on a container repo
  is aborted, logged), and **demotion**. A hand-written ticket stays
  `specced: true` after `done`, as before this phase, so the next weekly slot
  builds it again until the owner flips it; machine-written tickets are
  retired.

**Gate — three negative tests, each asserting no PR and a *Blocked*
report:** a review report with no verdict block; a review stage that exits
non-zero; the review engine's quota below floor at the review fire (the
ticket waits; a hand-set `MEUTE_CODEX_QUOTA_CMD` proves the fallback is
absent — the build engine is never invoked for review). Plus the positive:
one hand-written `specced: true` ticket runs build → review → `done` with
the verdict and findings in the inbox, and `--engine codex` on the CLI
does not change which engine reviews.

### Phase 5 — Publish, don't merge
*Build: Sonnet. Review: Codex, mandatory adversarial — this is push access
to the owner's repos.*

`lib/publish.sh`, deterministic, no model, runs as the `publish` stage in
a `proxied` container with `atelier-auth-gh-publish` only:

```
git -c core.hooksPath=/dev/null push --no-verify \
    https://github.com/<repo>.git <branch>        # <repo> is the manifest's owner/name
gh pr create -R <repo> --draft --base <default_branch> --head <branch> \
    --title … --body-file /out/pr-body.md
gh pr checks -R <repo> <n>   # one snapshot, no --watch; exit status recorded
```

Push goes to an explicit HTTPS URL because the token serves HTTPS only and
the owner's `origin` may be SSH; the clone's own `origin` is a local path,
which is why every `gh` call carries `-R`. `<repo>` is manifest rule 9's
`owner/name`, never derived from a remote. Hooks are disabled because a pre-push
hook in the tree is agent-written code that would run with the publish
credential. `--base` is the manifest's `default_branch`, which is what
the branch was cut from.

The checks result is a **snapshot**: `pending`, `pass`, `fail`, or `none`.
`none` is reported as *no CI — not mergeable*, never as green
(*unverified*: the CLI's exit status on zero checks; the script tests for
it explicitly). The PR URL and the snapshot go to `pr=` in `state/log`, a
*Checks* section in the report, and `state/prs` (`branch → pr`, gitignored
by this phase). The unit never waits on CI.

`tier3_in_flight` counts local `meute/*` branches; a draft merged on
GitHub would hold its slot forever. `meute prune` reads `state/prs`, asks
`gh` for each PR's state, and deletes local branches whose PR is merged.
As built (host `gh`): `meute branches --prune` does this, `meute status`
counts the rows, and `meute prs --refresh` re-reads state and checks.

**Results surface (built, fixture-tested only).** `meute results --json` and
the managed API's `GET results` (capability `results`, see
`docs/managed-api.md`) give one read-only, bounded, sanitized object per
ticket: stage, review verdict, reviewed head, branch, PR url and the last
checks snapshot, read from `state/stages`, `state/prs` and `state/log`. It
writes nothing and calls no `gh`, git or model; the checks value is the
publish-time snapshot, not live CI. Not exercised against a live fleet, real
engines or a real remote.

Amends PRP-001 §3 step 10 for these repos: the tier-3 branch is pushed.
The invariant that replaces "never push": **nothing in `bin/` or `lib/`
calls `git push` except `lib/publish.sh`, and only for `<branch>` to that
one URL.** `reports/` stays gitignored and every `state/` file, the two new
ones included, is listed in `.gitignore` individually.

**Gate:** a draft PR appears from an approved tier-3 branch on a repo with
CI, and the report's *Checks* section shows the snapshot; the same on a
repo without CI reports *no CI — not mergeable*; a repo without `push:
true` produces the same branch and no PR; a community entry with `push:
true` fails validation; the publish token **cannot** push to a repo absent from the
manifest's `repo:` values that the owner can write to (tested by
attempting it); a repo with a
`pre-push` hook in `core.hooksPath` sees the hook not run.

**Built, stub-tested only (publish wiring):** the runner's `publish` stage
(`stage_publish`, lib/stage_run.sh) calls `publish_run` for a ticket whose row is
`publish`, which only an `approve` on a `push: true` repo writes. It runs on the
**host**, not in a container: no `atelier-auth-gh-publish`, no proxied container
(a `publish` entry on a `runtime: container` repo is aborted). Deviations and facts:
the credential is a 0600 token file (`MEUTE_PUBLISH_TOKEN_FILE`, default
`~/.config/meute/publish-token`), exported as `GH_TOKEN` only into the publish
subshell, with no fallback to the owner's `gh` login; the repo is the manifest's
`repo:` only; the branch must be under `policy.branch_prefix` and the PR base is
`default_branch` (a repo without one is Blocked); the tip must equal the row's
`reviewed_head`, and that commit is frozen into a scratch bare repo that is what
gets pushed, so it cannot move after the assertion; a failed publish leaves the
row for a resuming rerun, a Blocked one ends `done`. The report gets a *Checks*
section; `state/log` gets `stage=publish` and `pr=`. `meute prs [--refresh]`,
`meute status` and `meute branches --prune` read `state/prs`. Tested with stub
git and gh and a local bare repo as the fake remote (push off never runs it, a
moved head, an unlisted or malformed repo, a token in no log). **Not tested:**
real GitHub, the token's real scope (the "cannot push to an unlisted repo"
gate is only shown by the manifest being the sole URL source, not by a token
refusal), `gh` behaviour beyond the stubs, a checks refresh on a timer.

**Proposed amendment: human-triggered publish (not built).** Today a
`push: true` repo publishes on the next scheduled fire that reaches its
`publish` row after an `approve`, with nobody present. The proposal is that approving a ticket leaves it
*ready to publish*, and a person starts the push for that one ticket. The
point is to keep the one outward-facing step (a push to the owner's repo with
a publish credential) behind a decision, while review stays automatic.

- **Trigger.** `meute publish <ticket>`, run by the owner, performs exactly the
  existing `publish` stage for that one ticket and nothing else: no new push
  path, the same assertions (the tip equals `reviewed_head`, the manifest's
  `repo:` is the only URL, the branch is under `policy.branch_prefix`), the same
  token file and the same scrubbing. The scheduled runner would skip a
  `publish` row in `manual` mode. Nothing in `bin/` or `lib/` other than
  `lib/publish.sh` would call `git push`, as in the invariant above.
  *Design gap, to settle before building:* nothing today skips a `publish`
  row quietly. A missing token goes through `abort_entry`, which logs an
  `error` line, ends the slot and advances the cursor, so reusing that path
  would burn a slot each time the rotation reaches the row, until the command
  is run. The quiet skip in `eligible()` (lib/select.sh: a note on stderr, no
  error line, the cursor untouched, the rotation moves on) is the model to
  extend. The skip must not log an error, must not end the slot and must not
  block other queue entries; and `meute doctor` must say a ready-to-publish
  row is waiting (its stranded-row check flags only rows no task consumes, so
  it would stay silent).
- **Switch.** A manifest value choosing `manual` or `auto`, with `manual` as
  the default for any repo that sets `push: true`. Existing `push: true` repos
  would change behaviour on upgrade, so this needs a CHANGELOG entry and a
  note in `meute doctor`. Whether the key is new or `push:` itself widens to
  `false | manual | auto` is open.
- **Idempotence.** Running it twice for one ticket must publish once. Today a
  second publish is prevented only because the stage row moves to `done`
  after a success; `lib/publish.sh` itself does not read `state/prs` before
  acting. The new command would check the stage row and `state/prs` and say
  "already published", as `promote` does for a promoted finding.
- **Receipt.** One line in `state/log` (`stage=publish`, who asked, the head
  published), so a push is traceable to a person's command.
- **Surface.** The command is the only trigger. A UI button (the web Run tab or
  the plugin) would shell out to it, and would need its own scope, `publish`,
  separate from `start` and `stop`; that scope is a separate decision.
- **Not changed.** No auto-merge, no change to review or to the token's scope.

Open questions for the owner: the switch's name and default for existing
repos; whether the plugin gets a `publish` scope at all; and whether the
command may push several tickets at once or only one per call (one per call is
the proposal).

### Phase 6 — GitHub MCP in the review stage
*Build: Sonnet. Review: Codex, mandatory adversarial — PAT scoping is
credential handling regardless of diff size.*

Wire the GitHub MCP server into `tasks/review.md` only, on
`atelier-auth-gh-review`, so the reviewer can read the PR's existing
comments and CI status and post its findings as one review comment. The
token's scopes are in §5 item 2; it is never in the manifest or the
environment.

**Gate:** the reviewer's findings appear as one PR review comment; the
review token cannot push (tested by attempting it); no other template can
reach the server; the publish token is not mounted in the review
container.

### Phase 7 — Spec and critique on Fable
*Build: Sonnet. Review: none — output is a ticket a human still flips.*

`tasks/spec.md` (`engine: claude`, `model: fable` — full id
`claude-fable-5-1` if the alias is not accepted) turns a promoted finding
into a ticket draft: problem, expected behaviour, acceptance, files in
scope. `tasks/critique.md` (`engine: codex`, `tier3-review` tools)
challenges it. Each emits its ticket as a fenced block in the final
message; **the runner** parses it and calls `manifest.py add-ticket` with
`specced: false`. The engine writes no Meute file. This replaces the
hand-drafted half of `meute promote` and nothing else.

**Gate:** ten tickets through spec → critique; the count of tickets the
owner edited before flipping `specced` is recorded in §11 and decides
whether the 2× Fable weight (*unverified*) is worth keeping.

### Backlog, unchanged

- `auto_merge` — its own PRP, after Phase 5 has a track record.
- container-use / Dagger / docker-ce.
- pi-flow inside the container as tier-3 orchestrator — only if §4.3's
  one resolve round proves insufficient.
- `tier2-web` in a container — only if the proxy grows a policy that can
  express `WebFetch(domain:*)`.
- TUI manager — PRP-003.

## 7. Failure handling and routing

Carried from PRP-001 §10, §11 and `AUDIT.md` 5.2–5.3; normative here so a
phase cannot quietly change them.

- The cursor advances on failure. A 429 on **any** stage sets the
  automatic 24 h hold. `meute pause --for` remains the manual form.
- No retry on the other provider on the autonomous path. Every error so far
  was environmental; a retry doubles spend on exactly those.
- **Per-entry conditions step over; fleet-wide conditions stop the fire.**
  Image drift, egress proxy down, in-container preflight failure, review
  engine's quota below floor: step over that entry (`eligible()`), log
  the reason, run the next. Quota below floor for the fire's engine, a
  hold: `skip()`, exit 0.
- **Demotion, not halting** — planned for Phase 4; not built (see the Phase 4 status). Three consecutive
  `status=error` results from **build-stage engine runs** on one repo
  (tier 1 or tier 3; not `stage=preflight` lines, not image drift, not
  review or publish stages, which have their own terminal states) demote it to
  its tier-2 tasks until `meute undemote <repo>`. Community repos demote
  the same way. `meute status` shows demoted repos. The fleet keeps
  producing reports on a repo whose toolchain is broken for writes.
- Review unavailable (quota, preflight, 429, no verdict) never falls back
  to the build engine. The ticket waits (quota) or goes to `done` as
  *Blocked* (the rest).
- Routing: per-ticket `engine:`, then task, repo, `defaults.engine`. No
  alternation, no strength table, until Phase 3's population exists. The
  only routing rule the runner enforces is the review-stage inversion.

## 8. Open items carried forward

| Item | Resolved by |
|---|---|
| A Codex quota probe, or an explicit stubbed reading for the observation week | owner, before Phase 3 |
| **The claude preflight checks the wrong credential once the secret lands.** Atelier says not to inject the secret on `--network=none` runs, and the preflight is one; the volume keeps its revoked `.credentials.json`, so `claude auth status` there reads the stale file and reports `loggedIn: true` while the real run uses the secret. It already could not see revocation (Phase 2b); now it would not even look at the credential the run uses. Design input for the Meute change: check the secret's presence host-side (`podman secret exists atelier-claude-token`) as the claude precondition, which is zero-cost and tests the right thing. Atelier agreed, and added the stronger reason: a proxied claude run *without* the secret falls back to the volume's `.credentials.json`, and if that file is ever valid its refresh revokes the host's token — the original race. So a missing secret must be a **refusal**, never a fallback; the host-side check has to fail closed, the same rule as the absent engine claim in Phase 2b. **Built and merged (PR #29)** (§11, "Claude token secret"): `podman secret exists` host-side replaces the in-container claude probe; absent and unanswerable both refuse. It proves presence, not validity -- the revocation hole in the row below is unchanged | Meute, with the secret change -- built, merged in #29 |
| **The container path's metered-billing defence, and what it does not cover.** Built with the secret change: every container engine run `--unsetenv`s `ENGINE_BILLING_VARS` (API keys, base URLs, Bedrock / Vertex / Foundry), the same list the host path strips, so an image ENV cannot outrank the token secret. **Not covered: an `apiKeyHelper` in the volume's `settings.json`.** Accepted because the engine argv passes `--setting-sources ""` (`MEUTE_SETTING_SOURCES` unset), so user settings are not loaded; the volume is written only by Atelier's `just auth-login` and by claude itself; and whoever can write it can already replace the credential outright. Not measured in-container; an operator who sets `MEUTE_SETTING_SOURCES` to include `user` reopens it | accepted; re-check if `MEUTE_SETTING_SOURCES` is ever set |
| **Do not read Phase 3's first data as a provider difference.** `atelier-auth-claude` is revoked (§11, Phase 2b): until per-volume `just auth-login`, a container claude run 401s at cost 0 while codex runs green. Side by side in `state/log` that reads exactly like a codex-vs-claude finding and is a credential one. Fix the credential before the observation week, or the week measures the wrong thing | owner, before Phase 3 |
| `just auth` — putting real credentials into the Atelier volumes, which is what verifies the OAuth-refresh hostnames and unblocks Phase 2's gate; held by Atelier because of the rotation risk (§5 item 3) | **owner** |
| ~~Atelier's first commit — no `g<sha>` tag exists before it~~ — done: `691e067`, tags and digests verified on the host (§11). The pin is deliberately **not** Atelier HEAD, which has moved on; a pin follows a human reading the diff and running `meute image bump`, which is the whole point of pinning | resolved 2026-09-22 |
| OAuth refresh-token rotation across the host copy and the auth volume | Phase 2 test; finding to Atelier §4.1 |
| `gh pr checks` exit status on a PR with zero checks | Phase 5 test |
| `claude -p --model fable` alias vs. full id | Phase 7 first run |
| Fable's ~2× quota weight | Phase 7 measurement |
| Whether a Fable pass on Phase 7's design is wanted before it is built (`AUDIT.md` §8 item 7) | owner |
| `--read-only` root and `/work:ro` for the review stage | Phase 2, if the CLIs tolerate it |
| Pack-transfer cost of `--no-local --single-branch` clones on the largest fleet repo | Phase 2, recorded in §11 |
| The in-container preflight cannot detect a revoked credential. `claude auth status` and `codex login status` read a local file, so both report `loggedIn: true` against a token the provider has revoked — the probe passes and the API call then fails. Only an authenticated call could tell, which would stop it being the zero-cost probe §4.4 and Phase 2b's decision 1 specify. Left as a hole in the preflight's promise rather than repaired with something that spends on every fire; Atelier's per-volume `just auth-login` removes the cause instead | owner (auth-login), then re-assess whether any probe is still wanted |
| Confirm the Codex writable root in the managed service environment. On 2026-12-20 a direct host probe with codex-cli 0.179.0 used two fresh, user-owned sibling directories outside temporary storage. From `launch`, run `codex exec --json -o "$result" -s workspace-write -c approval_policy=never --cd "$target" --skip-git-repo-check` with absolute paths and a prompt on stdin requesting three separate shell commands. `pwd` reported the target. `touch ./probe-target` succeeded (exit 0). The sandbox denied `touch ../launch/probe-launch` (exit 1). Only the target marker existed afterwards. This distinguishes the two directories for that CLI and configuration. Other writable paths and actual managed worktrees remain untested. | Phase 3 observation week |
| **On the host path, a "read-only" tier is advisory, not a boundary.** `writes_code: false` decides whether meute commits; it does not stop the engine writing. An allowlisted git subcommand writes files by itself: `git log`, `git diff` and `git show` all take `--output=<file>`, so a tier-2 run whose allowlist includes them can create or overwrite a file anywhere its user can. This predates the LFS work and is not specific to it (found in Codex's second review of `fix/claude-error-detail`); that branch detects only the narrower case of a scratch branch moving under the LFS override. The container path's read-only `/work` mount is the real boundary for a read-only tier | Meute, with the host path's allowlist, or by moving read-only tiers to the container |

## 9. Acceptance

The PRP is accepted when Phases 1–5 have passed their gates, which
concretely means: one repo has run every task it is configured for under
`runtime: container` with structural parity to `host` (Phase 2's
definition); `state/log` holds a Codex population; one **hand-written**
`specced: true` ticket — there are none today and no phase before 7
produces one — has gone build → review → publish with its stage record in
`state/stages` and the ticket source untouched, and its draft PR's link
and checks snapshot are in the inbox; and the host path is untouched —
`runtime: host` repos produce log lines identical to the ones before
Phase 1 except for the four appended columns.

Phases 6 and 7 are accepted independently on their own gates.

## 10. Out of scope

Merging. Anything that runs on the daily-driver host's package set beyond
what PRP-001 already needs. Building or editing images. A coordinator
process. Per-repo state files committed into target repos. GitHub Actions
as a build surface. Pushing tier-1 branches.

## 11. Findings

Each phase appends what running it disclosed, in the form PRP-001 §11
uses.

### Phase 1 — schema, plumbing, and log columns (2026-09-22)

Built in an isolated worktree off `docs/prp-004-audit`; the live checkout,
which the timers execute from, was never on the branch. Plan:
`.claude/PRPs/plans/prp-004-phase-1.plan.md`. Baseline 487 assertions →
653, every new one red first. Review: one `code-reviewer` pass (Warning:
one HIGH, four MEDIUM), a confirmation pass (Approve, two new MEDIUM), a
final compact pass. The PRP's "Codex, light pass" for this phase **did not
run**: `codex exec` returned `You've hit your usage limit` — the quota
condition §1 describes, met on the first day it was asked for. It is owed
before merge or recorded as skipped in the PR.

What running it disclosed, in the order it changed the design:

- **A stage entry is a profile, not a tier name.** The first build swapped
  `tier` to `tier3-review` and left `tools`, `permission_mode`,
  `writes_code`, `allowed_tools`, `network` as the build tier had resolved
  them — a "never edits" review carrying `Edit`, `acceptEdits` and the
  repo's gradle allowlist, and `tier3-review`'s absence from a manifest went
  unnoticed. `run.sh` dispatches on those fields, not the name. `stage_entry`
  now re-resolves every profile field from the stage's tier (review: all
  from `tier3-review`, allowlist from that tier only; resolve: from the
  build tier, keeping the build allowlist it verifies with; publish: no
  engine profile, `network` pinned `proxied` by constant). A review row with
  no `tier3-review` declared is a validation error naming the row. §4.3 and
  §4.4 stand as written; this is what "the tier's" meant.
- **`--runtime` never changes what runs in Phase 1.** §4.1 says "CLI
  `--runtime` overrides". Implemented, `--runtime host` on a repo that had
  opted into `container` ran it on the host and logged `runtime=-`. Refused
  now, in both directions: `container` on anything → "not available before
  Phase 2"; `host` accepted only where the manifest already says `host`. A
  downgrade path, if one is wanted, is Phase 2's to define with an audit
  trail. Amends §4.1's parenthetical.
- **Both ticket sources get every gate, on read and on write.**
  `checked_ticket` ran only over hand-written tickets; a machine ticket
  with `engine: gpt` validated, and `add-ticket` would write one that the
  next fire refused — a fleet halt with a wrong diagnosis. Reader and
  writer now both call `checked_ticket`. PRP-001 §10's rule, extended.
- **`state/stages` rows carry the reviewed head (stage plumbing).** Publish
  must assert the branch tip is still the commit that was reviewed, so a
  sixth column `reviewed_head` (full lowercase SHA, written from the build's
  HEAD and read back) is part of the row. A five-column row from before the
  column is refused PER TICKET (fail closed): that ticket yields no stage
  entry and no fresh build, validate warns on stderr, and every other ticket
  and repo builds as before; a `done` five-column row is harmless. The queue
  is never halted fleet-wide by one. Filling the SHA from the branch tip would bless whatever is there:
  filling the SHA from the branch's current tip would bless whatever is
  there. Delete the row (the specced ticket then builds afresh) or append
  the commit by hand. `state/log`'s `stage=` now also carries `review`,
  `resolve` and `publish` (`review-2` logs as `review`), on the line that
  aborts a stage entry; the stages are dispatched since #123 (see Phase 4, dispatch slice). Result fields the
  later stages add must not reuse the findings names `verdict` and `pr`:
  `review_verdict` and `review_pr_url`. Built and tested with stub engines
  only; not exercised against a live fleet, real engines or a real remote.
- **`state/stages` rows carry the build engine.** §4.1 rule 7's field list
  (`stage`, `branch`, `base`, `build_report`) cannot derive the review
  engine without it. Column added; row order is `key, stage, branch, base,
  build_report, engine, reviewed_head` (the last added for publish, below). Empty columns and duplicate keys are refused
  (Python's last-wins and `kv_row`'s first-wins had disagreed on a
  duplicate). A row that yields a stage entry in no slot — the ticket
  vanished, or was flipped back to `specced: false` — is reported once per
  fire from `validate`, and by `doctor` via `list-stages`; `done` rows are
  finished, not stranded.
- **`queue` must stay silent on stderr.** `meute promote` reads `queue …
  2>&1` into `jq`. The stranded-row warning was first emitted from the
  queue builder; it would have broken `promote` with a false "no task wired"
  message. Warnings from the manifest layer belong in `validate`, which the
  runner calls exactly once a fire.
- **A container repo is fail-closed until Phase 2 exists.** The plan
  specified aborting stage entries and a container repo with no image; a
  container repo *with* a valid image would have run on the host silently.
  Both abort through `abort_entry` with the phase named in `detail=`, and
  anything whose runtime is not plainly `host` takes the same path.
- **Rule 1 is strict against the repo's declared runtime.** A repo that
  declares `container` must carry an image pin even if every task it runs
  today sits on a host-pinned tier (`tier2-web`). The Codex pass read the
  mismatch with `resolved_runtime` as a defect; it is deliberate — a pin is
  cheap, and a task added later would otherwise silently need one. Noted in
  the code where the runtime resolves.
- **`network` is required on every tier unless the tier is `runtime:
  host`.** The plan said "add `network` to `REQUIRED_TIER_KEYS`"; §4.1's own
  `tier2-web` block (`runtime: host`, no `network`) contradicted that. A
  host tier that states `network` is refused as meaningless; so is a tier
  `runtime` other than `host`, and a task-level `runtime`, and
  `defaults.{network,image,push,auto_merge}` — every level rule 2 did not
  name is now closed.
- **`manifest.py` split twice, by feature, as pure moves** (`stages.py`,
  `manifest_write.py`, `plan_queue.py`), each proven by `ast`: every
  top-level name byte-identical in exactly one file. The circular import
  rides a bottom-of-file import block and a `sys.modules["manifest"]` alias
  for script mode; the three modules say "import manifest first" and
  nothing in the repo does otherwise. 715 lines.
- **Podman is called with `timeout 15` and `--`**, resolved through
  `MEUTE_PODMAN` → `distrobox-host-exec podman` (when `/run/.containerenv`)
  → `podman`, in `bin/meute`; `lib/container.sh` inherits the three helpers
  in Phase 2.

- **The tracked manifest was refused by basename, so a symlink walked past
  it.** Found by the Codex pass, which ran only on the second attempt — the
  first returned `You've hit your usage limit`, the quota-binding condition
  §1 describes, met on the day it was first asked for. `refuse_tracked_
  manifest` compared `os.path.basename(manifest) == "repos.yaml"`; an alias
  with any other name (`MEUTE_MANIFEST=…/alias.yaml` → `repos.yaml`) passed,
  and `open(manifest, "w")` followed the link: reproduced against the
  pre-fix commit, the tracked file's hash changed and the `.bak` landed
  beside the alias, not beside what was overwritten. The refusal is now an
  identity test (`realpath`, plus `samefile` against `<root>/repos.yaml`),
  the write resolves before backing up so the backup sits next to the real
  file, and `bin/meute`'s and `lib/discover.sh`'s front doors share one
  helper — while the Python writers keep their own test, because a front
  door is not a boundary. The bug predates this phase: it came from
  `add-repo`, and `image bump` inherited it. Three Claude review passes
  looked straight at that line and read the basename compare as the check
  it was named for.

- **A tier rule is a migration, and a manifest error stops the fire, not
  the entry.** Requiring `network` per tier made the running fleet's
  `repos.local.yaml` invalid: its four tiers predate the key, and §3 step 3
  validates before anything else, so every slot would have aborted with
  `tiers.tier1.network: required` — a silent halt of the kind §10b is
  about, arriving the moment the code merged rather than when a repo opted
  into anything. Caught by validating the live manifest against the new
  code before merging, not by the suite, which builds its own fixtures. The
  private manifest was migrated in place (`network: proxied` on tier1,
  tier2, tier3; `runtime: host` on tier2-web, matching what `repos.yaml`
  now declares) and validates under both the old and the new code, so the
  fleet is correct whichever commit the checkout sits on. The general rule,
  for every later phase: **a new required key in `repos.yaml` is a change
  to a file the harness does not track, and the migration is part of the
  phase.** `tier3-review` is deliberately not added there yet — nothing
  emits a review row before Phase 4, and the validation error names the
  tier if one ever appears first.

- **The pin met a real image, and `latest` had already drifted off it.**
  Atelier's first commit (`691e067`) produced the first tags Meute could
  pin, so Phase 1's digest path ran against real podman instead of a stub:
  a deliberately wrong pin made `doctor` FAIL naming both digests and the
  remedy, `meute image bump` recorded `sha256:9ac5558d3ffd…` for
  `agent-base:g691e067` with its backup, and `doctor` then passed. The
  podman wrapper resolved itself through `distrobox-host-exec` with no
  `MEUTE_PODMAN` set — the §5 contract clause that had only ever been
  stub-tested — and `atelier-egress` was already running, so that check
  passed on its first real reading too. The incidental finding is the one
  that matters: within two minutes of the first build,
  `agent-example:latest` and `:20260922` pointed at `sha256:442ec91b…`
  while `agent-example:g691e067` still pointed at `sha256:10878437…` — a
  rebuild moved the floating tags and left the immutable one behind.
  Pinning `latest`, which Atelier §3.2 rejected on principle, would have
  been wrong within minutes in practice; and since a same-commit rebuild
  does not reproduce a digest, the **digest is the identity and the tag is
  only a label**. If a `g<sha>` tag is ever re-applied, the pin stops
  matching: today that surfaces as a `doctor` FAIL, and the run-path decline
  is the Phase 2 step-over §6 specifies — `eligible()` has no digest check
  on `main`, so the sentence describes what will decline, not what does.
  Either way it is the intended behaviour and not a false alarm. Atelier
  adopted the finding in `9b3d0de` and states it as policy: same-commit
  rebuilds do not reproduce a digest, and a `g<sha>` tag is never
  force-retagged. That policy, not reproducibility, is what makes the tag
  immutable.

Carried, not fixed here: `write_with_backup` is `open(…, "w")` then dump,
not write-then-rename (pre-existing in `add-repo`); `find_project` prefers
`repos:` when a name appears in both sections (validation allows it). Two
`requires_specced_ticket` tasks on one repo would each emit a stage entry
for the same row — Phase 4 dedupes by row, not by task.

### Phase 2a — the container boundary, proven without a credential (2026-09-22 – 23)

Plan: `.claude/PRPs/plans/prp-004-phase-2a.plan.md`. Baseline 671
assertions -> 835. Review: `code-reviewer`, then four **Codex adversarial**
passes, mandatory and non-downgradable for this phase. Rounds 1–3 returned
**Block**; round 4 returned **Approve**. The record below includes the
coordinator's own errors, because they are half of what the history is
worth.

What running it disclosed, in the order it changed the design:

- **A fix aimed at the wrong half of a race does not close it.** Round 1
  found a TOCTOU: `container_ready` verified a digest for a TAG, then the
  run executed that tag, with clone work in the window. The instruction
  given for the fix was to resolve the immutable image ID with a second
  `image inspect` — which moved the window rather than closing it, and
  round 2 found the TOCTOU **still open**: two observations of a moving
  name can see two different images, validating A and running B. One
  inspect now returns `{{.Digest}} {{.Id}}` together, so the digest checked
  and the ID run are the same observation, with `--pull=never` so a
  vanished image is an error rather than a fetch. The instruction was the
  coordinator's; the lesson is that "resolve it again, immutably" is not
  the same as "resolve it once".

- **An identity that outlives what proved it.** The same round found
  `CONTAINER_IMAGE_ID` cleared on no path, so a failure before the ID was
  resolved left the previous entry's value in place and `container_argv`
  asked only whether it was non-empty. Readiness passing for repo A and
  then failing for repo B could put A's image into B's run. It is now
  cleared on the way IN and bound to the tag and digest that produced it;
  the argv refuses an entry that record is not for. Same defect as the
  TOCTOU at a different scale, which is why both are worth naming together.

- **A refusal that retires what it refuses.** Round 3: a forced readiness
  failure went through `abort_entry`, which advances the cursor AND marks
  a staged plan item done. A transient condition — an image not built yet,
  a proxy restarting, a pin mid-bump — permanently retired the item the
  operator had explicitly asked for, and `retire_completed_plan` then
  archived the whole plan. The rule that came out of it: **a precondition
  the operator can remediate stays retryable; a failure of the attempt
  itself advances.** An unforced entry that cannot run is queue rotation
  and must advance, or the fleet stalls behind it (PRP-001 §10); a forced
  one is a request that failed on something the human can fix.

- **Two reachability arguments, both wrong, in opposite directions.** The
  coordinator named the credential abort as the plan-loss path, then
  narrowed the claim. Running it showed the opposite: a staged plan entry
  is built from a synthetic project, so its `image` is always null, the
  pin check stops it in `eligible()`, and that abort is unreachable in plan
  mode entirely. The site that actually archived a plan was the
  `--runtime host` downgrade refusal. Neither of us would have found that
  by reading.

- **A test can pass by reading a file that no longer exists.** The first
  draft of "the staged item is still pending" passed before the fix,
  because `retire_completed_plan` had deleted the file it consulted. The
  assertion that genuinely went red was "the plan is not retired". Both
  are kept: together they say the item survived, not that the file did.

- **A guarantee gated on a machine's contents is not covered.** The test
  standing between an unverifiable engine run and a timer fire pinned the
  real image, so on any machine without it — CI, a fresh checkout — it
  skipped silently. It needs no image: the abort fires before anything
  starts a container, so a stub podman answering the readiness calls
  reaches it. Proved by mutation under that condition: removing the abort
  now fails on an imageless machine, where before it passed clean.

- **A test that inherits the host's podman is not deterministic.**
  `container_ready` distinguishes "podman absent from PATH" from "podman
  present, image missing", with different refusal messages. Two assertions
  pinned the second and got the first on a machine with no podman
  installed — the ordinary state of CI. The fixture now writes its own
  podman stub, so the assertion is about the boundary rather than about
  what is installed.

- **`--force` overrode more than it was asked to.** `(( FORCED )) && return
  0` returned before the readiness check, so a forced run skipped the
  digest assert entirely. Phase 1's abort hid it; Phase 2b would have made
  it a dispatch. A forced selection now overrides the queue's gates —
  share, cap, quota — and never the boundary's readiness.

- **A "unification" that changed behaviour nobody had measured.** The argv
  split moved codex's host invocation from the runner's cwd into the
  worktree, which is contrary to the phase's own host-parity claim. It was
  reverted, and what `-s workspace-write` derives its writable root from —
  cwd or `--cd` — went to §8 as an open item for Phase 3 rather than being
  settled by preference.

### Phase 2b — the engine runs inside the boundary (2026-09-23)

Plan: `.claude/PRPs/plans/prp-004-phase-2b.plan.md`. Baseline 848
assertions -> 884. This is the phase that removed the Phase 1 abort, so a
timer fire can now dispatch a container: everything Phase 2a built to fail
closed became load-bearing on that commit rather than precautionary.

What running it disclosed:

- **`jq`'s `//` treats `false` as empty, so a boolean default is a trap.**
  `jq -r '.writes_code // true'` returns `true` for a tier that declares
  `writes_code: false`, because `//` selects the alternative for `null`
  **and** for `false`. The read-only `/work` mount was therefore never
  applied -- silently, including in the first real container run that was
  meant to prove it. Read the value and compare it instead. A sweep found
  no other broken instance (`.is_error // false` and `.captured_at // 0`
  are harmless, their defaults matching what `//` does), but the next
  `// true` on a boolean will be just as quiet.

- **Twice now, a command that silently did nothing and reported success.**
  The jq trap above is one shape of it. The other: the command that was to
  write this section for Phase 2b was chained behind a `grep` that matched
  nothing, so `&&` short-circuited, the write never ran, and it was
  reported as done without the file being checked. Both are the
  silent-success failure PRP-001 §10a is about, and both were found only
  by looking at the artefact rather than at the exit status.

- **`/work:ro` holds, provided the mount keeps `Z`.** The first measurement
  said the opposite: `git status` inside reported "not a git repository".
  That was SELinux, not read-only -- `:ro` alone does not relabel. With
  `:ro,Z`, `git status`, `git diff <base>...HEAD`, `git log` and `git show`
  all succeed on a branch the agent cannot write. Adopted for every tier
  whose `writes_code` is false.

- **`--read-only` root is tolerated by both CLIs**, with `--tmpfs /tmp` the
  only exception needed. A real `claude -p` and a real `codex exec` both
  complete under it. Adopted.

- **codex's own sandbox cannot initialise inside the container, and fails
  green.** With `-s workspace-write` it reports "both available write
  methods failed due to environment permissions", and the run finishes
  `status=ok` with `commit=none` and a report explaining it could not
  write -- the silent-success shape PRP-001 s10a exists to catch. A plain
  `touch /work/x` under identical flags succeeds and removing `--read-only`
  does not help, so it is codex's layer, not the mount. Inside the
  container it now runs `-s danger-full-access`; on the host it keeps
  `workspace-write`, because there its own sandbox is the only boundary.
  Measured inside the hardened container, everything writable is already
  the agent's own: `/work`, `/out`, `/tmp`, `/var/tmp` and codex's
  credential volume (a copy). `/`, `/etc`, `/usr`, `/var`, `/run` and
  `/home/agent` are read-only -- note `/run` is read-only here, contrary to
  a first reading of the mount options.

- **A credential volume must be relabelled `:z`, not `:Z`, and this was
  invisible until a second container looked.** Private relabel rewrites the
  volume's SELinux categories to the calling container's, so a single run
  always succeeds and then works -- every one-run check passes. But these
  volumes are shared with Atelier's interactive `agent-enter` containers by
  design (s5), so each fire would steal the label. Measured: after a `:Z`
  mount the volume reads `container_file_t:s0:c534,c848` and a second
  container is **denied**; after `:z` it reads `container_file_t:s0` and
  any container can read it. The owner's interactive container would have
  been locked out of its own credentials until it relabelled back, and then
  the next fire would have been -- a ping-pong surfacing as an intermittent
  "not logged in", which at a glance is indistinguishable from the
  refresh-token collision this phase is already watching for. That is why
  it is written down rather than merely fixed. `/work` and `/out` keep
  `:Z`: they are private per-run directories, where private relabel is
  correct. The isolation `:Z` appears to buy on a credential volume is
  illusory anyway -- reaching it means naming that volume in a mount, and
  whoever can do that has already lost.

- **The refresh-token collision happened, and the preflight cannot see
  it.** §5 item 3 stopped being hypothetical on 2026-09-23. The host
  refreshed its access token; the volume kept the old one; the next
  container run failed with `401 OAuth access token has been revoked`,
  reproducibly, while the same repo on the host succeeded at the same
  moment. Host credential md5 `45bfbb8c…`, volume copy still `c8499207…`.
  That is single-use refresh semantics in practice: refreshing on one copy
  invalidates the other.

  The part that matters for the design is the failure shape. `claude auth
  status` reads a local file, so BOTH the host and the in-container
  preflight still report `loggedIn: true` with a revoked token — the
  preflight passes and the API call then fails. And the run records
  `status=error cost=0 detail=success`, because the CLI's envelope carries
  `is_error: true` with `subtype: "success"`; the real message, "Failed to
  authenticate. API Error: 401", reaches only the report body. So the
  fleet's log line for a revoked credential says "success" in the one
  field an operator greps. Two things follow, neither of them in this
  phase: a 401 should surface in `detail=` rather than the subtype, and
  the preflight cannot be made to detect revocation locally — only a
  cheap authenticated call could, which is no longer a zero-cost probe.
  Atelier's per-volume `just auth-login` remains the fix that removes the
  collision entirely, and `just auth` was deliberately NOT re-run: copying
  the host's credential in again would restore container runs and set up
  the reverse failure, where a container refreshes and revokes the HOST,
  breaking the owner's live session mid-work. A container run failing at
  cost 0 is the better of the two.

  Half of this is fixed and half is not, deliberately. The `detail=success`
  half is fixed: any `api_error_status` now reaches `detail=` with its
  message, so the log reads `api 401: ... OAuth access token has been
  revoked`. The preflight half is NOT, and is in §8: no local probe can see
  a server-side revocation, and only an authenticated call could, which
  would stop it being the zero-cost probe decision 1 specifies. A hole in
  the preflight's promise is better visible than repaired with something
  that spends money on every fire.

- **Before that, no refresh had been observed.** After ten real container runs the
  host credential and the volume copy remain byte-identical, with ~3.5
  hours left on the access token. s5 item 3 stays open with its window
  unchanged: refresh can only matter near expiry, and the fleet's cadence
  makes a collision likely rather than hypothetical. Atelier's per-volume
  login is still the fix.

- **A tier that refuses to act is not a failed run.** `lint-sweep` ran green
  in both runtimes and changed nothing, reporting that the repository has
  adopted no linter and that introducing one is the owner's decision. Worth
  keeping in mind when reading `commit=none`.

### Claude token secret -- the credential the run uses, checked where it lives (2026-09-27)

Branch `feat/claude-token-secret` off `7e24a49`. Baseline 932 assertions
-> 970, then 1004 after review, then 1026 after Codex round one, 1029
after round two, and 1044 after round three. 35 of the new assertions were red first. The rest assert an
absence (no `--secret` on a no-network or codex run, the volume still
mounted), which cannot fail before the flag exists, so mutation proves
them instead. Each new guard was mutated in turn, and every mutation
turned the suite red: the secret on a no-network run, the secret on a
codex run, the secret never injected, an absent secret passing, an
unanswerable podman passing, the check skipped, the name unvalidated, the
override ignored.

- **The claude preflight left the container.** It ran on
  `--network=none`, and the secret goes only to proxied runs, so the
  in-image `claude auth status` could only read the volume's revoked
  `.credentials.json`. It is now `podman secret exists` on the host. Absent
  (rc 1) and unanswerable (any other rc) both refuse through
  `abort_precondition` with `stage=preflight`. Codex keeps its in-container
  probe.
- **`--secret` follows the network profile, not the stage name.**
  `container_argv` adds it when the stage runs an engine, the engine is
  claude, and the profile `container_network_argv` chose is not
  `--network=none`. There is one authority for which runs are networked.
- **Review round one** (0 CRITICAL/HIGH, 2 MEDIUM, 5 LOW, all fixed):
  - Removing the in-container probe also removed its `apiKeySource`
    check, which left the container path with no metered-billing defence.
    It now `--unsetenv`s the host scrub's own list; see §8.
  - A claude container entry whose network is not `proxied` is refused at
    the preflight, because it could never receive its secret.
  - `--secret` matches the proxied profile positively rather than as "not
    `none`". No current profile tells the two forms apart, so no mutation
    can prove that change; it guards profiles added later.
- **The claude volume stays mounted**, as §5 has it. Under `--read-only`
  it is claude's only writable config directory, and the env var takes
  precedence over the revoked file. Removing it would need a tmpfs for
  `~/.claude`, which has not been measured.
- **Measured on the host, 2026-09-27**, against `agent-base:g691e067` (the
  current pin) on the live proxy. The value was never read. Results:
  - The preflight passes against the real secret.
  - `MEUTE_CLAUDE_SECRET=meute-no-such-token` refuses, naming the secret
    and `just auth-login claude`.
  - Inside the container, `CLAUDE_CODE_OAUTH_TOKEN` is present (tested with
    `[ -n ]` only).
  - A real `claude -p --model haiku` returned `is_error: false`, `result:
    ok`. The volume's token is revoked, so the secret is what
    authenticated.
  - The volume's `.credentials.json` still has its 2026-09-23 mtime after
    the run (only `stat` was used, never the contents), so the env var won
    and nothing wrote the file.
  - Podman itself refuses to start a container naming a missing secret
    (`rc=125`, `no such secret`), a second fail-closed layer under the
    preflight.
  - After review, rerun with `--unsetenv` on all 13 billing variables:
    still green (`result: ok`). The volume file's mtime is still
    2026-09-23, and a `network: none` claude entry is refused at the
    preflight. Measured separately: `--unsetenv=CLAUDE_CONFIG_DIR` clears
    that image ENV variable inside `g691e067`, so `--unsetenv` does reach
    the image's own environment.
  - **One narrow gap remained, and is now closed.** A secret deleted
    between the preflight and the run used to fail as `stage=build`. After
    Codex round one it is logged `stage=preflight` (§12). Since round
    three, the relabel requires that the container process never existed.
    That is read from podman's `--pidfile`, not from the exit status: podman
    forwards the contained process's status, so claude can exit 125 too.
  - **Measured on the host, 2026-09-30**, podman 5.8.7, `agent-base:g691e067`,
    `--rm --network=none`, using a secret name that does not exist and no
    real secret:
    - `--cidfile F --secret no-such-secret,...  true`: rc 125
      (`no such secret`), F absent.
    - A normal run writes F, but podman deletes F with the container at
      `--rm`. F exists while the container runs and is gone afterwards.
      That makes the cidfile useless as an after-the-fact signal, because
      every run would read as never-started. It was the planned signal and
      is not used.
    - `--pidfile P` survives `--rm`: P is present (7 bytes) after a
      successful run, and after `sh -c 'exit 125'` under `--init
      --read-only`, which returned rc 125.
    - P is absent after the missing-secret refusal (rc 125).
    - P is written when the image's pid 1 fails to exec (rc 1): the process
      existed.
    - A P that already exists is overwritten without complaint (rc 0).
      That is why the runner always hands podman a fresh path in a new
      `mktemp -d`, outside `/out`'s host directory.
    - The runner's own `container_run`, through `distrobox-host-exec
      podman`, reported rc:CONTAINER_STARTED as `125:1` for a container
      that ran `sh -c 'exit 125'`, `0:1` for `true`, and `125:0` for an
      image ID that `--pull=never` refused. It left no `meute-pid-`
      directory behind.
  - **Residual, accepted.** The relabel still fires on any podman failure
    before a container process exists (rc 125, no pidfile) when the secret
    happens to be absent at the re-check, even if the secret's absence did
    not cause it. For example, podman fails at create for another reason
    while the secret is deleted at the same moment. claude never ran in
    that case, so no genuine claude failure is mislabelled. The only effect
    is that a coincident podman failure is not counted toward demotion. An
    unset `CONTAINER_STARTED` reads as started, the fail-closed side.
  - The env-over-file precedence is proven by this recorded live check,
    not by the suite, whose podman is a stub. It is re-checked on any image
    bump that moves claude (§5).
  - The control run was deliberately **not** made: a proxied claude run
    without the secret would fall back to the volume file and try to
    refresh it, which is the race this change exists to end.

## 12. Review record

**Running the Codex passes.** `codex exec` reads stdin even when the
prompt is in argv, so a backgrounded invocation without a redirect blocks
on `Reading additional input from stdin...` until something kills it. The
symptom is the one to remember: no output, no findings, and a round that
looks like a slow review rather than a stalled one. `codex exec … <
/dev/null` is the fix. Every Phase 2a round produced a verdict (Block,
Block, Warning, Approve), as did Phase 2b's first (Block); what hung was
both attempts at Phase 2b round two, and the third attempt returned the
Warning. Recorded precisely because a note written to stop the next person
misreading a silent round should not itself misattribute which rounds were
silent.


**2026-09-21, first draft, adversarial review (Opus critic, read-only,
against this repo, PRP-001, and Atelier's audit): rejected.** One
CRITICAL and seven HIGH findings, all confirmed against the code, all
folded in above:

- `--network=none` for engine runs makes the model call impossible; the
  audit and the first draft had inherited Atelier's assumption of a
  model-free build/test run. → §0, §2, §4.4, §5 item 1.
- A linked worktree's `.git` file points at a host path. → §4.2, the
  self-contained clone, with the mount alternative rejected on the record.
- Host-side preflight kills a Codex-in-container run before any log line.
  → Phase 2, in-container preflight through `abort_entry`.
- No Codex quota probe; `eligible()` steps over every Codex entry.
  → Phase 3 precondition, §8.
- One gh volume made Phase 5's push and Phase 6's "cannot push" gate
  contradictory, and the push credential was the owner's full-scope token.
  → §5 item 2, §4.4, Phase 5 and 6 gates.
- Every auth volume was mounted into every container. → §4.4.
- `image drift` as `skip()` wedged the cursor on the drifted repo. → §7
  step-over rule, Phase 2 gate.
- Phase 1 dispatched on fields Phase 2 delivered. → phases swapped.

MEDIUM findings folded in: `ENGINE_ENV` scrubs the proxy variables the
`proxied` profile needs; Codex's `-o` under `/work` would be committed;
the review stage needs its own tier; single-fire vs. per-fire stage loop
was unstated; published branches never free a tier-3 slot; a bounded
`gh pr checks` wait under `flock`; byte-equality gates that no run could
pass; a vacuous Phase 4 gate; nobody started or checked `atelier-egress`;
demotion had no owner or semantics; `tier2-web`'s wildcard under a CONNECT
proxy; publish mechanics (HTTPS URL, hooks, `--base`). LOW findings
folded in: `commit_state` no longer exists; tier fragments would fail
validation; digest format; per-ticket `engine` unsupported by `setting()`;
`network` precedence; "mergeable" used for two things; `meute image bump`
dropped without a reason; Phase 7 had the engine writing a state file.

**2026-09-21, second pass on the rewrite: revise, then ship.** Four HIGH,
verified empirically by the reviewer with git 2.55 in a scratch repo, all
folded in: `cleanup()` would delete a tier-3 branch after any no-commit
stage because `BASE_SHA` was re-read from the branch tip → `base` in
`state/stages` (§4.2); `git fetch <branch>:<branch>` is refused when the
owner has the branch checked out or amended it, losing the run's commits
with the clone → pre-check plus the aside ref (§4.2); a hand-written
ticket had nowhere legal to keep stage state — writing it to
`state/tickets.yaml` clashes on the id and halts the fire → `state/stages`
for both sources (§4.1 rule 7); the drift gate asked for a `status=skipped`
line a step-over must not write → gate rewritten around the stub harness,
`doctor` restored (Phase 1, Phase 2). MEDIUM, folded in: `--branch` with
`default_branch` omitted; a local-path clone copies the whole object store
including purged history → `--no-local`; the review diff's `<base>` absent
from a single-branch clone → the recorded SHA; stage re-creation under
`runtime: host` hitting `-b` and the uniqueness rename; `resolve` blocked
by the tier-3 cap at steady state → stage entries exempt; no source for
`<owner>/<repo>` → rule 9; `state/prs` not gitignored; a branch deleted
mid-pipeline; preflight errors indistinguishable for demotion →
`stage=preflight`. LOW: `weekly_cost_usd`; `-u` inert with a URL;
`pr-body.md`'s writer; rule 6's home is `expand_tickets`; §5's attribution
to Atelier over-claimed; the review-engine derivation must be in the queue
entry; scout's token scope stated as deliberate.

**2026-09-21, third pass: ship as-is.** B1–B19 resolved; two MEDIUM
one-liners folded in before commit: a second refused fetch on the same
branch needs a forced, dated aside ref and terminates the ticket (§4.2);
a build with `commit=none` goes to `done` as *nothing to review* rather
than advancing onto an empty branch (§4.3).

**2026-09-27, claude token secret (`feat/claude-token-secret`).**

- **`code-reviewer` round one: 0 CRITICAL/HIGH, 2 MEDIUM, 5 LOW, all
  fixed** (§11, "Claude token secret").
  - The two MEDIUMs: the container path had lost its metered-billing
    defence, now `--unsetenv` on the host scrub's own list; and a claude
    entry off the proxied network is now refused at the preflight.
- **Codex round one: Warning (1 MEDIUM, 2 LOW).**
  - MEDIUM, fixed: a secret deleted between the preflight and the build
    was logged `stage=build` and could feed demotion. A failed claude
    container run now re-asks `podman secret exists`, and an exit status
    of 1 is logged `stage=preflight` with the preflight's detail. It
    never parses podman's stderr. Tested with a stub that holds the
    secret at the preflight and not after.
  - LOW, fixed: a rejected `MEUTE_CLAUDE_SECRET` was written raw to
    `state/log`. A tab or newline in it split the record, and the test
    showed that happening. It is now reported as "(value not shown)".
  - LOW, accepted: there is no real-podman regression test for the
    env-over-file precedence; see §11.
- **Codex round two: Warning (1 MEDIUM), fixed.** The re-check ran on any
  failed claude container run, so a secret deleted *while claude ran*
  would relabel claude's own failure as the preflight's -- though the
  container already held its token. It now runs only when podman itself
  failed (exit status 125: the container never started; measured for a
  missing secret on podman 5.8.7). A failure claude reports stays
  `stage=build`. Tested both ways: gone-after with rc 1 stays `build` with
  no re-check; gone-after with 125 is `preflight`; present with 125 is
  `build`.
- **Codex round three: Block (1 MEDIUM), fixed.** podman forwards the
  contained process's exit status, so claude's own 125 was
  indistinguishable from podman refusing a missing secret. A secret deleted
  while claude ran still relabelled claude's genuine failure, and the exit
  status alone cannot prove that a container never started.
  - The plan was `--cidfile`. The host measurement ruled it out: `--rm`
    deletes the cidfile with the container, so every run would have read
    as never-started (§11).
  - The fix uses `--pidfile` instead. `container_run` hands podman a fresh
    path outside `/out`'s host directory, because a started container
    could delete a file under `/out`. It sets `CONTAINER_STARTED` from
    that file, resets the flag on every call, and removes the file
    afterwards.
  - The relabel now requires never-started, rc 125, and the re-check's
    rc 1. The 125 conjunct keeps out a `container_argv` refusal (1) and
    the outer wall clock (124).
  - Tested with a stub that writes the pidfile only when it simulates a
    started container:
    - gone, never started, 125: `preflight`.
    - gone, started, claude's own 125: `build`, not re-checked.
    - gone, started, 1: `build`, not re-checked.
    - gone, never started, 124: `build`.
    - present, never started, 125: `build`.
  - A unit test pins the flag's reset, the pidfile's cleanup, and its
    location. All eight mutations of the new guards turned the two tests
    red.
    A ninth, the fail-closed default for an unset flag, is equivalent,
    because `container_run` always sets the flag.
- **Codex round four: Warning (1 LOW), fixed.** The pidfile logic held;
  the pidfile directory leaked when a signal ended the run inside
  `timeout`, since only `container_run`'s normal return removed it. It is
  now published as `CONTAINER_PIDDIR` and the runner's EXIT trap removes
  it (bash runs the EXIT trap on SIGTERM, checked). Tested with a stub that
  SIGTERMs the runner mid-engine.
- **Codex round five: Warning (2 LOW), fixed.** An inherited
  `CONTAINER_PIDDIR` would have been deleted by the runner's EXIT trap on a
  run that never called `container_run`; `lib/container.sh` now clears it
  at source time. `meute container probe`'s EXIT trap now removes the
  published directory too.
- **Codex round six: Warning (1 LOW), fixed.** `container_run` inside the
  codex preflight's command substitution runs in a subshell whose
  `CONTAINER_PIDDIR` no parent trap sees; systemd's stop signals every
  process in the unit, so the subshell could die holding its directory.
  In a subshell `container_run` now sets its own EXIT trap for the
  directory and lifts it on return. Round six's run also showed the SIGTERM
  test found its target from the process tree, which in Codex's harness
  was the suite itself; it now signals only the PID it launched, and the
  new session-wide test runs under `setsid -w` and refuses to fire in the
  suite's own session. GNU `timeout` moves itself into its own process
  group, which is why a group signal could not reproduce this and the test
  signals the session.
- **Codex round seven: Warning (1 LOW), accepted.** Everything else
  clean; full suite 1050 / 0 in Codex's harness, which the suite no longer
  endangers. The LOW: a unit-wide SIGTERM landing between `mktemp -d` and
  the trap going up can leave one empty `meute-pid-*` directory. No bash
  ordering closes it -- `mktemp` creates the directory before its name can
  be assigned to anything a trap reads -- and the cost is an empty
  directory in `$TMPDIR`. Recorded, not chased: seven rounds, and the
  findings had narrowed from credential fallback to this.
