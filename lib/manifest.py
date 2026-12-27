#!/usr/bin/env python3
"""Manifest reader for the meute fleet runner.

bin/run.sh shells out to this for anything that needs real YAML parsing.
Everything it prints is either JSON or JSON Lines so the caller can consume it
with jq instead of splitting fields by hand.

Subcommands
    validate <manifest>              -- schema check; exit 2 and explain on failure
    policy   <manifest>              -- policy block as a single JSON object
    scan     <manifest>              -- scan: section merged with its defaults, as one JSON
                                        object with configured true|false; exit 2 if invalid
    queue    <manifest> <slot>       -- candidate work items, one JSON object per line
    plan-queue <manifest> <file> <slot>
                                      -- validated, read-only entries staged by `meute plan --enqueue`
    render   <template> KEY=VAL ...  -- substitute {{KEY}} placeholders, print to stdout
    list-repos <manifest>            -- name+path for every repo, one JSON object per line
    list-tasks <manifest>            -- name+tier+writes_code+tools+plan_class for every task,
                                        one JSON object per line
    list-images <manifest>           -- runtime+image tag+digest for every repo, one JSON
                                        object per line; unvalidated on purpose
    list-stages <manifest>           -- every state/stages row, one JSON object per line,
                                        flagged when its key names no ticket
    add-repo <manifest> <json>       -- append a repo; refuses to write repos.yaml
    set-image-digest <manifest> <repo> <digest>
                                     -- pin a repo's image.digest; refuses to write repos.yaml
    set-budget <manifest> <cost|runs|codex> <amount> <actor> <reason> <expected>
                                     -- set the weekly ceiling (one line edit, comments kept);
                                        refuses to write repos.yaml; lib/budget.py
    show-budget <manifest>           -- the ceiling, any override, this week's spend (JSON)

The queue is *candidates only*. Gating that depends on live repo state (weekly
community share, tier-3 in-flight cap, cursor position) belongs to run.sh.

This file is the schema, the reader and the CLI. Three features live beside
it and are dispatched from here: lib/stages.py turns state/stages rows into
stage entries for the queue, lib/plan_queue.py decides what `meute plan` may
stage and expands the staged plan, and lib/manifest_write.py holds every
command that writes repos.local.yaml or state/tickets.yaml.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys

try:
    import yaml
except ImportError:  # pragma: no cover - environment problem, not a data problem
    sys.exit("meute: PyYAML is required (pip install --user PyYAML)")

# Run as `python3 lib/manifest.py` this module is `__main__`, yet lib/stages.py
# and lib/manifest_write.py import it as `manifest`. Without this alias Python
# would load a second copy under that name, with a second ManifestError that
# main()'s except clause below would never catch.
if __name__ == "__main__":
    sys.modules["manifest"] = sys.modules[__name__]

SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
VALID_SLOTS = ("daily", "weekly")
REQUIRED_TIER_KEYS = ("tools", "permission_mode", "writes_code")

# PRP-004 s4.1. Where a run executes, and what a tier's container may reach.
# `network` is a tier key and nothing else's: the blast radius of a task is
# the tier's to state, and a repo or ticket must not be able to widen it.
VALID_RUNTIMES = ("host", "container")
VALID_NETWORKS = ("none", "proxied")
VALID_ENGINES = ("claude", "codex")
# How many times a review's `changes` may send a tier-3 branch back to its builder
# (repos: `resolve_rounds`). The stage machine has stages for no more than these.
MAX_RESOLVE_ROUNDS = 2
# A tier with `collect:` has the runner gather its input before the engine
# starts: `github` the whole account (lib/gh_triage.py), `github-project` one
# upstream project (lib/gh_community.py). That input is third-party text, so
# the model reading it gets file reads and nothing else.
VALID_COLLECTORS = ("github", "github-project")
COLLECT_TOOLS = frozenset({"Read", "Grep", "Glob"})
# A task with `collect:` has the runner put its ticket's issue in the prompt,
# for the stages that edit code and so cannot be collecting tiers.
VALID_TASK_COLLECTORS = ("github-ticket",)
# An allow-list rule is a command prefix, which cannot constrain gh's
# arguments: any gh rule reaches arbitrary hosts and prints the environment.
# Matches a gh rule (a `g*` wildcard covers gh) and every spelling of an
# unrestricted Bash: bare, `Bash()` and `Bash(*)`. A guard against the obvious
# spellings and stale manifests, not proof against a wrapper that calls gh.
GH_RULE = re.compile(
    r"Bash(?:\(\s*(?:\)|\*|g\*|(?:\S*/)?gh(?=[\s:)*]))|(?![(\w]))")
# Many git subcommands take `--output=<path>` or run a command, so a rule for one
# approves writing anywhere. Only the three that do neither may be listed; any
# other git rule, and any wildcard that could widen into one, is refused. A guard
# against plain spellings: a wrapper such as `env git ...` is not detected.
GIT_RULE = re.compile(
    r"Bash\(\s*(?:[^\s()]*/)?(?:gi\*|git(?=[\s:)*])"
    r"(?!\s+(?:status|ls-files|rev-parse)(?=[\s:)])))")
# owner/name on github.com, the same shape lib/gh_triage.py accepts: no host,
# URL or leading "-".
UPSTREAM = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*/(?!\.{1,2}\Z)[A-Za-z0-9._-]+")
# A GitHub login, for a triage entry's `account:`. It cannot start with "-", so
# it is never read as a flag, and 39 characters is GitHub's limit, which a pasted
# token exceeds. Underscores are for managed-user logins.
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,38}")
# Atelier's immutable tag for this repo's overlay image, or the shared base
# image when the repo has no overlay. Anything else -- `latest`, a registry
# prefix, another project's overlay -- is not a pin.
IMAGE_TAG = re.compile(r"^agent-([A-Za-z0-9._-]+):g[0-9a-f]+$")
IMAGE_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
# The owner's GitHub repository, `owner/name`. It is the only source of the
# push URL and the `-R` for gh; nothing derives it from `git remote`.
# A state/stages key is one tab-separated field on one line, and lib/state.sh
# hands it to awk -v, which reads backslash escapes.
ROW_KEY_UNSAFE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\\]")
OWNER_REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")

POLICY_DEFAULTS = {
    "quota_floor_percent": 30,
    "quota_max_age_hours": None,
    "weekly_runs": None,
    "weekly_codex_runs": None,
    "weekly_cost_usd": None,
    # When the weekly budget window resets: "mon 15:00 America/New_York".
    # None keeps the ISO week of the host's local date. lib/week.py owns it.
    "week_reset": None,
    "community_share": 0.20,
    "tier3_max_in_flight": 3,
    "branch_prefix": "meute",
    # Host-health gate (lib/hostcheck.sh). 0 disables either check.
    "max_load_per_cpu": 2.0,
    "min_free_mb": 512,
    # `meute health --alert` pipes its text to this command line (D4); empty
    # means nothing is sent. Not overridable: lib/policy_override.py.
    "alert_cmd": "",
    # systemd OnCalendar strings. One item runs per fire, so cadence is the
    # lever that turns "fleet coverage" into "how often each repo is seen".
    "daily_calendar": "*-*-* 03:17:00",
    "weekly_calendar": "Sat *-*-* 04:41:00",
}

# The opt-in `scan:` section (lib/scan.py). Its presence opts in; every key has a
# default. An owner/name glob: only `*` and `?`, each half matched on its own.
SCAN_DEFAULTS = {
    "account": None,
    "include": ["*/*"],
    "exclude": [],
    "own_logins": [],
    "calendar": "hourly",
    "notify": None,
}
SCAN_PATTERN = re.compile(r"[A-Za-z0-9_.*?-]+/[A-Za-z0-9_.*?-]+")

ENTRY_DEFAULTS = {
    "engine": "claude",
    "model": "sonnet",
    "file_budget": 25,
    "timeout_seconds": 1800,
    "runtime": "host",
}


class ManifestError(Exception):
    """Raised for any manifest content the runner refuses to act on."""


def expand(path: str) -> str:
    return os.path.abspath(os.path.expanduser(os.path.expandvars(path)))


def repo_root(manifest: str) -> str:
    """Templates live in the meute checkout, not next to the manifest."""
    return os.environ.get("MEUTE_ROOT") or os.path.dirname(os.path.abspath(manifest))


def load(path: str) -> dict:
    if not os.path.isfile(path):
        raise ManifestError(f"manifest not found: {path}")
    with open(path, "r", encoding="utf-8") as handle:
        return parse_manifest(handle, path)


def parse_manifest(source, path: str) -> dict:
    data = yaml.safe_load(source)
    if data is None:
        raise ManifestError(f"manifest is empty: {path}")
    if not isinstance(data, dict):
        raise ManifestError("manifest root must be a mapping")
    if data.get("version") != 1:
        raise ManifestError(f"unsupported manifest version: {data.get('version')!r} (expected 1)")
    return data


def unknown_policy_keys(data: dict) -> list:
    """Keys under policy: that nothing reads; a typo here silently falls back to the default."""
    supplied = data.get("policy")
    if not isinstance(supplied, dict):
        return []
    return sorted(str(key) for key in supplied if key not in POLICY_DEFAULTS)


def merged_policy(data: dict) -> dict:
    policy = dict(POLICY_DEFAULTS)
    supplied = data.get("policy") or {}
    if not isinstance(supplied, dict):
        raise ManifestError("policy: must be a mapping")
    policy.update(supplied)
    floor = policy["quota_floor_percent"]
    if not isinstance(floor, int) or not 0 <= floor <= 100:
        raise ManifestError("policy.quota_floor_percent: must be an integer 0-100")
    max_age = policy["quota_max_age_hours"]
    if max_age is not None and (isinstance(max_age, bool) or not isinstance(max_age, (int, float)) or max_age <= 0):
        raise ManifestError("policy.quota_max_age_hours: must be a positive number")
    share = policy["community_share"]
    if not isinstance(share, (int, float)) or not 0.0 <= float(share) <= 1.0:
        raise ManifestError("policy.community_share: must be a number 0.0-1.0")
    cap = policy["tier3_max_in_flight"]
    if not isinstance(cap, int) or cap < 0:
        raise ManifestError("policy.tier3_max_in_flight: must be a non-negative integer")
    codex = policy["weekly_codex_runs"]
    if codex is not None and (type(codex) is not int or not 0 <= codex <= 2147483647):
        raise ManifestError("policy.weekly_codex_runs: expected an integer from 0 to 2147483647")
    runs, cost = policy["weekly_runs"], policy["weekly_cost_usd"]
    if runs is not None and cost is not None:
        raise ManifestError(
            "policy: set weekly_runs or weekly_cost_usd, not both - "
            "two ceilings means neither is the ceiling")
    if runs is not None and (not isinstance(runs, int) or runs < 1):
        raise ManifestError("policy.weekly_runs: must be a positive integer")
    if cost is not None and (not isinstance(cost, (int, float)) or float(cost) <= 0):
        raise ManifestError("policy.weekly_cost_usd: must be a positive number")
    if policy["week_reset"] is not None:
        import week
        try:
            week.parse_rule(policy["week_reset"])
        except week.WeekRuleError as err:
            raise ManifestError(f"policy.{err}") from None
    load = policy["max_load_per_cpu"]
    if isinstance(load, bool) or not isinstance(load, (int, float)) or not math.isfinite(load) or load < 0:
        raise ManifestError("policy.max_load_per_cpu: must be a number >= 0 (0 disables the load check)")
    free = policy["min_free_mb"]
    if isinstance(free, bool) or not isinstance(free, int) or free < 0:
        raise ManifestError("policy.min_free_mb: must be an integer >= 0 (0 disables the disk check)")
    alert = policy["alert_cmd"]
    if not isinstance(alert, str) or "\n" in alert:
        raise ManifestError("policy.alert_cmd: must be a one-line command string (empty sends nothing)")
    if not SAFE_NAME.match(str(policy["branch_prefix"])):
        raise ManifestError("policy.branch_prefix: must be a safe identifier")
    for key in ("daily_calendar", "weekly_calendar"):
        value = policy[key]
        # Validated for shape only; systemd is the authority on the grammar,
        # and install-timers runs `systemd-analyze calendar` on it.
        if not isinstance(value, str) or not value.strip() or "\n" in value:
            raise ManifestError(f"policy.{key}: must be a one-line systemd OnCalendar string")
    return policy


def checked_scan(data: dict) -> dict:
    """The scan: section over its defaults. `configured` is the key's presence:
    `scan: {}` opts in, and is falsy in Python.

    Values are never echoed: an account may be a token pasted in the wrong place.
    """
    scan = {"configured": "scan" in data, **SCAN_DEFAULTS}
    if not scan["configured"]:
        return scan
    supplied = data["scan"]
    if not isinstance(supplied, dict):
        raise ManifestError("scan: must be a mapping (write `scan: {}` for the defaults)")
    for key in supplied:
        # A misspelt exclude: or account: would widen the scan or unpin it.
        if key not in SCAN_DEFAULTS:
            raise ManifestError(
                f"scan.{key}: unknown field (known: {', '.join(SCAN_DEFAULTS)})")
    scan.update(supplied)
    account = scan["account"]
    if "account" in supplied and (not isinstance(account, str) or not LOGIN.fullmatch(account)):
        raise ManifestError(
            "scan.account: must be a GitHub login, as `gh auth status` shows it "
            "(quote one that is all digits)")
    for key in ("include", "exclude"):
        patterns = scan[key]
        if not isinstance(patterns, list) or not all(
                isinstance(item, str) and SCAN_PATTERN.fullmatch(item) for item in patterns):
            raise ManifestError(
                f"scan.{key}: must be a list of owner/name patterns "
                "(letters, digits, _ . - and the wildcards * ?)")
    if not scan["include"]:
        raise ManifestError(
            'scan.include: an empty list would scan nothing (leave it out for ["*/*"])')
    own = scan["own_logins"]
    if not isinstance(own, list) or not all(
            isinstance(login, str) and LOGIN.fullmatch(login) for login in own):
        raise ManifestError(
            "scan.own_logins: must be a list of GitHub logins, your other accounts "
            "(quote one that is all digits)")
    calendar = scan["calendar"]
    # Shape only; install-timers runs `systemd-analyze calendar` on it.
    if not isinstance(calendar, str) or not calendar.strip() or "\n" in calendar:
        raise ManifestError("scan.calendar: must be a one-line systemd OnCalendar string")
    if "notify" in supplied and scan["notify"] == "detail":
        # Removed, not downgraded: a message naming repositories is never sent.
        raise ManifestError("scan.notify: detail is no longer offered; notifications give "
                            "counts only (write counts, or leave it out for none)")
    if "notify" in supplied and scan["notify"] != "counts":
        raise ManifestError("scan.notify: must be counts (leave it out for none)")
    return scan


def warn(message: str) -> None:
    sys.stderr.write(f"meute/manifest: warning: {message}\n")


def warn_unsendable_scan(data: dict, scan: dict) -> None:
    policy = data.get("policy") if isinstance(data.get("policy"), dict) else {}
    if scan["notify"] and not policy.get("alert_cmd"):
        warn("scan.notify is set but policy.alert_cmd is empty: nothing will be sent")


def merged_defaults(data: dict) -> dict:
    defaults = dict(ENTRY_DEFAULTS)
    supplied = data.get("defaults") or {}
    if not isinstance(supplied, dict):
        raise ManifestError("defaults: must be a mapping")
    defaults.update(supplied)
    if defaults["engine"] not in VALID_ENGINES:
        raise ManifestError("defaults.engine: must be 'claude' or 'codex'")
    if defaults["runtime"] not in VALID_RUNTIMES:
        raise ManifestError("defaults.runtime: must be 'host' or 'container'")
    # Nothing under PRP-004 s4.1 has a fleet-wide value: egress is a tier's to
    # declare and the pin and the push are a repo's. A defaults key here would
    # be read by nothing and look like it was honoured.
    if "network" in supplied:
        raise ManifestError("defaults.network: set per tier, not in defaults")
    for key in ("image", "push", "auto_merge", "review"):
        if key in supplied:
            raise ManifestError(f"defaults.{key}: set per repo, not in defaults")
    return defaults


def checked_tiers(data: dict) -> dict:
    tiers = data.get("tiers")
    if not isinstance(tiers, dict) or not tiers:
        raise ManifestError("tiers: at least one tier must be declared")
    for name, tier in tiers.items():
        if not isinstance(tier, dict):
            raise ManifestError(f"tiers.{name}: must be a mapping")
        missing = [key for key in REQUIRED_TIER_KEYS if key not in tier]
        if missing:
            raise ManifestError(f"tiers.{name}: missing {', '.join(missing)}")
        if not isinstance(tier["writes_code"], bool):
            raise ManifestError(f"tiers.{name}.writes_code: must be true or false")
        # The web gate splits this on commas; a YAML list would read as "no
        # web tools" and wave a web tier through a plan that never allowed one.
        if not isinstance(tier["tools"], str):
            raise ManifestError(f"tiers.{name}.tools: must be a comma-separated string")
        if "review" in tier:
            raise ManifestError(f"tiers.{name}.review: set per repo, in a repos: entry")
        checked_tier_network(name, tier)
        checked_tier_collect(name, tier)
        checked_rules(f"tiers.{name}", tier)
    return tiers


def checked_tier_collect(name: str, tier: dict) -> None:
    """A collecting tier reads untrusted text, so it must have nothing to act with.

    No shell, no web, no edits, and no `allowed_tools`: under dontAsk a read
    outside the working directory is refused only while nothing pre-approves it.
    """
    if "collect" not in tier:
        return
    if tier["collect"] not in VALID_COLLECTORS:
        raise ManifestError(f"tiers.{name}.collect: must be 'github' or 'github-project'")
    tools = {tool.strip() for tool in tier["tools"].split(",") if tool.strip()}
    if (not tools <= COLLECT_TOOLS or tier["writes_code"]
            or tier["permission_mode"] != "dontAsk" or "allowed_tools" in tier):
        raise ManifestError(
            f"tiers.{name}.collect: a collecting tier reads untrusted text - it takes tools "
            "from Read,Grep,Glob only, permission_mode dontAsk, writes_code false "
            "and no allowed_tools")
    if tier["collect"] == "github" and tier.get("runtime") != "host":
        raise ManifestError(
            f"tiers.{name}.collect: an account-wide tier needs runtime host")


def checked_rules(where: str, source: dict) -> None:
    if GH_RULE.search(str(source.get("allowed_tools") or "")):
        raise ManifestError(
            f"{where}.allowed_tools: gh and unrestricted Bash rules are not allowed - the "
            "runner collects GitHub data itself (see tier2-scout and the reproduce task "
            "in repos.yaml)")
    if GIT_RULE.search(str(source.get("allowed_tools") or "")):
        raise ManifestError(
            f"{where}.allowed_tools: git rules other than status, ls-files and rev-parse are "
            "not allowed - others can write to any path (--output) or run commands; claude "
            "runs read-only git without a rule, so delete them")


def checked_tier_network(name: str, tier: dict) -> None:
    """Every tier states its egress, so a new tier cannot inherit one by omission.

    The one exception is a tier pinned to the host (tier2-web: WebFetch's
    domain wildcard cannot be expressed as a CONNECT allow-list), and there
    `network` means nothing -- a host run has the host's network -- so
    stating one is refused rather than ignored.
    """
    if "runtime" in tier and tier["runtime"] != "host":
        raise ManifestError(f"tiers.{name}.runtime: only 'host' may be set on a tier")
    if tier.get("runtime") == "host":
        if "network" in tier:
            raise ManifestError(f"tiers.{name}.network: meaningless on a runtime: host tier")
        return
    if "network" not in tier:
        raise ManifestError(
            f"tiers.{name}.network: required (none or proxied) unless the tier is runtime: host")
    if tier["network"] not in VALID_NETWORKS:
        raise ManifestError(f"tiers.{name}.network: must be 'none' or 'proxied'")


def checked_tasks(data: dict, tiers: dict, root: str) -> dict:
    tasks = data.get("tasks")
    if not isinstance(tasks, dict) or not tasks:
        raise ManifestError("tasks: at least one task must be declared")
    for name, task in tasks.items():
        if not SAFE_NAME.match(name):
            raise ManifestError(f"tasks.{name}: name must match {SAFE_NAME.pattern}")
        if not isinstance(task, dict):
            raise ManifestError(f"tasks.{name}: must be a mapping")
        if task.get("tier") not in tiers:
            raise ManifestError(f"tasks.{name}.tier: unknown tier {task.get('tier')!r}")
        template = task.get("template")
        if not template:
            raise ManifestError(f"tasks.{name}.template: required")
        if not os.path.isfile(os.path.join(root, template)):
            raise ManifestError(f"tasks.{name}.template: file not found: {template}")
        for slot in task.get("slots") or []:
            if slot not in VALID_SLOTS:
                raise ManifestError(f"tasks.{name}.slots: unknown slot {slot!r}")
        if not isinstance(task.get("portfolio", True), bool):
            raise ManifestError(f"tasks.{name}.portfolio: must be true or false")
        if not isinstance(task.get("on_request", False), bool):
            raise ManifestError(f"tasks.{name}.on_request: must be true or false")
        if "network" in task:
            raise ManifestError(f"tasks.{name}.network: network is a tier key only")
        if "review" in task:
            raise ManifestError(f"tasks.{name}.review: set per repo, in a repos: entry")
        # build_entry's setting() would honour this silently; the runtime is
        # a property of the repository being worked on, not of the chore.
        if "runtime" in task:
            raise ManifestError(
                f"tasks.{name}.runtime: runtime is set per repo or in defaults, not per task")
        if tiers[task["tier"]].get("collect") and "allowed_tools" in task:
            raise ManifestError(
                f"tasks.{name}.allowed_tools: tier {task['tier']} collects its input; "
                "its tools cannot be widened")
        checked_rules(f"tasks.{name}", task)
        if "collect" in task:
            if task["collect"] not in VALID_TASK_COLLECTORS:
                raise ManifestError(f"tasks.{name}.collect: must be 'github-ticket'")
            if not (task.get("requires_candidate_ticket") or task.get("requires_specced_ticket")):
                raise ManifestError(
                    f"tasks.{name}.collect: github-ticket needs a task that takes a ticket")
    return tasks


def checked_projects(data: dict, key: str, tasks: dict, root: str = "") -> list:
    projects = data.get(key) or []
    if not isinstance(projects, list):
        raise ManifestError(f"{key}: must be a list")
    if key == "triage":
        # Account-wide, not a checkout: the run only needs a working directory,
        # so default to this meute checkout and a stock spec. Host-run whatever
        # defaults.runtime says: gh is authenticated on the host.
        projects = [{"path": root or os.getcwd(),
                     "spec": "Source repos owned by the authenticated account and its orgs.",
                     "runtime": "host", **p}
                    if isinstance(p, dict) else p for p in projects]
    defaults = merged_defaults(data)
    seen = set()
    for project in projects:
        if not isinstance(project, dict):
            raise ManifestError(f"{key}: each entry must be a mapping")
        name = project.get("name")
        if not name or not SAFE_NAME.match(str(name)):
            raise ManifestError(f"{key}: entry name {name!r} must match {SAFE_NAME.pattern}")
        if name in seen:
            raise ManifestError(f"{key}: duplicate entry name {name!r}")
        seen.add(name)
        checked_rules(f"{key}.{name}", project)
        if not project.get("path"):
            raise ManifestError(f"{key}.{name}.path: required")
        if not project.get("spec"):
            raise ManifestError(f"{key}.{name}.spec: required (one line, injected into prompts)")
        if key == "community":
            # PRP-001 s9: no etiquette file, no contribution. A hard gate, not a
            # warning -- contributing to someone else's project without knowing
            # their AI policy is how contributors get banned.
            etiquette = project.get("etiquette")
            if not etiquette:
                raise ManifestError(
                    f"community.{name}.etiquette: required - write "
                    f"etiquette/{name}.yaml before adding this project")
            if not os.path.isfile(os.path.join(root, etiquette)):
                raise ManifestError(f"community.{name}.etiquette: file not found: {etiquette}")
            if not project.get("repo"):
                raise ManifestError(f"community.{name}.repo: required (owner/name, for gh queries)")
        for task_name in project.get("tasks") or []:
            if task_name not in tasks:
                raise ManifestError(f"{key}.{name}.tasks: undeclared task {task_name!r}")
        for ticket in project.get("tickets") or []:
            if not isinstance(ticket, dict) or not ticket.get("id"):
                raise ManifestError(f"{key}.{name}.tickets: every ticket needs an id")
            checked_ticket(f"{key}.{name}.tickets[{ticket['id']}]", ticket)
        checked_scope_fields(key, name, project)
        if key == "triage":
            checked_triage_fields(name, project)
        if "account" in project:
            checked_account(key, name, project["account"])
        checked_container_fields(key, name, project, defaults)
        checked_setup(key, name, project, defaults)
        files = project.get("worktree_files") or []
        if not isinstance(files, list):
            raise ManifestError(f"{key}.{name}.worktree_files: must be a list of relative paths")
        for rel in files:
            # Copied from the main checkout into every worktree. Relative and
            # inside the tree only: this exists for gitignored build plumbing
            # like local.properties, not for reaching anywhere else.
            if not isinstance(rel, str) or not rel or rel.startswith("/") \
                    or ".." in rel.split("/"):
                raise ManifestError(
                    f"{key}.{name}.worktree_files: {rel!r} must be a relative path inside the repo")
    return projects


def checked_scope_fields(key: str, name: str, project: dict) -> None:
    """`enabled:` (is this repo in scope?) and `clone:` (does meute keep the checkout?).

    `enabled: false` keeps an entry, its tasks and its reports, and takes it out
    of every slot; `meute repos` writes it. `clone:` marks a GitHub repository
    with no checkout of the owner's: lib/checkout.py makes one under
    state/checkouts/ and refreshes it before each run.
    """
    if "enabled" in project and not isinstance(project["enabled"], bool):
        raise ManifestError(f"{key}.{name}.enabled: must be true or false")
    if "clone" not in project:
        return
    where = f"{key}.{name}.clone"
    clone = project["clone"]
    if key != "repos":
        raise ManifestError(f"{where}: allowed on a repos: entry only")
    # The value is never echoed: a token may have been pasted in the wrong place.
    if not isinstance(clone, dict) or set(clone) != {"account"} \
            or not isinstance(clone["account"], str) or not LOGIN.fullmatch(clone["account"]):
        raise ManifestError(f"{where}: must be a mapping with one key, account: <GitHub login>")
    upstream = str(project.get("repo") or "")
    if not UPSTREAM.fullmatch(upstream):
        raise ManifestError(f"{key}.{name}.repo: required (owner/name) with clone:")
    # lib/checkout.py fetches into this directory, so it may never be one of the owner's.
    if not expand(str(project["path"])).endswith(f"/state/checkouts/{upstream}"):
        raise ManifestError(f"{key}.{name}.path: must be <meute>/state/checkouts/{upstream} with clone:")


# setup.env reaches the engine as well as the tests, so it may not steer either: no
# credential, no switch of login or billing, nothing a loader or git obeys.
SETUP_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
SETUP_ENV_REFUSED = re.compile(
    r"(PATH|HOME|TMPDIR|SHELL|IFS|ENV|BASH_ENV|NODE_OPTIONS"
    r"|(LD|DYLD|GIT|XDG|MEUTE|ANTHROPIC|CLAUDE|OPENAI|CODEX)_.*"
    r"|.*_(KEY|TOKEN|SECRET|PASSWORD|PROXY))", re.IGNORECASE)
SETUP_TIMEOUT = 900


def checked_setup(key: str, name: str, project: dict, defaults: dict) -> None:
    """`setup:`, what makes a fresh checkout's tests runnable (lib/repo_setup.sh)."""
    if "setup" not in project:
        return
    where = f"{key}.{name}.setup"
    setup = project["setup"]
    if key != "repos":
        raise ManifestError(f"{where}: allowed on a repos: entry only")
    if not isinstance(setup, dict):
        raise ManifestError(f"{where}: must be a mapping with run:")
    for field in setup:
        if field not in ("run", "test", "timeout_seconds", "env", "path"):
            raise ManifestError(f"{where}.{field}: unknown field (known: run, test, timeout_seconds, env, path)")
    if (project.get("runtime") or defaults["runtime"]) != "host":
        raise ManifestError(f"{where}: host runs only; a container's image carries its dependencies")
    if not isinstance(setup.get("run"), str) or not setup["run"].strip():
        raise ManifestError(f"{where}.run: required, one shell command")
    if "test" in setup and (not isinstance(setup["test"], str) or not setup["test"].strip()):
        raise ManifestError(f"{where}.test: must be one shell command")
    limit = setup.get("timeout_seconds", SETUP_TIMEOUT)
    if type(limit) is not int or not 1 <= limit <= 3600:
        raise ManifestError(f"{where}.timeout_seconds: must be a whole number from 1 to 3600")
    env = setup.get("env", {})
    if not isinstance(env, dict):
        raise ManifestError(f"{where}.env: must map a variable name to its value")
    for variable, value in env.items():
        if not isinstance(variable, str) or not SETUP_ENV_NAME.fullmatch(variable):
            raise ManifestError(f"{where}.env: every name must match {SETUP_ENV_NAME.pattern}")
        if SETUP_ENV_REFUSED.fullmatch(variable):
            raise ManifestError(f"{where}.env.{variable}: not allowed here")
        if type(value) not in (str, int) or not str(value).isprintable():
            raise ManifestError(f"{where}.env.{variable}: must be one line of text (quote true, false and "
                                "decimals)")
    path = setup.get("path", [])
    if not isinstance(path, list):
        raise ManifestError(f"{where}.path: must be a list of relative paths")
    for rel in path:
        if not isinstance(rel, str) or not re.fullmatch(r"[A-Za-z0-9._/-]+", rel) \
                or rel.startswith(("/", "-")) or {"", ".", ".."} & set(rel.split("/")):
            raise ManifestError(f"{where}.path: {rel!r} must be a relative path inside the repo")


