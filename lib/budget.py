"""`meute budget`: the weekly ceiling on meute's own consumption, shown and set.

policy.weekly_cost_usd (list-price dollars) or policy.weekly_runs (successful
runs) is the stop point of the self-budget gate (contrib/quota-self-budget.sh).
At most one may be set. policy.weekly_codex_runs is independent of both.

`set-budget` is the one machine writer of that line. It differs from the other
writers in lib/manifest_write.py in one way that matters here: it edits the
single line in the text and does not re-dump the document, because a live
repos.local.yaml carries long comments (and a private alert command) that
PyYAML would destroy. Everything else follows the same rule: refuse repos.yaml,
validate the document as it WILL be, back the old one up, then replace it
atomically. Every change is appended to state/budget-changes.log.

Imported by manifest.py for its COMMANDS table, after every name imported
below exists there; import manifest first, never this module on its own.
"""

from __future__ import annotations

import datetime
import decimal
import fcntl
import json
import os
import re
import stat

import yaml

from manifest import ManifestError, load, parse_manifest, repo_root
from manifest_write import refuse_tracked_manifest, replace_atomically, seed_missing_local, validate_merged

KINDS = {"cost": "weekly_cost_usd", "runs": "weekly_runs"}
CODEX_KEY = "weekly_codex_runs"
MAX_COST = decimal.Decimal(10000)
MAX_RUNS = 1000
LOG_NAME = "budget-changes.log"
ACTOR = re.compile(r"[A-Za-z0-9_.:@-]{1,64}")
KEY_LINE = re.compile(r"^(?P<indent>\s+)(?P<key>weekly_cost_usd|weekly_runs|weekly_codex_runs)\s*:(?P<tail>.*)$")
INDENTED_KEY = re.compile(r"^(?P<indent>\s+)[A-Za-z_][\w-]*\s*:")
TOP_KEY = re.compile(r"^[^\s#\-][^:\n]*:")
POLICY_LINE = re.compile(r"^policy:(?P<rest>.*)$")


def parse_amount(kind: str, text: str) -> str:
    """The value as it is written into the manifest, or ManifestError."""
    if kind == "cost":
        try:
            value = decimal.Decimal(str(text).strip())
        except decimal.InvalidOperation:
            raise ManifestError(f"weekly cost must be a number of dollars, not {text!r}") from None
        if not value.is_finite() or value <= 0 or value > MAX_COST:
            raise ManifestError(f"weekly cost must be more than 0 and at most {MAX_COST} dollars")
        if value != value.quantize(decimal.Decimal("0.01")):
            raise ManifestError("weekly cost takes at most two decimals (dollars and cents)")
        return f"{value:.2f}"
    if kind == "runs":
        if not re.fullmatch(r"[0-9]{1,6}", str(text).strip()) or not 1 <= int(text) <= MAX_RUNS:
            raise ManifestError(f"weekly runs must be a whole number from 1 to {MAX_RUNS}")
        return str(int(text))
    if kind == "codex":
        if text == "unlimited":
            return "null"
        if not re.fullmatch(r"[0-9]{1,10}", text) or int(text) > 2147483647:
            raise ManifestError("weekly Codex runs must be 0 to 2147483647 or unlimited")
        return str(int(text))
    raise ManifestError(f"unknown budget kind {kind!r} (cost, runs or codex)")


def _dollars(raw) -> str:
    """Two decimals as written; a value with more (5.004) is shown as it is, never rounded."""
    exact = decimal.Decimal(str(raw))
    return f"{exact:.2f}" if exact == exact.quantize(decimal.Decimal("0.01")) else str(exact)


def current(data: dict, codex=False) -> dict:
    """Return the selected manifest ceiling as a kind and a string value."""
    policy = data.get("policy") if isinstance(data.get("policy"), dict) else {}
    if codex:
        value = policy.get(CODEX_KEY)
        return {"kind": "codex", "value": str(value)} if value is not None else {"kind": None, "value": None}
    cost, runs = policy.get("weekly_cost_usd"), policy.get("weekly_runs")
    if cost is not None and runs is not None:
        raise ManifestError("policy: set weekly_runs or weekly_cost_usd, not both")
    if cost is not None:
        return {"kind": "cost", "value": _dollars(cost)}
    if runs is not None:
        return {"kind": "runs", "value": str(int(runs))}
    return {"kind": None, "value": None}


