"""The one definition of meute's budget week.

Every reader and writer of a week -- the `week=<label>` stamp on state/log rows,
`meute status`, `meute budget show`, the weekly_runs count, the quota/ceiling
gate -- gets its label from here, so they cannot disagree.

Two modes:

* Default (no policy.week_reset): the ISO week (`%G-%V`) of the host's local
  date, exactly as before. The window runs Monday 00:00 to the next Monday
  00:00, host-local.
* policy.week_reset: "<weekday> HH:MM <IANA zone>", e.g.
  "mon 15:00 America/New_York". The window starts at that wall-clock moment in
  that zone and lasts until the same moment a week later (wall-clock, so a DST
  change makes a window 167 or 169 hours, never shifts the reset).

The label is always `%G-%V`-shaped. Under a rule it is the ISO week label of the
local date on which the window STARTED, in the rule's zone. That keeps one label
per window, keeps old rows readable, and makes a rule of "mon 00:00 <host zone>"
label-identical to the default.

Counting a window. Under the default, rows are matched by their `week=<label>`
stamp, as always. Under a rule, a row belongs to the window when its own
timestamp (the first tab field) lies between the window's start and end,
whatever label it carries; a row whose timestamp cannot be read falls back to
its label. So a mid-week switch is seamless both ways: rows written under the
ISO default earlier in the window are still in it (no spend goes invisible), and
rows from before the window start are never pulled in by a coincident label
(nothing is counted in two windows). The label stays the window's display name
and the stamp new rows carry.

CLI (used by bash): `week.py label MANIFEST` prints the current label under a declared
rule and nothing when there is none (the caller then uses `date +%G-%V`), and exits non-zero, with a message on
stderr, when the manifest or its rule is unusable. `week.py rows MANIFEST LOG`
prints the LOG rows that belong to the current window.
"""
from __future__ import annotations

import datetime
import os
import re
import sys
from dataclasses import dataclass

DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
        "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
        "friday": 4, "saturday": 5, "sunday": 6}
HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
FORMAT = 'week_reset must look like "mon 15:00 America/New_York"'


class WeekRuleError(ValueError):
    pass


@dataclass(frozen=True)
class Rule:
    weekday: int
    hour: int
    minute: int
    zone: str

    def text(self) -> str:
        name = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[self.weekday]
        return f"{name} {self.hour:02d}:{self.minute:02d} {self.zone}"


@dataclass(frozen=True)
class Window:
    start: datetime.datetime
    end: datetime.datetime
    label: str


def parse_rule(text) -> Rule:
    if not isinstance(text, str) or "\n" in text:
        raise WeekRuleError(f"{FORMAT} (weekday, 24-hour HH:MM, IANA zone)")
    parts = text.split()
    if len(parts) != 3:
        raise WeekRuleError(f"{FORMAT} (weekday, 24-hour HH:MM, IANA zone)")
    day, clock, zone = parts
    if day.lower() not in DAYS:
        raise WeekRuleError(f"week_reset: unknown weekday {day!r} (use mon..sun)")
    match = HHMM.match(clock)
    if not match:
        raise WeekRuleError(f"week_reset: {clock!r} is not a 24-hour HH:MM time")
    _zone(zone)
    return Rule(DAYS[day.lower()], int(match.group(1)), int(match.group(2)), zone)


def _zone(name: str):
    import zoneinfo
    try:
        return zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
        raise WeekRuleError(f"week_reset: unknown time zone {name!r} (use an IANA name such as America/New_York)") from None


def _label(day: datetime.date) -> str:
    return day.strftime("%G-%V")