def setup_entry(setup: dict) -> dict:
    return {"run": setup["run"], "timeout_seconds": setup.get("timeout_seconds", SETUP_TIMEOUT),
            "env": {name: str(value) for name, value in setup.get("env", {}).items()},
            "path": list(setup.get("path", [])),
            **({"test": setup["test"]} if "test" in setup else {})}


def in_scope(project: dict) -> bool:
    return project.get("enabled") is not False


TRIAGE_FIELDS = ("name", "path", "spec", "tasks", "account", "runtime", "default_branch",
                 "engine", "model", "file_budget", "timeout_seconds", "worktree_files")


def checked_triage_fields(name: str, project: dict) -> None:
    """What a repos: entry may say and a triage: entry may not."""
    for field in ("tickets", "allowed_tools", "image"):
        if field in project:
            raise ManifestError(f"triage.{name}.{field}: not allowed on a triage entry")
    # worktree_files copies files from the checkout to where the model reads, and
    # gh's own config could be one of them: refused where a token is pinned.
    if "account" in project and project.get("worktree_files"):
        raise ManifestError(
            f"triage.{name}.worktree_files: not allowed on an entry that pins account:")
    # An unread key here may be a misspelt account:, leaving the run unpinned.
    for field in project:
        if field not in TRIAGE_FIELDS:
            raise ManifestError(
                f"triage.{name}.{field}: unknown field on a triage entry "
                f"(known: {', '.join(TRIAGE_FIELDS)})")
    if project["runtime"] != "host":
        raise ManifestError(f"triage.{name}.runtime: a triage entry runs on the host only")


