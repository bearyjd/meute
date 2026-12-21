"""Create the first private host manifest. Never install timers or launch an engine."""
import argparse
import fcntl
import os
from pathlib import Path
import re
import subprocess
import tempfile

import manifest
import budget
import manifest_write
import yaml


def options():
    parser = argparse.ArgumentParser(
        prog="meute init", allow_abbrev=False,
        description="Create repos.local.yaml without replacing an existing file. "
                    "Run without arguments for an empty fleet. No runs or timers are started.")
    parser.add_argument("--interactive", action="store_true", help="prompt for settings instead of using flags")
    parser.add_argument("--repo", metavar="PATH",
                        help="root of a Git checkout with a commit for one read-only weekly architecture review")
    parser.add_argument("--engine", choices=manifest.VALID_ENGINES, help="engine for --repo (default claude)")
    parser.add_argument("--weekly-cost", metavar="USD", help="fleet ceiling for reported cost")
    parser.add_argument("--weekly-codex-runs", metavar="N|unlimited",
                        help="independent Codex attempt limit (0 pauses Codex, unlimited removes the cap)")
    parser.add_argument("--weekly-at", metavar="DAY HH:MM", help="weekly timer setting, e.g. 'Sat 09:00' local time")
    args = parser.parse_args()
    if os.environ.get("MEUTE_MANIFEST"):
        parser.error("unset MEUTE_MANIFEST before creating repos.local.yaml")
    args.has_settings = any(v is not None for k, v in vars(args).items() if k != "interactive")
    if args.interactive and args.has_settings:
        parser.error("use --interactive alone")
    return args


def prompt(args):
    args.repo = input("Git checkout for weekly architecture review (blank for an empty fleet): ").strip() or None
    if args.repo:
        args.engine = input("Engine (claude or codex, default claude): ").strip() or "claude"
        if args.engine not in manifest.VALID_ENGINES:
            raise ValueError("engine must be claude or codex")
    args.weekly_cost = input("Weekly reported cost ceiling in USD (blank to omit): ").strip() or None
    args.weekly_codex_runs = input("Weekly Codex attempts (0 pauses Codex, blank to omit): ").strip() or None
    args.weekly_at = input("Weekly timer, e.g. Sat 09:00 (blank for the shipped default): ").strip() or None


def git(root, *args):
    # The user's current Git context must not select a different checkout.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return subprocess.run(["git", "-C", str(root), *args], env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)


def project(path, engine):
    repo = Path(path).expanduser().resolve()
    if not path or not manifest.SAFE_NAME.fullmatch(repo.name):
        raise ValueError("use a checkout name beginning with a letter or digit, followed by letters, digits, dots, _ or -")
    if not str(repo).isprintable() or "$" in str(repo):
        raise ValueError("checkout path contains an unsupported character")
    if (not repo.is_dir() or git(repo, "rev-parse", "--show-toplevel").stdout != os.fsencode(repo) + b"\n"
            or git(repo, "rev-parse", "--verify", "HEAD^{commit}").returncode):
        raise ValueError("--repo must name the root of a Git checkout with a commit")
    return {"name": repo.name, "path": str(repo), "spec": f"Architecture of {repo.name}",
            "runtime": "host", "engine": engine, "tasks": ["architecture-review"]}


