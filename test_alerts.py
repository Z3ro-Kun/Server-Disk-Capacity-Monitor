"""Run with: python -m pytest

Rule tests describe a host as one value per calendar day (None = no snapshot
that day) and list the September days on which the rule should fire.
"""
import json
import subprocess
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

import alerts

HERE = Path(__file__).parent


def fired(rule_function, used, inode=None, total=1000, **params):
    inode = inode or [0] * len(used)
    history = [
        alerts.Snapshot(date(2026, 9, day), Decimal(str(u)), Decimal(total), Decimal(str(i)))
        for day, (u, i) in enumerate(zip(used, inode), start=1)
        if u is not None
    ]
    return [d.day for d in rule_function(history, **params)]


# --- utilization_pct: threshold 85, hysteresis 3, so it re-arms below 82 ------

@pytest.mark.parametrize("used, expected", [
    ([849.9, 850], [2]),                  # exactly at the threshold fires
    ([849.9, 849.99], []),                # just under does not
    ([900], [1]),                         # already high on the first snapshot
    ([860, 870, 900], [1]),               # staying high does not repeat
    ([860, 840, 860], [1]),               # dip inside the hysteresis band
    ([860, 820, 860], [1]),               # exactly 82% is not "strictly below"
    ([860, 819.9, 860], [1, 3]),          # strictly below re-arms
    ([860, 819.9, 840, 860], [1, 4]),     # stays armed while climbing back
    ([860, None, 860], [1]),              # a gap is not a recovery
])
def test_utilization(used, expected):
    assert fired(alerts.utilization_pct, used, threshold_pct=85, hysteresis_pct=3) == expected


def test_utilization_with_zero_hysteresis():
    used = [850, 850, 849, 850]
    assert fired(alerts.utilization_pct, used, threshold_pct=85, hysteresis_pct=0) == [1, 4]


# --- daily_growth_gb: at least 40 GB/day for 2 days ---------------------------

@pytest.mark.parametrize("used, expected", [
    ([100, 140, 180], [3]),                       # exactly 40 twice
    ([100, 140, 179.9], []),                      # second day just short
    ([100, 140], []),                             # one transition is not two
    ([100, 180, 180], []),                        # 80 GB in one day is not a streak
    ([100, 140, 180, 220, 260], [3]),             # a continuing streak fires once
    ([100, 140, 180, 180, 220, 260], [3, 6]),     # broken, then a new streak
    ([100, 140, 100, 140, 180], [5]),             # shrinkage resets the count
    ([100, 140, None, 220, 260], []),             # missing date breaks the streak
    ([100, 140, None, 220, 260, 300], [6]),       # full streak needed after the gap
    ([100, 140, 180, None, 260, 300, 340], [3, 7]),  # gap ends an active streak
])
def test_daily_growth(used, expected):
    assert fired(alerts.daily_growth_gb, used, min_delta_gb=40, streak_days=2) == expected


def test_daily_growth_one_day_streak_fires_on_first_transition():
    assert fired(alerts.daily_growth_gb, [100, 140, 180], min_delta_gb=40, streak_days=1) == [2]


def test_daily_growth_uses_exact_decimals():
    # With floats, 0.3 - 0.2 < 0.1 and this alert would be lost.
    assert fired(alerts.daily_growth_gb, [0.2, 0.3], min_delta_gb=Decimal("0.1"), streak_days=1) == [2]


# --- days_to_full: 2-transition lookback, at most 5 days left -----------------

@pytest.mark.parametrize("used, expected", [
    ([300, 400, 500], [3]),              # 500 left / 100 per day = exactly 5
    ([299, 399, 499], []),               # 5.01 days
    ([700, 900], []),                    # only one transition: not enough history
    ([700, 800, 900, 950], [3]),         # stays true: fires on the first day only
    ([900, 900, 900], []),               # zero growth
    ([1000, 1000, 1000], []),            # full but flat: the brief needs growth > 0
    ([990, 980, 970], []),               # negative growth
    ([800, 1000, 900], [3]),             # net growth counts, not each day
    ([800, 900, 1000], [3]),             # completely full = 0 days left
    ([700, 800, 900, 800, 800, 900], [3, 6]),    # recovers, then fires again
    ([700, 800, None, 900, 950], []),    # no complete consecutive window
    ([700, 800, None, 800, 900, 950], [6]),      # complete window after the gap
    ([700, 800, 900, None, 930, 950, 970], [3]),  # still true after a gap: no repeat
])
def test_days_to_full(used, expected):
    assert fired(alerts.days_to_full, used, lookback_days=2, max_days_left=5) == expected