def checked_account(key: str, name: str, account) -> None:
    """The gh login account-wide triage is pinned to (lib/gh_triage.py).

    Present but empty is refused: whoever wrote it meant to pin an account. The
    value is never echoed, since it may be a token pasted in the wrong place.
    """
    if key != "triage":
        raise ManifestError(f"{key}.{name}.account: allowed on a triage entry only")
    if not isinstance(account, str) or not LOGIN.fullmatch(account):
        raise ManifestError(
            f"triage.{name}.account: must be a GitHub login, as `gh auth status` shows it "
            "(quote one that is all digits)")


def checked_triage_names(sections: dict) -> None:
    """Queue keys, reports/<name>/ and tickets are all keyed by name alone."""
    taken = {project["name"] for key in ("repos", "community") for project in sections[key]}
    for project in sections["triage"]:
        if project["name"] in taken:
            raise ManifestError(
                f"triage: entry name {project['name']!r} is already used under repos or community")


def checked_collect_task(key: str, project: dict, task_name: str, task: dict, tier: dict,
                         defaults: dict, root: str) -> None:
    """triage: takes collecting tasks and nothing else; they run nowhere else."""
    where = f"{key}.{project['name']}.tasks"
    collects = tier.get("collect")
    if key == "triage" and collects != "github":
        raise ManifestError(
            f"{where}: {task_name!r} is not account-wide - its tier {task['tier']!r} "
            "does not declare collect: github (see tier2-triage in repos.yaml)")
    if key != "triage" and collects == "github":
        raise ManifestError(f"{where}: {task_name!r} is account-wide and runs only under triage:")
    if collects == "github-project" and not UPSTREAM.fullmatch(str(project.get("repo") or "")):
        raise ManifestError(
            f"{key}.{project['name']}.repo: required (owner/name) by task {task_name!r} - "
            "add it or drop the task from this entry")
    # A ticket stage may have no upstream, but a malformed one would fail every run.
    if task.get("collect") and project.get("repo") \
            and not UPSTREAM.fullmatch(str(project["repo"])):
        raise ManifestError(
            f"{key}.{project['name']}.repo: must be owner/name for task {task_name!r}")
    checked_template_inputs(task_name, task, collects, root)
    engine = next((source["engine"] for source in (task, project, defaults)
                   if source.get("engine") is not None), None)
    if collects and engine != "claude":
        raise ManifestError(
            f"{where}: {task_name!r} must run on engine: claude - codex ignores the tier's "
            "tool list (set engine: claude on the task)")


