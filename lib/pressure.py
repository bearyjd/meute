#!/usr/bin/env python3
"""`meute pressure`: the reading PRP-002 section 0 gates the cheap-tier build on.

    python3 lib/pressure.py [--json] [--config FILE] [--now YYYY-MM-DD]
        [--undecided-max N] [--decline-share F]
        [--min-steady-weeks N] [--partial-min-runs N]

Read-only and free: it opens reports/, state/reports and state/log, makes no
model call, no API call and no network call, and writes nothing. Per ISO week
it counts

  (a) findings across ALL tasks (the population `meute findings` lists, one
      population for the numerator and the denominator): raised that week, how
      many are still undecided, and how many were undecided at the week's end;
  (b) fires from state/log, with the skipped ones split by reason code:
      quota-floor / quota-unknown (the quota gate declining), budget (meute's
      own weekly ceiling), load / disk (the host), and every other skip.

It prints a verdict only when the owner has set every threshold, by flag or in
the committed config file (pressure.conf); otherwise it prints counts only and
says the thresholds are unset. The rule it applied is printed with the verdict.
It never decides silently: there are no built-in defaults.

state/log's cost= is list-price effort, not billed spend; this reader does not
use it.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get("MEUTE_ROOT") or os.path.dirname(HERE)
sys.path.insert(0, HERE)
import week as budget_week  # noqa: E402  the one definition of the budget week

WEEK = re.compile(r"^(\d{4})-(\d{2})$")
SKIP_BUCKETS = ("quota_floor", "quota_unknown", "budget", "host", "other")
HOST_CODES = ("load", "disk")
MIN_YEAR = 2020  # a week before this is a typo, not history
THRESHOLDS = ("undecided_max", "decline_share", "min_steady_weeks", "partial_min_runs")


# ------------------------------------------------------------------ weeks ---

def iso_week(day: dt.date) -> str:
    year, week, _ = day.isocalendar()
    return f"{year}-{week:02d}"


def parse_week(text: str):
    """(year, week) of a `YYYY-WW` string that names a real ISO week, else None."""
    m = WEEK.match(text or "")
    if not m:
        return None
    year, week = int(m.group(1)), int(m.group(2))
    try:
        dt.date.fromisocalendar(year, week, 1)
    except ValueError:
        return None
    return year, week


def week_of_timestamp(text: str, rule=None) -> str:
    """Budget-week label of an ISO-8601 timestamp or date, or "" if it is neither.
    With a policy.week_reset rule it is lib/week.py's window label, the one the
    runner stamps on log rows; without one it is the ISO week."""
    text = (text or "").strip()
    if rule is not None:
        return budget_week.label_of(text, rule)
    try:
        return iso_week(dt.datetime.fromisoformat(text.replace("Z", "+00:00")).date())
    except (ValueError, OverflowError):
        pass
    try:
        return iso_week(dt.date.fromisoformat(text.split("T")[0]))
    except (ValueError, OverflowError):
        return ""


def plausible(week: str, now_week: str) -> bool:
    """A real ISO week from MIN_YEAR up to the current week: later is a typo or clock skew."""
    parsed = parse_week(week)
    return bool(parsed) and parsed[0] >= MIN_YEAR and week <= now_week


def span(first: str, last: str) -> list[str]:
    """Every ISO week from first to last, inclusive: a week with no rows is a week.
    Unparseable or overflowing input gives no weeks rather than an exception."""
    a, b = parse_week(first), parse_week(last)
    if not a or not b:
        return []
    try:
        day = dt.date.fromisocalendar(*a, 1)
        end = dt.date.fromisocalendar(*b, 1)
        out = []
        while day <= end:
            out.append(iso_week(day))
            day += dt.timedelta(days=7)
    except (OverflowError, ValueError):
        return []
    return out


# -------------------------------------------------------------------- log ---

def classify_skip(code: str, reason: str) -> str:
    """The bucket of a skipped fire. Lines older than code= fall back on the reason text."""
    if not code:
        low = reason.lower()
        if "quota" in low and ("probe failed" in low or "stale" in low):
            code = "quota-unknown"
        elif "quota" in low and "floor" in low:
            code = "quota-floor"
        elif "weekly ceiling" in low or "self-budget" in low:
            code = "budget"
        elif "load" in low:
            code = "load"
        elif "disk" in low:
            code = "disk"
    if code == "quota-floor":
        return "quota_floor"
    if code == "quota-unknown":
        return "quota_unknown"
    if code == "budget":
        return "budget"
    if code in HOST_CODES:
        return "host"
    return "other"


def read_log(path: str, now_week: str, rule=None) -> tuple[dict, int]:
    """({week: counts}, malformed rows). A row is a tab-separated timestamp then
    key=value fields; one with no readable week, no status, or a week in the
    future or before MIN_YEAR is malformed."""
    weeks: dict[str, dict] = {}
    malformed = 0
    if not os.path.isfile(path):
        return weeks, 0
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return weeks, 0
    for line in lines:
        if not line.strip():
            continue
        parts = line.split("\t")
        fields = {}
        for field in parts[1:]:
            key, eq, value = field.partition("=")
            if eq:
                fields.setdefault(key, value)
        week = fields.get("week", "")
        if not parse_week(week):
            week = week_of_timestamp(parts[0], rule)
        status = fields.get("status", "")
        if not status or not plausible(week, now_week):
            malformed += 1
            continue
        row = weeks.setdefault(week, {"fires": 0, "ran": 0, "skipped": 0, **{b: 0 for b in SKIP_BUCKETS}})
        row["fires"] += 1
        if status == "skipped":
            row["skipped"] += 1
            row[classify_skip(fields.get("code", ""), fields.get("reason", ""))] += 1
        else:
            row["ran"] += 1
    return weeks, malformed


# --------------------------------------------------------------- findings ---

def read_findings(root: str) -> tuple[list[dict], int]:
    """(findings of every task, unreadable reports). Same reader as `meute findings`."""
    import inbox
    inbox.ROOT = root
    reports, findings = inbox.load_reports(root)
    return findings, sum(1 for r in reports if r.get("state") == "unreadable")


def count_findings(findings: list[dict], now_week: str, rule=None) -> tuple[dict, dict]:
    """({week: raised, undecided, backlog_end inputs}, extra counters).

    Undecided is what `meute findings` lists by default: not hidden, so not
    decided, claimed, gone, superseded or inherited. A decision is dated by its
    state/reports timestamp. A finding hidden with no usable date (gone,
    superseded, claimed, or a date out of range) cannot be placed in time. The
    per-week backlog is therefore a pair of bounds: backlog_end counts it as
    never open (a floor), backlog_max as open until the current week (a
    ceiling). The verdict only acts on what holds under both. closed_undated
    says how many. A finding dated in the future or before MIN_YEAR is counted
    in findings_undated, not per week."""
    raised: dict[str, int] = {}
    undecided: dict[str, int] = {}
    spans: list[tuple[str, str, bool]] = []  # (raised week, week it closed or "", closed with no usable date)
    undated = closed_undated = 0
    for f in findings:
        week = week_of_timestamp(f.get("date", ""), rule)
        if not plausible(week, now_week):
            undated += 1
            continue
        raised[week] = raised.get(week, 0) + 1
        closed, guess = "", False
        if f.get("hidden"):
            closed = week_of_timestamp(f.get("decided_at", ""), rule)
            if not plausible(closed, now_week) or closed < week:
                closed, guess, closed_undated = now_week, True, closed_undated + 1
        else:
            undecided[week] = undecided.get(week, 0) + 1
        spans.append((week, closed, guess))
    return ({"raised": raised, "undecided": undecided, "spans": spans},
            {"findings_undated": undated, "closed_undated": closed_undated, "total": len(findings)})


def backlog_end(spans: list[tuple[str, str, bool]], week: str, ceiling: bool = False) -> int:
    """Findings raised by `week` and still open at its end. A finding closed with
    no usable date counts only in the ceiling (open until the current week)."""
    return sum(1 for raised, closed, undated in spans
               if raised <= week and (ceiling or not undated) and (not closed or closed > week))


# ------------------------------------------------------------- thresholds ---

def load_config(path: str) -> dict:
    """key=value lines, `#` comments. A missing file or an empty value is unset."""
    out: dict = {}
    if not path or not os.path.isfile(path):
        return out
    with open(path, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            key, eq, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if not eq or key not in THRESHOLDS:
                raise ValueError(f"{path}:{n}: expected one of {', '.join(THRESHOLDS)} as key=value")
            if value:
                out[key] = value
    return out


def coerce(key: str, raw) -> float | int:
    try:
        if key == "decline_share":
            value = float(raw)
            if not 0 <= value <= 1:
                raise ValueError
        else:
            value = int(raw)
            if value < (2 if key == "min_steady_weeks" else 0):
                raise ValueError
    except (TypeError, ValueError):
        need = {"decline_share": "a number from 0 to 1", "min_steady_weeks": "a whole number, 2 or more"}
        raise ValueError(f"{key}: {raw!r} is not {need.get(key, 'a whole number, 0 or more')}") from None
    return value


def resolve_thresholds(args, config: dict) -> dict:
    """Flags over the config file. Anything not set stays absent: no defaults."""
    out = {}
    for key in THRESHOLDS:
        raw = getattr(args, key)
        if raw is None:
            raw = config.get(key)
        if raw is not None:
            out[key] = coerce(key, raw)
    return out


# ---------------------------------------------------------------- verdict ---

def verdict(rows: list[dict], thresholds: dict, now: dt.date, store_read: bool = True, prev_week: str = "") -> dict:
    missing = [k for k in THRESHOLDS if k not in thresholds]
    if missing:
        return {"status": "unset", "result": None,
                "rule": "thresholds unset (" + ", ".join(missing) + "): counts only, no verdict. "
                        "Set them with flags or in pressure.conf"}
    k, cap, share_min = thresholds["min_steady_weeks"], thresholds["undecided_max"], thresholds["decline_share"]
    prev_week = prev_week or iso_week(now - dt.timedelta(days=7))
    rule = (f"over the last {k} consecutive steady weeks: backlog strictly rising every week and above "
            f"{cap} -> kill-or-defer; backlog at most {cap} and quota-gate declines at least "
            f"{share_min:.0%} of fires -> build; backlog at most {cap} otherwise -> wait; "
            f"else no verdict. The window must end at the last complete week. A week is partial if it is the current week or has under "
            f"{thresholds['partial_min_runs']} fires")
    if not store_read:
        return {"status": "insufficient", "result": None, "rule": rule,
                "detail": "no findings store read (reports/ is missing or unreadable under this root), so the "
                          "backlog is unmeasured; check MEUTE_ROOT"}
    window: list[dict] = []
    for row in reversed(rows):
        if row["partial"]:
            if window:
                break
            continue
        window.insert(0, row)
        if len(window) == k:
            break
    if window and window[-1]["week"] != prev_week:
        return {"status": "insufficient", "result": None, "rule": rule,
                "detail": f"stale: the latest steady week is {window[-1]['week']} but the last complete week is "
                          f"{prev_week}; runs stopped or the log is out of date, so no reading of the recent weeks"}
    if len(window) < k:
        return {"status": "insufficient", "result": None,
                "rule": rule, "detail": f"only {len(window)} consecutive steady week(s) up to the latest, need {k}"}
    backlog = [r["backlog_end"] for r in window]
    ceiling = [r["backlog_max"] for r in window]
    fires = sum(r["fires"] for r in window)
    declines = sum(r["quota_floor"] + r["quota_unknown"] for r in window)
    share = declines / fires if fires else 0.0
    detail = f"weeks {window[0]['week']}..{window[-1]['week']}, backlog {backlog}, quota-gate declines {declines}/{fires}"
    if ceiling != backlog:
        detail += f", backlog ceiling {ceiling} (findings closed with no date)"
    # undated closures move a week's backlog between floor and ceiling, so only
    # a rise that holds even then, or a level that is low even at the ceiling, counts
    rising = all(lo > hi for lo, hi in zip(backlog[1:], ceiling))
    if rising and backlog[-1] > cap:
        result = "kill-or-defer"
    elif ceiling[-1] <= cap:
        result = "build" if share >= share_min else "wait"
    else:
        result = "no-verdict"
    return {"status": "computed", "result": result, "rule": rule, "detail": detail,
            "window": [r["week"] for r in window], "decline_share": round(share, 4)}


# ------------------------------------------------------------------- main ---

def build(root: str, now: dt.date, thresholds: dict, rule=None, now_ts: float | None = None) -> dict:
    """`rule` is policy.week_reset parsed by week.parse_rule (None: the ISO week).
    Under a rule the current week and the one before it are the budget windows
    holding `now_ts` (epoch seconds; default: noon UTC of `now`)."""
    if rule is None:
        now_week, prev_week = iso_week(now), iso_week(now - dt.timedelta(days=7))
    else:
        if now_ts is None:
            now_ts = dt.datetime(now.year, now.month, now.day, 12, tzinfo=dt.timezone.utc).timestamp()
        win = budget_week.window(now_ts, rule)
        now_week, prev_week = win.label, budget_week.window(win.start.timestamp() - 1, rule).label
    log_weeks, malformed = read_log(os.path.join(root, "state", "log"), now_week, rule)
    store_read = os.path.isdir(os.path.join(root, "reports"))
    try:
        findings, unreadable = read_findings(root)
    except Exception as e:  # a broken store is stated, never a crash or a silent zero
        sys.stderr.write(f"meute: pressure: could not read the findings: {e}\n")
        findings, unreadable, store_read = [], 0, False
    counted, extra = count_findings(findings, now_week, rule)
    seen = sorted(set(log_weeks) | set(counted["raised"]))
    rows = []
    min_runs = thresholds.get("partial_min_runs")
    for week in (span(seen[0], now_week) if seen else []):
        log = log_weeks.get(week, {"fires": 0, "ran": 0, "skipped": 0, **{b: 0 for b in SKIP_BUCKETS}})
        rows.append({
            "week": week,
            "partial": week >= now_week or (min_runs is not None and log["fires"] < min_runs),
            **log,
            "raised": counted["raised"].get(week, 0),
            "undecided": counted["undecided"].get(week, 0),
            "backlog_end": backlog_end(counted["spans"], week),
            "backlog_max": backlog_end(counted["spans"], week, ceiling=True),
        })
    return {"weeks": rows, "thresholds": thresholds, "now_week": now_week,
            "malformed_log_rows": malformed, "unreadable_reports": unreadable,
            "findings": extra, "verdict": verdict(rows, thresholds, now, store_read, prev_week)}


def render(result: dict) -> str:
    cols = (("week", "week", 7), ("fires", "fires", 5), ("ran", "ran", 4), ("skipped", "skip", 4),
            ("quota_floor", "q-floor", 7), ("quota_unknown", "q-unkn", 6), ("budget", "ceil", 4),
            ("host", "host", 4), ("other", "other", 5), ("raised", "raised", 6),
            ("undecided", "undec", 5), ("backlog_end", "backlog", 7))
    out = [" ".join(f"{label:>{w}}" for _, label, w in cols) + "  note"]
    for row in result["weeks"]:
        out.append(" ".join(f"{row[key]:>{w}}" for key, _, w in cols) + ("  partial" if row["partial"] else ""))
    if not result["weeks"]:
        out.append("(no weeks: state/log and the reports hold nothing to count)")
    out += ["",
            "undecided = findings of every task still listed by `meute findings`; backlog = undecided at the end of that week",
            "skips: q-floor/q-unkn = quota gate, ceil = meute's own weekly ceiling, host = load/disk, other = the rest"]
    f = result["findings"]
    if f["closed_undated"]:
        out.append(f"{f['closed_undated']} finding(s) were closed with no usable date (gone, superseded, claimed): "
                   "counted as never open in the weekly backlog, so older weeks may read low")
    if f["findings_undated"]:
        out.append(f"{f['findings_undated']} finding(s) have no plausible report date and are not counted per week")
    if result["malformed_log_rows"]:
        out.append(f"{result['malformed_log_rows']} malformed state/log row(s) ignored (unreadable, or a week in the future or before 2020)")
    if result["unreadable_reports"]:
        out.append(f"{result['unreadable_reports']} unreadable report(s) not counted")
    v = result["verdict"]
    out.append("")
    if v["status"] == "unset":
        out.append("verdict: none -- " + v["rule"])
    elif v["status"] == "insufficient":
        out += ["verdict: none -- not enough steady weeks: " + v["detail"], "rule: " + v["rule"]]
    else:
        out += [f"verdict: {v['result']}", "evidence: " + v["detail"], "rule: " + v["rule"]]
    return "\n".join(out)


def manifest_rule():
    """policy.week_reset of the manifest meute itself would read, parsed, or None."""
    import manifest
    path = os.environ.get("MEUTE_MANIFEST") or os.path.join(ROOT, "repos.local.yaml")
    if not os.path.isfile(path):
        path = os.path.join(ROOT, "repos.yaml")
    if not os.path.isfile(path):
        return None
    return budget_week.rule_from_policy(manifest.merged_policy(manifest.load(path)))


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="meute pressure", add_help=True)
    p.add_argument("--json", action="store_true")
    p.add_argument("--config", default=os.path.join(ROOT, "pressure.conf"))
    p.add_argument("--now", help="treat this date as today (tests)")
    p.add_argument("--undecided-max", dest="undecided_max")
    p.add_argument("--decline-share", dest="decline_share")
    p.add_argument("--min-steady-weeks", dest="min_steady_weeks")
    p.add_argument("--partial-min-runs", dest="partial_min_runs")
    args = p.parse_args(argv)
    try:
        thresholds = resolve_thresholds(args, load_config(args.config))
        now = dt.date.fromisoformat(args.now) if args.now else dt.datetime.now(dt.timezone.utc).date()
    except (ValueError, OSError) as e:
        sys.stderr.write(f"meute: pressure: {e}\n")
        return 2
    try:
        rule = manifest_rule()
    except Exception as e:  # a bad week_reset is stated, never read as the ISO week
        sys.stderr.write(f"meute: pressure: {e}\n")
        return 2
    now_ts = None if args.now else (int(os.environ["MEUTE_NOW"]) if os.environ.get("MEUTE_NOW", "").isdigit() else time.time())
    result = build(ROOT, now, thresholds, rule, now_ts)
    print(json.dumps(result) if args.json else render(result))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