def describe(ceiling: dict) -> str:
    return f"{ceiling['kind']}:{ceiling['value']}" if ceiling["kind"] else "none"


def _without_ceiling(data: dict, codex=False) -> dict:
    policy = data.get("policy") if isinstance(data.get("policy"), dict) else {}
    edited = (CODEX_KEY,) if codex else KINDS.values()
    kept = {k: v for k, v in policy.items() if k not in edited}
    return {**{k: v for k, v in data.items() if k != "policy"}, "policy": kept}


def edit_text(text: str, key: str, value: str) -> str:
    """Set policy.<key>, replacing only a mutually exclusive fleet ceiling.

    Comment lines (including commented-out examples of either key) and every
    other line stay as they are; a trailing comment on the replaced line stays.
    """
    lines = text.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if POLICY_LINE.match(line)), None)
    if start is None:
        lead = "" if not text else ("" if text.endswith("\n") else "\n") + "\n"
        return f"{text}{lead}policy:\n  {key}: {value}\n"
    rest = POLICY_LINE.match(lines[start]).group("rest").split("#", 1)[0].strip()
    if rest:
        raise ManifestError(f"policy is written inline in this manifest ({rest}); edit it by hand")
    end = next((j for j in range(start + 1, len(lines)) if TOP_KEY.match(lines[j])), len(lines))
    indent = next((m.group("indent") for m in map(INDENTED_KEY.match, lines[start + 1:end]) if m), "  ")
    block, placed = [], False
    for line in lines[start + 1:end]:
        match = KEY_LINE.match(line)
        if not match or (match.group("key") == CODEX_KEY) != (key == CODEX_KEY):
            block.append(line)
        elif match.group("key") == key and not placed:
            comment = " #" + match.group("tail").split(" #", 1)[1].rstrip("\n") \
                if " #" in match.group("tail") else ""
            block.append(f"{match.group('indent')}{key}: {value}{comment}\n")
            placed = True
        # the other ceiling, and a duplicate of this one, are dropped
    if not placed:
        block.insert(0, f"{indent}{key}: {value}\n")
    before = lines[:start + 1]
    if before[-1] and not before[-1].endswith("\n"):
        before[-1] += "\n"
    return "".join(before + block + lines[end:])