def checked_template_inputs(task_name: str, task: dict, collects, root: str) -> None:
    """A template that reads collected data needs a definition that collects it.

    Without this a half-updated manifest runs and wastes the run on files that
    do not exist or an empty issue.
    """
    with open(os.path.join(root, task["template"]), "r", encoding="utf-8",
              errors="replace") as handle:
        body = handle.read()
    if "{{ISSUE_CONTENT}}" in body and task.get("collect") != "github-ticket":
        raise ManifestError(
            f"tasks.{task_name}.collect: its template needs collect: github-ticket "
            "(copy the task from repos.yaml)")
    if "meute-github-data" in body and collects != "github-project":
        raise ManifestError(
            f"tasks.{task_name}.tier: its template needs a tier with collect: github-project "
            "(copy tier2-scout from repos.yaml)")


def checked_ticket(where: str, ticket: dict) -> None:
    """The build engine is the ticket's to choose; the review engine never is.

    It is derived as the other engine when the stage entry is built, because
    a branch reviewed by the engine that wrote it is not a review. A field
    for it would be a way to make that happen.
    """
    if "network" in ticket:
        raise ManifestError(f"{where}.network: network is a tier key only")
    if "review" in ticket:
        raise ManifestError(f"{where}.review: set per repo, in a repos: entry")
    if "review_engine" in ticket:
        raise ManifestError(
            f"{where}.review_engine: not a field - the review engine is derived from engine")
    if "engine" in ticket and ticket["engine"] not in VALID_ENGINES:
        raise ManifestError(f"{where}.engine: must be 'claude' or 'codex'")