def test_days_to_full_uses_only_the_lookback_window():
    # Day 4: the last 2 transitions average 100/day -> 1 day left. Including
    # the earlier cleanup would give 3.3/day -> 30 days and miss the alert.
    used = [890, 700, 800, 900]
    assert fired(alerts.days_to_full, used, lookback_days=2, max_days_left=5) == [4]


def test_days_to_full_boundary_when_average_is_a_repeating_decimal():
    # 10 GB over 3 days, 20 GB left = exactly 6 days. Dividing by a rounded
    # 3.333... gives slightly more than 6 and misses the alert.
    used = [970, 973, 976, 980]
    assert fired(alerts.days_to_full, used, lookback_days=3, max_days_left=6) == [4]


# --- inode_divergence: gap of 25 over a disk that is 50% full -----------------

@pytest.mark.parametrize("inode, expected", [
    ([74.9, 75], [2]),                   # exactly at the gap fires
    ([74.9, 74.99], []),
    ([70, 80, 90], [2]),                 # fires on the crossing only
    ([70, 80, 74, 80], [2, 4]),          # no hysteresis: each crossing fires
    ([80, 90], []),                      # never seen below, so no crossing
    ([80, 74, 80], [3]),
    ([20, 10], []),                      # disk far above inodes is not divergence
])
def test_inode_divergence(inode, expected):
    assert fired(alerts.inode_divergence, [500] * len(inode), inode, min_gap_pct=25) == expected


def test_inode_divergence_compares_with_last_snapshot_across_a_gap():
    assert fired(alerts.inode_divergence, [500, None, 500], [70, 0, 80], min_gap_pct=25) == [3]


# --- whole tool ---------------------------------------------------------------

HEADER = "date,host,used_gb,total_gb,inode_pct\n"
UTIL = {"id": "1", "host": "a", "type": "utilization_pct", "threshold_pct": 85, "hysteresis_pct": 3}


@pytest.fixture
def run(tmp_path, capsys):
    def _run(csv_text, rules):
        (tmp_path / "d.csv").write_text(csv_text, encoding="utf-8")
        rules_text = rules if isinstance(rules, str) else json.dumps(rules)
        (tmp_path / "r.json").write_text(rules_text, encoding="utf-8")
        code = alerts.main([str(tmp_path / "d.csv"), str(tmp_path / "r.json")])
        captured = capsys.readouterr()
        return code, captured.out, captured.err
    return _run


def test_command_line_reproduces_the_output_in_the_brief():
    result = subprocess.run(
        [sys.executable, "alerts.py", "disk_usage.csv", "rules.json"],
        cwd=HERE, capture_output=True, text=True)
    assert result.stdout == (
        "2026-09-03  1  db-prod-01   utilization_pct >= 85%\n"
        "2026-09-05  2  app-node-02  daily_growth_gb >= 40GB (2d)\n"
        "2026-09-06  3  db-prod-01   days_to_full <= 5d (4d)\n"
        "2026-09-08  4  app-node-02  inode_divergence >= 25%\n")
    assert result.stderr == ""
    assert result.returncode == 0


def test_row_order_in_the_file_does_not_matter(run):
    lines = (HERE / "disk_usage.csv").read_text().splitlines()
    rules = (HERE / "rules.json").read_text()
    in_order = HEADER + "\n".join(sorted(lines[1:]))
    reverse = HEADER + "\n".join(sorted(lines[1:], reverse=True))
    assert run(in_order, rules)[1] == run(reverse, rules)[1] != ""


def test_hosts_and_rules_are_independent(run):
    # Host b's rows sit between a's; two rules on host a keep separate state.
    data = HEADER + ("2026-09-01,a,860,1000,0\n2026-09-01,b,100,1000,0\n"
                     "2026-09-02,a,840,1000,0\n2026-09-02,b,900,1000,0\n"
                     "2026-09-03,a,860,1000,0\n")
    rules = [UTIL, {**UTIL, "id": "2", "hysteresis_pct": 0}, {**UTIL, "id": "3", "host": "b"}]
    out = run(data, rules)[1]
    assert [line.split()[:3] for line in out.splitlines()] == [
        ["2026-09-01", "1", "a"], ["2026-09-01", "2", "a"],
        ["2026-09-02", "3", "b"], ["2026-09-03", "2", "a"]]


