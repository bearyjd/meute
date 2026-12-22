#!/usr/bin/env python3
"""`meute repos`: which repos meute works on, and how thinly it is spread.

    meute repos [--json] [--github]        what is in scope, off and not added
    meute repos on|off NAME...             bring repos into scope, or rest them
    meute repos add PATH|OWNER/NAME [--spec TEXT] [--name NAME] [--account LOGIN] [--off]
                                           a local checkout, or a GitHub repo meute clones
    meute repos fit WEEKS [--apply]        the scope that gets every repo a run within
                                           WEEKS at today's capacity; --apply writes it
    meute repos review NAME|OWNER/NAME [--task TASK] [--account LOGIN]
                                           one read-only report, now

`off` keeps a repo's tasks, spec and reports; nothing is ever deleted. `review` of a
GitHub repo that is not configured adds it switched off first, so it is reviewed once
and never scheduled. Only `review` starts a model.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys

import manifest as m
from fleet_scope import scope_view
from gh_origin import REPO_NAME_RE
from scope_write import change


def every(weeks) -> str:
    """A wait in weeks, in words."""
    if weeks is None:
        return "unknown"
    days = weeks * 7
    if days < 1.5:
        return "every day"
    if days < 14:
        return f"every {round(days)} days"
    if weeks < 9:
        return f"every {weeks:.1f}".removesuffix(".0") + " weeks"
    return f"every {round(weeks / 4.345)} months"


def fit(repos: list, runs, weeks: float) -> tuple[list, list, int]:
    """(names to switch on, names to switch off, how many fit): the best-ranked repos
    that each get a run within `weeks`. The same rule as fitScope in tui/web/repos.js."""
    room = max(1, math.floor(runs * weeks + 1e-9))
    ranked = sorted((row for row in repos if row["state"] != "new"), key=lambda row: row["rank"])
    keep = {row["name"] for row in ranked[:room] if row["ready"]}
    return ([row["name"] for row in ranked if row["state"] == "off" and row["name"] in keep],
            [row["name"] for row in ranked if row["state"] == "on" and row["name"] not in keep], room)


def headline(view: dict) -> list:
    cap = view["capacity"]
    on = sum(row["state"] == "on" for row in view["repos"])
    runs = cap["runs_per_week"]
    lines = [f"{on} in scope, {every(on / runs) if runs else 'never'} each"
             if on else "nothing in scope"]
    why = {"timers": "set by the timers", "budget": "set by the weekly ceiling",
           "no-timers": "no timer is installed: run `meute install-timers`",
           "unknown": "the timer schedule could not be read"}[cap["limited_by"]]
    lines.append(f"capacity: {runs if runs is not None else '?'} runs a week ({why})".replace(".0 runs", " runs"))
    money = f"spent this week: ${cap['spent']}"
    if cap["ceiling"]["kind"] == "cost":
        money += f" of ${cap['ceiling']['value']}"
    elif cap["ceiling"]["kind"] == "runs":
        money += f" (ceiling {cap['ceiling']['value']} runs)"
    if cap["avg_cost"] is not None:
        money += f"; a run costs about ${cap['avg_cost']:.2f}"
        if runs:
            money += f", so about ${runs * cap['avg_cost']:.2f} a week"
    lines.append(money)
    if not cap["host"]["ok"]:
        lines.append("this host is busy or low on disk right now: a run started now would be skipped")
    if cap["held_until"]:
        lines.append(f"the fleet is paused until {cap['held_until']}")
    return lines


def table(view: dict, github: list | None) -> None:
    for line in headline(view):
        print(line)
    titles = {"on": "IN SCOPE", "off": "OFF", "new": "NOT ADDED (local checkouts)"}
    width = min(36, max([len(row["name"]) for row in view["repos"]] or [4]))
    for state, title in titles.items():
        rows = [row for row in view["repos"] if row["state"] == state]
        if not rows:
            continue
        print(f"\n{title} ({len(rows)})")
        for row in sorted(rows, key=lambda row: row["name"].lower()):
            cost = f"${row['avg_cost']:.2f}/run" if row["avg_cost"] is not None else "-"
            ready = "" if row["ready"] else "  CHECKOUT MISSING"
            print(f"  {row['name']:<{width}}  last run {row['last_run'][:10] or 'never':<10}  "
                  f"{cost:>10}  {row['github'] or row['path']}{ready}")
    if github is not None:
        here = {str(row["github"]).lower() for row in view["repos"]}
        rest = [row for row in github if row["name"].lower() not in here]
        print(f"\nON GITHUB ONLY ({len(rest)})")
        for row in rest:
            print(f"  {row['name']}  {'private' if row['private'] else 'public'}  {row['description']}".rstrip())
    if view["incomplete"]:
        print("\nsome checkouts were not read in time; run it again")


def github_call(*args: str) -> dict:
    done = subprocess.run([sys.executable, "-B", os.path.join(os.path.dirname(__file__), "gh_repos.py"), *args],
                          capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if done.returncode != 0:
        raise m.ManifestError(done.stderr.strip() or "GitHub could not be read")
    return json.loads(done.stdout)


def account_for(view: dict, given: str | None) -> str:
    account = given or view["account"]
    if not account:
        raise m.ManifestError("which GitHub account? pass --account LOGIN, or set scan.account in the manifest")
    return account


def add(path: str, view: dict, target: str, *, spec=None, name=None, account=None, enabled=True) -> str:
    """Add one repo; returns the name it got."""
    item: dict = {"enabled": enabled, **({"name": name} if name else {})}
    if REPO_NAME_RE.fullmatch(target) and not os.path.isdir(target):
        account = account_for(view, account)
        found = github_call("show", "--account", account, "--repo", target)
        item |= {"github": found["name"], "account": account}
        spec = spec or found["description"]
    else:
        item["path"] = os.path.abspath(os.path.expanduser(target))
    if not spec and sys.stdin.isatty():
        spec = input("One line on what it is (goes into every prompt): ")
    done = change(path, {"expect": view["revision"], "add": [{**item, "spec": spec or ""}],
                         "any_path": True}, "cli", "")
    return done["added"][0]


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="meute repos", allow_abbrev=False, description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    top.add_argument("--manifest", required=True, help=argparse.SUPPRESS)
    top.add_argument("--json", action="store_true")
    top.add_argument("--github", action="store_true")
    top.add_argument("--account")
    sub = top.add_subparsers(dest="verb")
    for verb in ("on", "off"):
        sub.add_parser(verb, allow_abbrev=False).add_argument("names", nargs="+")
    one = sub.add_parser("add", allow_abbrev=False)
    one.add_argument("target")
    one.add_argument("--off", action="store_true")
    for flag in ("--spec", "--name", "--account"):
        one.add_argument(flag)
    fits = sub.add_parser("fit", allow_abbrev=False)
    fits.add_argument("weeks", type=float)
    fits.add_argument("--apply", action="store_true")
    look = sub.add_parser("review", allow_abbrev=False)
    look.add_argument("target")
    for flag in ("--task", "--account"):
        look.add_argument(flag)
    return top


def review(args, view: dict, root: str) -> int:
    row = next((row for row in view["repos"] if row["state"] != "new" and
                args.target.lower() in (row["name"].lower(), str(row["github"]).lower())), None)
    task = args.task or view["review_tasks"][0]
    if task not in view["review_tasks"]:
        raise m.ManifestError("review runs one of: " + ", ".join(view["review_tasks"]))
    name = row["name"] if row else add(args.manifest, view, args.target, account=args.account,
                                       spec=None, enabled=False)
    if row and task not in row["reviews"]:
        raise m.ManifestError(f"{name} does not list {task}; it has: {', '.join(row['reviews']) or 'none'}")
    if not row:
        print(f"added {name}, switched off: it is reviewed now and not scheduled", file=sys.stderr)
    run = os.path.join(root, "bin", "run.sh")
    os.execv(run, [run, view["task_slots"][task][-1], "--source", "manifest", "--repo", name, "--task", task])


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    try:
        root = m.repo_root(args.manifest)
        view = scope_view(args.manifest)
        if args.verb is None:
            listing = github_call("list", "--detail", "--account", account_for(view, args.account))["repos"] \
                if args.github else None
            if args.json:
                print(json.dumps(view if listing is None else {**view, "github": listing}))
            else:
                table(view, listing)
            return 0
        if args.verb == "add":
            name = add(args.manifest, view, args.target, spec=args.spec, name=args.name,
                       account=args.account, enabled=not args.off)
            print(f"added {name}" + (", switched off" if args.off else ", in scope"))
            return 0
        if args.verb == "review":
            return review(args, view, root)
        if args.verb == "fit":
            runs = view["capacity"]["runs_per_week"]
            if not runs or not 0 < args.weeks <= 520:
                raise m.ManifestError("fit needs a known, running schedule and 1 to 520 weeks")
            on, off, room = fit(view["repos"], runs, args.weeks)
            print(f"{room} repo(s) fit a run each within {args.weeks:g} week(s) at {runs:g} runs a week")
            ranked = [row for row in view["repos"] if row["state"] == "on"]
            need = math.ceil(len(ranked) / args.weeks)
            if need > runs:
                cost = view["capacity"]["avg_cost"]
                print(f"or keep all {len(ranked)} with {need} runs a week"
                      + (f" (about ${need * cost:.2f})" if cost else "")
                      + ": raise policy.daily_calendar, then `meute install-timers`")
            for title, names in (("on ", on), ("off", off)):
                if names:
                    print(f"  {title}: {' '.join(names)}")
            if not on and not off:
                print("  nothing to change")
                return 0
            if not args.apply:
                print("nothing written; repeat with --apply")
                return 0
            payload = {"enable": on, "disable": off}
        else:
            payload = {"enable" if args.verb == "on" else "disable": args.names}
        done = change(args.manifest, {"expect": view["revision"], **payload}, "cli", args.verb)
        print("; ".join(f"{verb}: {', '.join(done[verb])}" for verb in ("enabled", "disabled")
                        if done[verb]) or "nothing to change")
        return 0
    except m.ManifestError as exc:
        text = re.sub(r"^(set-scope|meute): ", "", str(exc))
        sys.stderr.write(f"meute: repos: {text}\n")
        return 2


if __name__ == "__main__":
    sys.exit(main())