def open_audit(root: str) -> int:
    """The log, opened before anything is changed so a broken log stops the change."""
    fd = os.open(os.path.join(root, "state", LOG_NAME),
                 os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ManifestError(f"budget set: {LOG_NAME} is not a regular file")
    return fd


def audit(fd: int, actor: str, old: dict, new: dict, reason: str, *, codex=False) -> None:
    reason = "".join(ch if ch.isprintable() else " " for ch in reason)
    reason = " ".join(reason.split())[:200]
    def label(ceiling):
        return "codex:unlimited" if codex and not ceiling["kind"] else describe(ceiling)

    row = "\t".join((datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                     actor, label(old), label(new), reason)) + "\n"
    try:
        os.write(fd, row.encode("utf-8"))
    finally:
        os.close(fd)


def cmd_set_budget(args: list) -> int:
    """set-budget MANIFEST KIND AMOUNT ACTOR REASON EXPECTED: one JSON line.

    A MANIFEST named repos.local.yaml that does not exist is created from the
    checkout's repos.yaml (no .bak: there is nothing to back up) and the line
    says `"created": true`; an existing one is backed up as before.

    KIND is cost, runs or codex. EXPECTED is "" or what the manifest must hold now
    (`cost:5.00`, `runs:20`, `codex:2`, `none`): a caller that read the ceiling first
    cannot overwrite a change somebody else made in between.
    """
    manifest, kind, amount, actor, reason, expected = args[:6]
    refuse_tracked_manifest("budget set", manifest)
    if not ACTOR.fullmatch(actor):
        raise ManifestError("budget set: the actor name must be 1-64 of letters, digits and _.:@-")
    value = parse_amount(kind, amount)
    target = os.path.realpath(manifest)
    root = repo_root(manifest)
    os.makedirs(os.path.join(root, "state"), mode=0o700, exist_ok=True)
    with open(os.path.join(root, "state", ".budget.lock"), "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        seed = seed_missing_local(manifest)
        created = seed is not None
        if created:
            text = seed
        else:
            with open(target, "r", encoding="utf-8", newline="") as handle:
                text = handle.read()
        if "\r" in text:
            raise ManifestError("budget set: this manifest has CRLF line ends; edit it by hand")
        try:
            old_data = parse_manifest(text, target)
        except yaml.YAMLError as err:
            raise ManifestError(f"budget set: cannot read {target}: {err}") from None
        codex = kind == "codex"
        old = current(old_data, codex)
        if expected and expected != describe(old):
            raise ManifestError(f"budget set: the ceiling changed meanwhile: expected {expected}, "
                                f"found {describe(old)}; read it again")
        new = {"kind": None, "value": None} if value == "null" else {"kind": kind, "value": value}
        validate_merged(old_data, root)
        if old == new and not created:
            print(json.dumps({"ok": True, "changed": False, "created": False, "old": old, "new": new}))
            return 0
        new_text = edit_text(text, CODEX_KEY if codex else KINDS[kind], value)
        try:
            new_data = parse_manifest(new_text, target)
        except yaml.YAMLError:
            raise ManifestError("budget set: this manifest's policy block cannot be edited safely; "
                                "edit it by hand") from None
        # The edit may change the ceiling and nothing else: any other difference in the
        # parsed document (a doubled policy:, a block scalar line, an anchor) means the
        # line surgery misread the file, so it is refused rather than written.
        if (current(new_data, codex) != new
                or _without_ceiling(new_data, codex) != _without_ceiling(old_data, codex)):
            raise ManifestError("budget set: this manifest's policy block cannot be edited safely; "
                                "edit it by hand")
        validate_merged(new_data, root)
        log_fd = open_audit(root)
        if created:
            replace_atomically(target, lambda handle: (os.fchmod(handle.fileno(), 0o600),
                                                       handle.write(new_text)))
        else:
            replace_atomically(f"{target}.bak", lambda handle: handle.write(text), mode_from=target)
            replace_atomically(target, lambda handle: handle.write(new_text))
        audit(log_fd, actor, old, new, reason, codex=codex)
    print(json.dumps({"ok": True, "changed": True, "created": created, "old": old, "new": new}))
    return 0


def week_spend(log_path: str, include) -> float:
    """Summed cost= of the state/log rows `include(line)` accepts (the current window, lib/week.py), as `meute status` adds it."""
    total = 0.0
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if not include(line):
                    continue
                for field in line.rstrip("\n").split("\t"):
                    if field.startswith("cost="):
                        try:
                            cost = float(field[5:])
                        except ValueError:
                            continue
                        if cost > 0:
                            total += cost
    except FileNotFoundError:
        pass
    return total


def cmd_show_budget(args: list) -> int:
    """show-budget MANIFEST: one JSON line with the ceiling, any override, the week's spend."""
    print(json.dumps(budget_view(args[0])))
    return 0


def budget_view(manifest: str) -> dict:
    from policy_override import now_epoch, resolve
    data = load(manifest)
    root = repo_root(manifest)
    override_file = os.environ.get("POLICY_OVERRIDE_FILE") or os.path.join(root, "state", "policy-override")
    policy, applied, _ignored = resolve(data, override_file, now_epoch())
    effective = ({"kind": "cost", "value": f"{float(policy['weekly_cost_usd']):.2f}"}
                 if policy.get("weekly_cost_usd") is not None else
                 {"kind": "runs", "value": str(int(policy["weekly_runs"]))}
                 if policy.get("weekly_runs") is not None else {"kind": None, "value": None})
    import week as weeks
    win = weeks.current(policy)
    week = win.label
    spent = round(week_spend(os.path.join(root, "state", "log"),
                               lambda line: weeks.row_in_window(line, win, weeks.rule_from_policy(policy))), 2)
    out = {"manifest": current(data), "effective": effective,
           "override": [key for key in applied if key in KINDS.values()],
           "week": week, "week_reset": policy.get("week_reset"),
           "window_start": win.start.isoformat(timespec="minutes"),
           "resets_at": win.end.isoformat(timespec="minutes"),
           "spent_usd": spent, "spent": f"{spent:.2f}"}
    if policy[CODEX_KEY] is not None:
        from codex_limit import reservations
        try:
            used, _ = reservations(os.path.join(root, "state", "codex-runs"), policy)
        except (OSError, ValueError, OverflowError):
            used = None
        out["codex"] = {"limit": policy[CODEX_KEY], "used": used}
    if effective["kind"] == "cost":
        out["remaining_usd"] = round(max(float(effective["value"]) - spent, 0.0), 2)
        out["remaining"] = f"{out['remaining_usd']:.2f}"
    return out