def test_same_day_alerts_order_numeric_ids_as_numbers(run):
    rules = [{**UTIL, "id": i} for i in ("10", "x", "2", 1)]
    out = run(HEADER + "2026-09-01,a,900,1000,0\n", rules)[1]
    assert [line.split()[1] for line in out.splitlines()] == ["1", "2", "10", "x"]


def test_no_alerts_prints_nothing(run):
    assert run(HEADER + "2026-09-01,a,1,1000,0\n", [UTIL]) == (0, "", "")


def test_duplicate_snapshot_last_row_wins_with_warning(run):
    data = HEADER + "2026-09-01,a,900,1000,0\n2026-09-01,a,100,1000,0\n"
    code, out, err = run(data, [UTIL])
    assert (code, out) == (0, "")
    assert "line 3" in err and "duplicate" in err


@pytest.mark.parametrize("bad_row", [
    "2026-02-30,a,900,1000,0",      # impossible date
    "01/09/2026,a,900,1000,0",      # wrong date format
    "2026-09-01,,900,1000,0",       # no host
    "2026-09-01,a,,1000,0",         # empty number
    "2026-09-01,a,N/A,1000,0",
    "2026-09-01,a,NaN,1000,0",      # Decimal accepts NaN, so check explicitly
    "2026-09-01,a,0,0,0",           # would divide by zero
    "2026-09-01,a,-5,1000,0",
    "2026-09-01,a,1100,1000,0",     # used > total
    "2026-09-01,a,900,1000,101",    # inode % out of range
    "2026-09-01,a,900,1000",        # missing column
    "2026-09-01,a,1,900,1,000,0",   # unquoted thousands separators
])
def test_bad_row_is_skipped_with_warning_and_the_rest_still_run(run, bad_row):
    code, out, err = run(HEADER + bad_row + "\n2026-09-05,a,900,1000,0\n", [UTIL])
    assert code == 0
    assert out == "2026-09-05  1  a  utilization_pct >= 85%\n"
    assert "line 2" in err


def test_completely_full_disk_and_inodes_are_valid_data(run):
    data = HEADER + "2026-09-01,a,1000,1000,100\n"
    assert run(data, [UTIL]) == (0, "2026-09-01  1  a  utilization_pct >= 85%\n", "")


def test_bom_blank_lines_and_padding_are_tolerated(run):
    data = "﻿date, host ,used_gb,total_gb,inode_pct\n\n2026-09-01, a , 900,1000,0\n\n"
    assert run(data, [UTIL]) == (0, "2026-09-01  1  a  utilization_pct >= 85%\n", "")


def test_rule_for_unknown_host_warns(run):
    code, out, err = run(HEADER + "2026-09-01,a,1,1000,0\n", [{**UTIL, "host": "typo"}])
    assert (code, out) == (0, "") and "typo" in err


@pytest.mark.parametrize("rules", [
    "not json",
    {"id": "1"},                                    # not a list
    ["x"],                                          # rule is not an object
    [{**UTIL, "type": "cpu"}],                      # unknown type
    [{**UTIL, "type": ["utilization_pct"]}],
    [{**UTIL, "host": ["a", "b"]}],
    [{"id": "1", "host": "a", "type": "utilization_pct", "threshold_pct": 85}],
    [{**UTIL, "threshold_pct": "85"}],              # number given as text
    [{**UTIL, "hysteresis_pct": -1}],
    '[{"id":"1","host":"a","type":"utilization_pct","threshold_pct":NaN,"hysteresis_pct":3}]',
    [{"id": "1", "host": "a", "type": "daily_growth_gb", "min_delta_gb": 1, "streak_days": 0}],
    [{"id": "1", "host": "a", "type": "days_to_full", "lookback_days": 1.5, "max_days_left": 5}],
    [UTIL, UTIL],                                   # duplicate id
])
def test_bad_rules_stop_the_run(run, rules):
    code, out, err = run(HEADER + "2026-09-01,a,900,1000,0\n", rules)
    assert (code, out) == (2, "")
    assert err.startswith("error: ")


@pytest.mark.parametrize("data", ["", "date,host,used_gb\n2026-09-01,a,900\n"])
def test_missing_csv_columns_stop_the_run(run, data):
    code, out, err = run(data, [UTIL])
    assert (code, out) == (2, "") and "total_gb" in err


def test_missing_file_stops_the_run(capsys):
    assert alerts.main(["no_such.csv", "rules.json"]) == 2
    assert capsys.readouterr().err.startswith("error: ")