def checked_container_fields(key: str, name: str, project: dict, defaults: dict) -> None:
    """PRP-004 s4.1 rules 1-4, 8, 9 for one repos:/community: entry."""
    where = f"{key}.{name}"
    if "runtime" in project and project["runtime"] not in VALID_RUNTIMES:
        raise ManifestError(f"{where}.runtime: must be 'host' or 'container'")
    if "network" in project:
        raise ManifestError(f"{where}.network: network is a tier key only")
    # Missing is an error, not a default: an image that was not pinned is a
    # run in whatever `podman` resolves the tag to today. Checked against the
    # repo's DECLARED runtime, not each task's resolved one: a repo that says
    # container pins an image even while every task it has sits on a host-
    # pinned tier -- a pin is cheap, and the next task added would otherwise
    # need one nobody was told about.
    runtime = project.get("runtime") or defaults["runtime"]
    image = project.get("image")
    if runtime == "container" and not isinstance(image, dict):
        raise ManifestError(
            f"{where}.image: tag and digest are required when runtime is container")
    if image is not None:
        checked_image(where, name, image, runtime)
    push = project.get("push", False)
    if not isinstance(push, bool):
        raise ManifestError(f"{where}.push: must be true or false")
    if push and key != "repos":
        raise ManifestError(f"{where}.push: only repos: entries may push")
    auto_merge = project.get("auto_merge", False)
    if not isinstance(auto_merge, bool):
        raise ManifestError(f"{where}.auto_merge: must be true or false")
    if auto_merge:
        raise ManifestError(
            f"{where}.auto_merge: true is not supported - a draft PR is where meute stops")
    if key == "repos" and "repo" in project and not OWNER_REPO.match(str(project["repo"])):
        raise ManifestError(f"{where}.repo: {project['repo']!r} must be owner/name")
    if push and not project.get("repo"):
        raise ManifestError(f"{where}.repo: required (owner/name) when push is true")
    # Opt-in to the review stage's state/stages row. Off unless a repo says so.
    review = project.get("review", False)
    if not isinstance(review, bool):
        raise ManifestError(f"{where}.review: must be true or false")
    if "review" in project and key != "repos":
        raise ManifestError(f"{where}.review: only repos: entries may set review")
    rounds = project.get("resolve_rounds", 1)
    if type(rounds) is not int or not 1 <= rounds <= MAX_RESOLVE_ROUNDS:
        raise ManifestError(f"{where}.resolve_rounds: must be a whole number from 1 to {MAX_RESOLVE_ROUNDS}")
    if "resolve_rounds" in project and key != "repos":
        raise ManifestError(f"{where}.resolve_rounds: only repos: entries may set resolve_rounds")


