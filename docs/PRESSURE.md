# `meute pressure`: the PRP-002 section 0 reading

PRP-002 (cheap-tier execution) is gated on a measurement: is review capacity
or token supply the constraint? `meute pressure` reads that measurement. It is
read-only, makes no model, API or network call, costs nothing, and writes
nothing.

    meute pressure                  # table
    meute pressure --json           # the same, as one JSON object

## What it counts, per ISO week

With `policy.week_reset` set, "week" is the budget window of `lib/week.py` (the label the runner stamps on log rows) instead of the calendar ISO week; findings and unlabelled rows are bucketed by the window holding their timestamp, a bare date by noon in the rule's zone.

- **Findings**, across all tasks (not only `audit-security`), from `reports/`
  and `state/reports`, read by the same code as `meute findings`. One population
  feeds every column.
  - `raised`: findings in reports started that week.
  - `undecided`: of those, how many `meute findings` still lists (not decided,
    claimed, gone, superseded or inherited).
  - `backlog`: findings raised up to that week and not yet closed at the end of
    it. A decision is dated by its `state/reports` timestamp. A finding hidden
    with no usable date (gone, superseded, claimed) is counted as never
    open in `backlog` (a floor) and as open until the current week in
    `backlog_max` (a ceiling, JSON only). The verdict calls a rise only if it
    holds between those bounds, and calls "at most the cap" only if the ceiling
    is at or under it, so routine supersession cannot fake a kill-or-defer;
    the output says how many.
- **Fires**, from `state/log` (`week=`, `status=`, `code=`): `fires`, `ran`,
  and skipped ones split into `q-floor` / `q-unkn` (the quota gate:
  `quota-floor`, `quota-unknown`), `ceil` (`budget`, meute's own weekly
  ceiling), `host` (`load`, `disk`) and `other` (hold, lock, nothing-eligible
  and the rest). Lines older than `code=` are classified from their `reason=`.

A week is marked **partial** if it is the current week or has fewer fires than
`partial_min_runs`. Missing directories, an empty log, rows without a week or
status (counted as malformed and reported) and unreadable reports never crash it.

## Thresholds: yours, never silent

There are no defaults. Set all four in `pressure.conf` (committed, empty) or
with flags, which win:

| Key / flag | Meaning |
|---|---|
| `undecided_max` / `--undecided-max` | backlog at or below this is "near zero" |
| `decline_share` / `--decline-share` | 0 to 1: quota-gate declines as a share of fires that counts as "slots decline" |
| `min_steady_weeks` / `--min-steady-weeks` | consecutive non-partial weeks to read (2 or more) |
| `partial_min_runs` / `--partial-min-runs` | fewer fires than this marks a week partial |

While any is unset it prints counts and says the thresholds are unset. With all
set, it reads the last `min_steady_weeks` consecutive steady weeks and prints the
rule it applied with the verdict:

- backlog strictly rising every week and above `undecided_max`: **kill-or-defer**
  (review is the constraint; build the inbox first);
- backlog at most `undecided_max` and quota-gate declines at least
  `decline_share` of fires: **build**;
- backlog at most `undecided_max` and fewer declines: **wait**;
- anything else: no verdict. Fewer steady weeks than asked: no verdict.
  The window must end at the last complete week before the current one; if
  runs stopped and the latest steady week is older, it says the data is stale
  and gives no verdict.

Rows and findings dated in the future or before 2020 are treated as malformed
and counted, not tabled. The table runs from the earliest week seen to the
current week.

## Cost

`cost=` in `state/log` is list-price effort, not billed spend, on a subscription.
This reader does not use it and must not be read as a spend figure.