def window(now: float, rule: Rule | None = None) -> Window:
    """The budget window containing the instant `now` (epoch seconds)."""
    if rule is None:
        local = datetime.datetime.fromtimestamp(now).astimezone()
        monday = local.date() - datetime.timedelta(days=local.weekday())
        start = _at(monday, 0, 0, None)
        end = _at(monday + datetime.timedelta(days=7), 0, 0, None)
        return Window(start, end, _label(local.date()))
    tz = _zone(rule.zone)
    local = datetime.datetime.fromtimestamp(now, tz)
    for back in range(0, 8):
        day = local.date() - datetime.timedelta(days=back)
        if day.weekday() != rule.weekday:
            continue
        start = _at(day, rule.hour, rule.minute, tz)
        if start.timestamp() <= now:
            end = _at(day + datetime.timedelta(days=7), rule.hour, rule.minute, tz)
            return Window(start, end, _label(day))
    raise AssertionError("no window start within 8 days")


def _at(day: datetime.date, hour: int, minute: int, tz) -> datetime.datetime:
    """Wall-clock moment in tz (host-local when None). A time skipped by a DST
    gap resolves to the first instant after the gap; an ambiguous one to its
    first occurrence."""
    naive = datetime.datetime(day.year, day.month, day.day, hour, minute)
    if tz is None:
        return naive.astimezone()
    # Round-trip through the instant so a skipped wall time is shown as the
    # real moment it resolves to.
    return datetime.datetime.fromtimestamp(naive.replace(tzinfo=tz).timestamp(), tz)


def rule_from_policy(policy: dict) -> Rule | None:
    text = policy.get("week_reset")
    return None if text is None else parse_rule(text)


def current(policy: dict, now: float | None = None) -> Window:
    import time
    if now is None:
        now = int(os.environ.get("MEUTE_NOW") or time.time())
    return window(now, rule_from_policy(policy))


def timestamp_epoch(text) -> float | None:
    """Epoch seconds of an ISO-8601 timestamp (a naive one is host-local), else None."""
    try:
        moment = datetime.datetime.fromisoformat((text or "").strip().replace("Z", "+00:00"))
        return moment.timestamp() if moment.tzinfo else moment.astimezone().timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def label_of(text: str, rule: Rule | None) -> str:
    """The window label of an ISO-8601 timestamp or date (`""` if it is neither).
    A bare date has no time of day; under a rule it is read as noon in the rule's
    zone, so it lands in the window that holds most of that day."""
    text = (text or "").strip()
    try:
        if "T" not in text and " " not in text:
            day = datetime.date.fromisoformat(text)
            if rule is None:
                return _label(day)
            return window(datetime.datetime(day.year, day.month, day.day, 12, tzinfo=_zone(rule.zone)).timestamp(), rule).label
        moment = timestamp_epoch(text)
        if moment is None:
            return ""
        if rule is None:
            return _label(datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).date())
        return window(moment, rule).label
    except (ValueError, OverflowError, OSError):
        return ""


def row_in_window(line: str, win: Window, rule: Rule | None) -> bool:
    stamp = f"week={win.label}"
    moment = timestamp_epoch(line.split("\t", 1)[0])
    in_window = moment is not None and win.start.timestamp() <= moment < win.end.timestamp()
    if rule is None:
        # Default: the stamp, or a timestamp inside this host-local ISO week (rows
        # stamped under a since-removed week_reset rule). Same rule as week.sh.
        return stamp in line or in_window
    if moment is None:
        return stamp in line
    return in_window


def main(argv: list) -> int:
    if not argv or argv[0] not in ("label", "rows") or len(argv) != (2 if argv[0] == "label" else 3):
        print("usage: week.py label MANIFEST | week.py rows MANIFEST LOG", file=sys.stderr)
        return 2
    import manifest
    try:
        policy = manifest.merged_policy(manifest.load(argv[1]))
        rule = rule_from_policy(policy)
        win = current(policy)
    except manifest.ManifestError as err:
        print(f"meute: {err}", file=sys.stderr)
        return 1
    if argv[0] == "label":
        if rule:  # nothing for the default: the caller's `date +%G-%V` is the label
            print(win.label)
        return 0
    try:
        with open(argv[2], "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if row_in_window(line, win, rule):
                    sys.stdout.write(line if line.endswith("\n") else line + "\n")
    except FileNotFoundError:
        pass
    return 0


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    sys.exit(main(sys.argv[1:]))
