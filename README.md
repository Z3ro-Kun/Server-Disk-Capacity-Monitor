# Server Disk Capacity Monitor

**Run** (Python 3.10+, nothing to install): `python alerts.py disk_usage.csv rules.json`
**Test**: `pip install pytest`, then `python -m pytest`

Alerts go to stdout, warnings to stderr. Exit code is 0, or 2 if a file or rule is unusable. Each
rule type is one function in `alerts.py` that walks a host's snapshots in date order. Its state is in
local variables, so rules cannot affect each other.

**Sample data is synthetic:** `disk_usage.csv` starts with the brief's four rows; the other ten were
made up so that the four sample alerts fire on the dates in the brief.

## Assumptions where the brief is open
- **Missing dates** break a growth streak. `days_to_full` needs `lookback_days + 1` consecutive dates;
  otherwise it keeps its state, so a gap alone never repeats that alert, but a recovery hidden in a
  gap is not noticed.
- **`inode_divergence`:** "previous day" means the previous snapshot, so a crossing hidden by a gap
  still fires. A host already over the gap on its first snapshot does not fire.
- **`utilization_pct`** fires on the first snapshot if already over the threshold.
- **`days_to_full`** fires again only after the condition has been false. A full disk with no growth
  does not fire, because the brief requires growth > 0.
- **Bad rows** (unparseable, negative, used > total, inode % outside 0-100) are skipped with a warning.
- **Duplicate host and date:** the last valid row in the file wins, with a warning. This is the only
  case where row order affects the alerts.
- **Bad rules** stop the run, so a typo cannot silently disable an alert.
- **Rule ids** that are numeric sort as numbers (2 before 10).

**Limitations:** a row with only a bad `inode_pct` is skipped for the disk rules too. Dates must be
`YYYY-MM-DD`.

## How I used the assistant (Claude Code)
Prompt in brief: *implement the PDF in standard-library Python, one function per rule with independent
state; write tests first, focusing on boundaries and state changes; check that the tests catch wrong
operators, repeated alerts and off-by-one errors; record real mistakes only.* A second prompt asked
for an audit against the PDF.

## What it got wrong, and what changed
1. **Wrong test expectation.** A `days_to_full` test expected no alert on a day whose window included a
   400 GB jump. The code was right, so the test data was replaced.
2. **Crash on bad rules.** A `host` or `type` given as a list caused a `TypeError`. Two tests
   reproduced it, then a type check was added.
3. **A test that proved nothing.** The code compares `remaining * N <= max_days * growth` to avoid
   rounding, but the first test for this also passed with plain division. It now uses a case where
   division misses the alert (10 GB over 3 days, 20 GB left, limit 6).
4. **Gaps in the tests.** Of 33 deliberate bugs added one at a time (such as `>=` to `>`), initially 6 went
   unnoticed. Tests were added or fixed until all 33 were caught.

The rule functions also matched a brute-force version on 20,000 random histories. The assistant wrote
both from the same assumptions, so this checks the logic, not the interpretations above. Neither
one-off script is included.
