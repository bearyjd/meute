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

Rows are bucketed by the label stamped at write time and are never re-bucketed.
When the rule changes mid-week, rows written under the old rule keep their label
and the new rule's current-window label may or may not equal it:
  * equal (e.g. switching on a Wednesday to a Monday reset): the window simply
    continues, nothing is zeroed or counted twice;
  * different (switching on the Monday before the new reset moment): rows
    stamped under the other rule are not in this window, so at most one partial
    window's spend is invisible to the gate until labels meet again. Each row
    carries exactly one label, so spend is never counted twice.

CLI (used by bash): `week.py label MANIFEST` prints the label under a declared
rule and nothing when the manifest declares none (the caller then uses
`date +%G-%V`).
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


def main(argv: list) -> int:
    if len(argv) != 2 or argv[0] != "label":
        print("usage: week.py label MANIFEST", file=sys.stderr)
        return 2
    import manifest
    try:
        policy = manifest.merged_policy(manifest.load(argv[1]))
        if policy.get("week_reset") is not None:
            print(current(policy).label)
    except manifest.ManifestError as err:
        print(f"meute: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    sys.exit(main(sys.argv[1:]))