def render(root, target, args):
    text = manifest_write.seed_missing_local(str(target))
    if text is None:
        if os.path.lexists(target):
            raise ValueError("repos.local.yaml already exists, left unchanged")
        raise ValueError("expected a fresh Meute checkout with repos.yaml")
    expected = manifest.parse_manifest(text, str(target))
    policy = expected.get("policy")
    if (not isinstance(policy, dict) or expected.get("repos") != []
            or expected.get("community") or expected.get("triage")):
        raise ValueError("expected the shipped repos.yaml with a policy and empty fleet")
    if args.engine and not args.repo:
        raise ValueError("--engine requires --repo")
    if args.repo is not None:
        item = project(args.repo, args.engine or "claude")
        expected["repos"] = [item]
        replacement = yaml.safe_dump({"repos": [item]}, sort_keys=False).rstrip()
        if text.count("\nrepos: []\n") != 1:
            raise ValueError("expected the shipped empty repos list")
        text = text.replace("\nrepos: []\n", f"\n{replacement}\n")
    for kind, key, amount in (("cost", "weekly_cost_usd", args.weekly_cost),
                              ("codex", "weekly_codex_runs", args.weekly_codex_runs)):
        if amount is not None:
            value = budget.parse_amount(kind, amount)
            text = budget.edit_text(text, key, value)
            policy[key] = yaml.safe_load(value)
    if args.weekly_at is not None:
        if not re.fullmatch(r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun) ([01][0-9]|2[0-3]):[0-5][0-9]", args.weekly_at):
            raise ValueError("--weekly-at expects a day and local time, e.g. 'Sat 09:00'")
        day, clock = args.weekly_at.split()
        calendar = f"{day} *-*-* {clock}:00"
        if "\npolicy:\n" not in text or "weekly_calendar" in policy:
            raise ValueError("expected the shipped policy block without a custom calendar")
        policy["weekly_calendar"] = calendar
        text = text.replace("\npolicy:\n", f'\npolicy:\n  weekly_calendar: "{calendar}"\n', 1)
    data = manifest.parse_manifest(text, str(target))
    # Preserve shipped comments while ensuring the line edits changed only the requested settings.
    if data != expected:
        raise ValueError("cannot safely edit this repos.yaml, expected the shipped starter")
    manifest.validate_manifest(data, str(root))
    daily = manifest.build_queue(data, "daily", str(root))
    weekly = manifest.build_queue(data, "weekly", str(root))
    if daily or len(weekly) != len(data["repos"]):
        raise ValueError("expected only one weekly job per enrolled repo")
    if weekly:
        job, repo = weekly[0], data["repos"][0]
        if (job["writes_code"] or job["runtime"] != "host" or job["task"] != "architecture-review"
                or job["engine"] != repo["engine"] or job["path"] != repo["path"]
                or job["permission_mode"] != "dontAsk" or job["allowed_tools"]
                or job["tools"] != "Read,Grep,Glob"):
            raise ValueError("expected the shipped read-only architecture review")
    return text, manifest.merged_policy(data)["weekly_calendar"]


def main():
    args = options()
    if not os.environ.get("MEUTE_ROOT"):
        raise ValueError("run bin/meute init from a Meute Git checkout")
    root = Path(os.environ["MEUTE_ROOT"])
    target = root / "repos.local.yaml"
    if os.path.lexists(target):
        if target.is_symlink() or not target.is_file():
            raise ValueError("repos.local.yaml is a link or non-regular file, left unchanged")
        if args.interactive or args.has_settings:
            raise ValueError("repos.local.yaml already exists, use meute budget set or edit it directly")
        print("repos.local.yaml already exists, left unchanged. Run bin/run.sh --validate to check it.")
        return
    ignored = git(root, "check-ignore", "-q", "--", target.name).returncode
    if ignored not in (0, 1):
        raise ValueError("cannot verify ignore rules, use a working Git checkout of Meute")
    if ignored:
        raise ValueError("repos.local.yaml must be gitignored in this checkout")
    if args.interactive:
        prompt(args)
    text, calendar = render(root, target, args)
    # Serialize first creation with budget set. Link a complete owner-only
    # file into place so even an unrelated concurrent writer wins safely.
    state = root / "state"
    state.mkdir(exist_ok=True, mode=0o700)
    with (state / ".budget.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with tempfile.NamedTemporaryFile(dir=root, prefix=".repos.local.", mode="w", encoding="utf-8") as tmp:
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
            try:
                os.link(tmp.name, target)
            except FileExistsError:
                raise ValueError("repos.local.yaml already exists, left unchanged") from None
            except OSError as exc:
                raise ValueError(f"cannot install repos.local.yaml ({exc.strerror}). "
                                 "Use a writable checkout on a filesystem supporting hard links.") from None
    print("Created private repos.local.yaml. No jobs or timers started.")
    if args.repo:
        if args.engine == "codex":
            print("Configure MEUTE_CODEX_QUOTA_CMD before running Codex. Codex reports no dollar cost.")
        print("Check selection and quota gates with bin/run.sh weekly --dry-run")
    else:
        print("Add projects to repos.local.yaml, then run bin/run.sh --validate")
    print("Inspect limits with bin/meute budget show and readiness with bin/meute doctor")
    print(f"Weekly calendar is {calendar}. To enable both slots later, see bin/meute install-timers in README.md.")


if __name__ == "__main__":
    try:
        main()
    except (EOFError, KeyboardInterrupt):
        raise SystemExit("meute init: setup interrupted") from None
    except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired, yaml.YAMLError,
            manifest.ManifestError) as error:
        raise SystemExit(f"meute init: {error}") from None