def checked_image(where: str, name: str, image: dict, runtime: str) -> None:
    """Both halves of the pin when a container needs it; each half's shape whenever present."""
    if not isinstance(image, dict):
        raise ManifestError(f"{where}.image: must be a mapping with tag and digest")
    for field in ("tag", "digest"):
        if runtime == "container" and not image.get(field):
            raise ManifestError(f"{where}.image.{field}: required when runtime is container")
    tag, digest = image.get("tag"), image.get("digest")
    if tag is not None:
        match = IMAGE_TAG.match(str(tag))
        if not match or match.group(1) not in (name, "base"):
            raise ManifestError(
                f"{where}.image.tag: {tag!r} must be agent-{name}:g<hex> or agent-base:g<hex>")
    if digest is not None and not IMAGE_DIGEST.match(str(digest)):
        raise ManifestError(f"{where}.image.digest: must match {IMAGE_DIGEST.pattern}")


def tickets_path(root: str) -> str:
    return os.path.join(root, "state", "tickets.yaml")


def load_machine_tickets(root: str) -> dict:
    """Tickets written by `meute promote`.

    These live in state/tickets.yaml rather than repos.yaml on purpose: PyYAML
    cannot round-trip a file without destroying its comments, and repos.yaml is
    mostly hand-written documentation. Machine-written state gets its own file.
    """
    path = tickets_path(root)
    if not os.path.isfile(path):
        return {}
    with open(path, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    tickets = data.get("tickets") or {}
    if not isinstance(tickets, dict):
        raise ManifestError("state/tickets.yaml: 'tickets' must map repo name -> list")
    return tickets


def with_machine_tickets(project: dict, machine: dict) -> dict:
    """Copy of `project` whose ticket list also carries the machine-written ones.

    The machine-written source passes the same ticket gate as repos.yaml
    (PRP-001 s10): expand_tickets honours a ticket's `engine`, and a field
    the validator never saw is a field nobody chose.
    """
    extra = machine.get(project["name"]) or []
    if not extra:
        return project
    own = list(project.get("tickets") or [])
    seen = {str(ticket.get("id")) for ticket in own}
    for ticket in extra:
        if not isinstance(ticket, dict) or not ticket.get("id"):
            raise ManifestError(f"state/tickets.yaml[{project['name']}]: every ticket needs an id")
        identifier = str(ticket.get("id"))
        checked_ticket(f"state/tickets.yaml[{project['name']}][{identifier}]", ticket)
        if identifier in seen:
            raise ManifestError(
                f"ticket id {identifier!r} for {project['name']} exists in both "
                "repos.yaml and state/tickets.yaml - resolve the clash by hand")
        seen.add(identifier)
    return {**project, "tickets": own + list(extra)}


def load_etiquette(root: str, project: dict) -> dict:
    """A community project's contribution policy. Absent file is a hard error."""
    rel = project.get("etiquette")
    if not rel:
        return {}
    path = os.path.join(root, rel)
    with open(path, "r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ManifestError(f"{rel}: must be a mapping")
    policy = data.get("autonomous_agents", "allowed")
    if policy not in ("allowed", "banned"):
        raise ManifestError(f"{rel}.autonomous_agents: must be 'allowed' or 'banned'")
    return data


def bans_autonomous_agents(etiquette: dict) -> bool:
    """Some projects welcome AI-assisted work but forbid agent-authored contributions.

    ripgrep's AI_POLICY.md is the motivating case: 'Autonomous agents are not
    allowed to be used for contributing to this project.' Those are two separate
    axes, so `ai_policy` alone cannot express it. When agents are banned the
    project still permits read-only analysis, so scouting stays legal -- but
    nothing that authors a contribution may run.
    """
    return etiquette.get("autonomous_agents") == "banned"


def build_entry(kind: str, project: dict, task_name: str, task: dict,
                tier_name: str, tier: dict, defaults: dict, root: str) -> dict:
    """Flatten manifest layers into the single record run.sh consumes."""
    def setting(field):
        for source in (task, project, defaults):
            if field in source and source[field] is not None:
                return source[field]
        return None

    def allowlist():
        # A collecting tier takes none, whatever the project lists for the
        # stages that build and test.
        if tier.get("collect"):
            return ""
        for source in (task, project, tier):
            if source.get("allowed_tools"):
                return source["allowed_tools"]
        return ""

    image = project.get("image") if isinstance(project.get("image"), dict) else None
    return {
        # Only on a collecting tier, so every other entry reads as before.
        **({"collect": tier["collect"]} if tier.get("collect") else {}),
        **({"ticket_collect": task["collect"]} if task.get("collect") else {}),
        **({"account": project["account"]} if "account" in project else {}),
        **({"on_request": True} if task.get("on_request") else {}),
        # Said only when it is not the default. build_queue keeps an off repo's
        # entries (its stage rows and drafts still exist); cmd_queue drops them.
        **({} if in_scope(project) else {"enabled": False}),
        **({"clone": project["clone"]["account"]} if "clone" in project else {}),
        **({"setup": setup_entry(project["setup"])} if "setup" in project else {}),
        "kind": kind,
        "repo": project["name"],
        "path": expand(project["path"]),
        "spec": project["spec"],
        "default_branch": project.get("default_branch", ""),
        "upstream": project.get("repo", ""),
        "etiquette": project.get("etiquette", ""),
        "task": task_name,
        "tier": tier_name,
        "template": os.path.join(root, task["template"]),
        "tools": tier["tools"],
        "permission_mode": tier["permission_mode"],
        "allowed_tools": allowlist(),
        "writes_code": bool(tier["writes_code"]),
        "engine": setting("engine"),
        "model": setting("model"),
        "file_budget": setting("file_budget"),
        "timeout_seconds": setting("timeout_seconds"),
        "lenses": task.get("lenses") or [],
        "worktree_files": list(project.get("worktree_files") or []),
        # PRP-004: where this runs and in what. `network` is the tier's word
        # on egress and is empty for a host-pinned tier, which has the host's.
        "runtime": resolved_runtime(project, tier, defaults),
        "image": {"tag": str(image.get("tag", "")), "digest": str(image.get("digest", ""))}
                 if image else None,
        "network": tier.get("network", ""),
        "push": bool(project.get("push", False)),
        # Only for a tier-3 build -- a specced-ticket task on a tier that writes
        # code, and not the review tier itself -- whose repo opted in, so every
        # other entry reads exactly as before.
        **({"review": True} if project.get("review") and task.get("requires_specced_ticket")
           and tier.get("writes_code") and tier_name != REVIEW_TIER else {}),
        # Said only when it is not the default, and only to a ticket's task.
        **({"resolve_rounds": project["resolve_rounds"]}
           if project.get("resolve_rounds", 1) > 1 and task.get("requires_specced_ticket") else {}),
        "stage_entry": False,
    }


def resolved_runtime(project: dict, tier: dict, defaults: dict) -> str:
    """host | container. A tier pinned to the host wins over the repo's choice."""
    if tier.get("runtime") == "host":
        return "host"
    return project.get("runtime") or defaults["runtime"]


def checked_review_optin(sections: dict, machine: dict, tiers: dict) -> None:
    """What a repo with `review: true` needs before its first row can exist.

    A build on such a repo writes a state/stages row, and every later queue
    build reads it: anything the row would trip over is refused here, while
    the manifest is still the only thing wrong. A manifest where no repo opts
    in is not looked at, so it validates exactly as it did without the key.
    """
    opted = [project for project in sections["repos"] if project.get("review") is True]
    if not opted:
        return
    # A review row expands onto this tier; without it the queue stops.
    if REVIEW_TIER not in tiers:
        raise ManifestError(f"tiers.{REVIEW_TIER}: required when a repos: entry sets review: true")
    community = {project["name"] for project in sections["community"]}
    for project in opted:
        name = project["name"]
        # Rows are keyed <name>/<ticket>, with no section in the key.
        if name in community:
            raise ManifestError(
                f"repos.{name}.review: a community: entry is also named {name!r}, "
                "and state/stages rows are keyed by name")
        for ticket in with_machine_tickets(project, machine).get("tickets") or []:
            ticket_id = str(ticket.get("id", ""))
            if ROW_KEY_UNSAFE.search(ticket_id):
                raise ManifestError(
                    f"repos.{name}.tickets[{ticket_id!r}].id: no control character or "
                    "backslash when review is true -- the id is a state/stages row key")


def build_queue(data: dict, slot: str, root: str) -> list:
    """Personal repos first, community second - the 80/20 ordering is structural."""
    defaults = merged_defaults(data)
    tiers = checked_tiers(data)
    tasks = checked_tasks(data, tiers, root)
    entries = []
    machine = load_machine_tickets(root)
    stages = load_stages(root)
    sections = {key: checked_projects(data, key, tasks, root)
                for key in ("triage", "repos", "community")}
    checked_triage_names(sections)
    checked_review_optin(sections, machine, tiers)
    # Triage first: the 80/20 ordering stays structural, and open issues and
    # PRs are the cheapest signal there is.
    for kind, key in (("personal", "triage"), ("personal", "repos"), ("community", "community")):
        for project in sections[key]:
            project = with_machine_tickets(project, machine)
            if key == "triage" and project.get("tickets"):
                raise ManifestError(
                    f"triage.{project['name']}: tickets are not allowed on a triage entry "
                    "(check state/tickets.yaml)")
            for task_name in project.get("tasks") or []:
                task = tasks[task_name]
                checked_collect_task(key, project, task_name, task, tiers[task["tier"]], defaults,
                                     root)
            etiquette = load_etiquette(root, project) if kind == "community" else {}
            # A ticket mid-pipeline goes ahead of the repo's new work: its
            # branch is already one of the counted ones, and finishing it is
            # what frees the slot.
            in_flight, fresh = [], []
            for task_name in project.get("tasks") or []:
                task = tasks[task_name]
                slots = task.get("slots") or list(VALID_SLOTS)
                if slot not in slots:
                    continue
                tier_name = task["tier"]
                # Enforced here, not asked of the model: a project that bans
                # autonomous agents never gets a contribution-authoring task in
                # the queue at all.
                if bans_autonomous_agents(etiquette) and tiers[tier_name]["writes_code"]:
                    continue
                entry = build_entry(kind, project, task_name, task, tier_name,
                                    tiers[tier_name], defaults, root)
                if task.get("requires_specced_ticket"):
                    for item in expand_tickets(entry, project, stages, tiers, want_specced=True):
                        (in_flight if item["stage_entry"] else fresh).append(item)
                elif task.get("requires_candidate_ticket"):
                    fresh.extend(expand_tickets(entry, project, stages, tiers, want_specced=False))
                else:
                    fresh.append({**entry, "key": f"{entry['repo']}/{task_name}",
                                  "ticket_id": "", "ticket_title": "", "ticket_notes": ""})
            entries.extend(in_flight + fresh)
    return entries


def validate_manifest(data: dict, root: str) -> None:
    merged_policy(data)
    unknown = unknown_policy_keys(data)
    if unknown:
        warn(f"unknown policy key(s): {', '.join(unknown)}")
    # A warning, not a failure: a read-only side feature must not stop the fleet.
    # `meute scan` and `install-timers` do refuse an invalid section.
    try:
        warn_unsendable_scan(data, checked_scan(data))
    except ManifestError as error:
        warn(f"{error} -- the fleet runs without it; meute scan and install-timers refuse it")
    entries = [entry for slot in VALID_SLOTS for entry in build_queue(data, slot, root)]
    # A stranded state/stages row is not a reason to refuse the manifest, but
    # validate is the one step that runs exactly once per fire, so this is
    # where the journal hears about it.
    warn_unconsumed_rows(load_stages(root), consumed_keys(entries))


def cmd_validate(args: list) -> int:
    manifest = args[0]
    validate_manifest(load(manifest), repo_root(manifest))
    print(f"ok: {manifest}")
    return 0


def cmd_unknown_policy_keys(args: list) -> int:
    print("\n".join(unknown_policy_keys(load(args[0]))))
    return 0


def cmd_policy(args: list) -> int:
    data = load(args[0])
    print(json.dumps(merged_policy(data)))
    return 0


def cmd_scan_config(args: list) -> int:
    data = load(args[0])
    scan = checked_scan(data)
    warn_unsendable_scan(data, scan)
    print(json.dumps(scan))
    return 0


def cmd_queue(args: list) -> int:
    manifest, slot = args[0], args[1]
    if slot not in VALID_SLOTS:
        raise ManifestError(f"unknown slot {slot!r} (expected one of {', '.join(VALID_SLOTS)})")
    # --off: include repos switched off with `enabled: false`. For a run a person
    # asked for by name, and for counting drafts that still exist.
    # A roadmap's ticket is run by its driver alone (lib/roadmap.py), one named ticket a
    # fire: `--ticket` is that fire, `--no-roadmap` every other one, so pausing the
    # roadmap really stops it. With neither, both kinds, for whoever only counts them.
    options = list(args[2:])
    off = "--off" in options
    if off:
        options.remove("--off")
    only, timers = None, options == ["--no-roadmap"]
    if len(options) == 2 and options[0] == "--ticket":
        only = options[1]
    elif options and not timers:
        raise ManifestError("queue: expected MANIFEST SLOT [--off] [--no-roadmap | --ticket REPO/ID]")
    root = repo_root(manifest)
    for entry in build_queue(load(manifest), slot, root):
        if not off and not entry.get("enabled", True):
            continue
        if only is not None and f"{entry['repo']}/{entry['ticket_id']}" != only:
            continue
        if timers and (entry.get("roadmap") or entry.get("on_request")):
            continue
        print(json.dumps(entry))
    return 0


def cmd_render(args: list) -> int:
    template, assignments = args[0], args[1:]
    variables = {}
    for assignment in assignments:
        if "=" not in assignment:
            raise ManifestError(f"render: expected KEY=VALUE, got {assignment!r}")
        key, value = assignment.split("=", 1)
        variables[key] = value
    with open(template, "r", encoding="utf-8") as handle:
        body = handle.read()
    unresolved = set(re.findall(r"\{\{([A-Z0-9_]+)\}\}", body)) - set(variables)
    if unresolved:
        raise ManifestError(f"render: template {template} needs {', '.join(sorted(unresolved))}")
    for key, value in variables.items():
        body = body.replace("{{" + key + "}}", value)
    sys.stdout.write(body)
    return 0


def cmd_list_repos(args: list) -> int:
    """Raw name+path for every configured repo, personal and community.

    Deliberately does not validate or expand tasks/tickets -- `meute discover`
    only needs this to dedup against paths already configured, and a manifest
    with one broken entry elsewhere must not block that.
    """
    data = load(args[0])
    for key in ("repos", "community"):
        for project in data.get(key) or []:
            if not isinstance(project, dict) or not project.get("path"):
                continue
            print(json.dumps({
                "kind": key,
                "name": project.get("name", ""),
                "path": expand(str(project["path"])),
                **({} if in_scope(project) else {"enabled": False}),
            }))
    return 0


def cmd_list_tasks(args: list) -> int:
    """name + tier + writes_code + tools + plan_class for every declared task.

    The discovery picker uses writes_code and plan_class for its defaults.
    The planner and runner-side queue validator share the task classification.
    """
    data = load(args[0])
    tiers = checked_tiers(data)
    tasks = data.get("tasks")
    if not isinstance(tasks, dict):
        raise ManifestError("tasks: must be a mapping")
    for name, task in tasks.items():
        tier = tiers.get(task.get("tier")) if isinstance(task, dict) else None
        print(json.dumps({
            "name": name,
            "tier": task.get("tier") if isinstance(task, dict) else None,
            "writes_code": bool(tier["writes_code"]) if tier else None,
            "tools": tier.get("tools") if tier else None,
            "plan_class": plan_task_class(task, tier) if tier else None,
            "account_wide": bool(tier and tier.get("collect") == "github"),
            "needs_upstream": bool(tier and tier.get("collect") == "github-project"),
        }))
    return 0


def cmd_list_images(args: list) -> int:
    """Raw runtime + image pin for every configured repo, personal and community.

    `meute image bump` and `doctor` read this. Like list-repos it does not
    validate -- the manifest that needs a digest bump is exactly one that
    fails rule 1 today, and doctor exists to report a broken manifest.
    """
    data = load(args[0])
    defaults = data.get("defaults") if isinstance(data.get("defaults"), dict) else {}
    for key in ("repos", "community"):
        for project in data.get(key) or []:
            if not isinstance(project, dict) or not project.get("name"):
                continue
            image = project.get("image") if isinstance(project.get("image"), dict) else {}
            print(json.dumps({
                "kind": key,
                "name": project["name"],
                "runtime": project.get("runtime") or defaults.get("runtime") or ENTRY_DEFAULTS["runtime"],
                "tag": str(image.get("tag") or ""),
                "digest": str(image.get("digest") or ""),
            }))
    return 0


# The stage machine, the plan queue and the machine-write path import this
# module's schema by name, so they are imported here, below every definition
# they need: at this point `from manifest import ...` inside them resolves,
# and the queue builder, list-tasks and COMMANDS see their functions as
# plain names.
from plan_queue import cmd_plan_queue, plan_task_class  # noqa: E402
from stages import (  # noqa: E402
    REVIEW_TIER,
    cmd_list_stages,
    consumed_keys,
    expand_tickets,
    load_stages,
    warn_unconsumed_rows,
)
from manifest_write import (  # noqa: E402
    cmd_add_repo,
    cmd_add_ticket,
    cmd_mark_delivered,
    cmd_set_image_digest,
)
from policy_override import cmd_policy_check, cmd_policy_effective  # noqa: E402
from budget import cmd_set_budget, cmd_show_budget  # noqa: E402
from fleet_scope import cmd_show_scope  # noqa: E402
from scope_write import cmd_set_scope  # noqa: E402


COMMANDS = {
    "validate": (cmd_validate, 1),
    "policy": (cmd_policy, 1),
    "policy-effective": (cmd_policy_effective, 1),
    "policy-check": (cmd_policy_check, 3),
    "unknown-policy-keys": (cmd_unknown_policy_keys, 1),
    "scan": (cmd_scan_config, 1),
    "queue": (cmd_queue, 2),
    "plan-queue": (cmd_plan_queue, 3),
    "render": (cmd_render, 1),
    "add-ticket": (cmd_add_ticket, 3),
    "mark-delivered": (cmd_mark_delivered, 4),
    "list-repos": (cmd_list_repos, 1),
    "list-tasks": (cmd_list_tasks, 1),
    "list-images": (cmd_list_images, 1),
    "list-stages": (cmd_list_stages, 1),
    "add-repo": (cmd_add_repo, 2),
    "set-image-digest": (cmd_set_image_digest, 3),
    "set-budget": (cmd_set_budget, 6),
    "show-budget": (cmd_show_budget, 1),
    "show-scope": (cmd_show_scope, 1),
    "set-scope": (cmd_set_scope, 4),
}


def main(argv: list) -> int:
    if len(argv) < 2 or argv[1] not in COMMANDS:
        sys.stderr.write(__doc__ or "")
        return 2
    handler, minimum = COMMANDS[argv[1]]
    args = argv[2:]
    if len(args) < minimum:
        return fail(f"{argv[1]}: expected at least {minimum} argument(s)")
    try:
        return handler(args)
    except ManifestError as error:
        return fail(str(error))
    except OSError as error:
        return fail(f"{error.filename}: {error.strerror}")


def fail(message: str) -> int:
    sys.stderr.write(f"meute/manifest: {message}\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
