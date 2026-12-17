"""Server disk capacity monitor.

Usage: python alerts.py disk_usage.csv rules.json
"""
import argparse
import csv
import json
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

COLUMNS = ("date", "host", "used_gb", "total_gb", "inode_pct")
ONE_DAY = timedelta(days=1)


@dataclass(frozen=True)
class Snapshot:
    day: date
    used_gb: Decimal
    total_gb: Decimal
    inode_pct: Decimal

    @property
    def disk_pct(self):
        return self.used_gb * 100 / self.total_gb


# --- Rules -------------------------------------------------------------------
# Each rule is a generator: it gets one host's snapshots in date order and
# yields the days it fires. State is held in local variables, so every
# configured rule has its own.

def utilization_pct(history, threshold_pct, hysteresis_pct):
    armed = True
    for snap in history:
        if armed and snap.disk_pct >= threshold_pct:
            yield snap.day
            armed = False
        elif snap.disk_pct < threshold_pct - hysteresis_pct:
            armed = True


def daily_growth_gb(history, min_delta_gb, streak_days):
    streak = 0
    for prev, snap in zip(history, history[1:]):
        next_day = snap.day - prev.day == ONE_DAY
        if next_day and snap.used_gb - prev.used_gb >= min_delta_gb:
            streak += 1
        else:
            streak = 0
        if streak == streak_days:  # == not >=, so a longer streak fires once
            yield snap.day


def days_to_full(history, lookback_days, max_days_left):
    active = False
    # N transitions need N + 1 snapshots, so pair each one with the one N before.
    for first, snap in zip(history, history[lookback_days:]):
        if snap.day - first.day != lookback_days * ONE_DAY:
            continue  # a date is missing: no forecast, keep the current state
        # The daily changes add up to last - first, so average = growth / N.
        # remaining / (growth / N) <= max is rearranged to avoid rounding.
        growth = snap.used_gb - first.used_gb
        remaining = snap.total_gb - snap.used_gb
        was_active = active
        active = growth > 0 and remaining * lookback_days <= max_days_left * growth
        if active and not was_active:
            yield snap.day


def inode_divergence(history, min_gap_pct):
    was_below = False  # the first snapshot has no previous day to cross from
    for snap in history:
        below = snap.inode_pct - snap.disk_pct < min_gap_pct
        if was_below and not below:
            yield snap.day
        was_below = below


# type -> (function, its parameters, output text)
RULE_TYPES = {
    "utilization_pct": (utilization_pct, ("threshold_pct", "hysteresis_pct"),
                        "utilization_pct >= {threshold_pct}%"),
    "daily_growth_gb": (daily_growth_gb, ("min_delta_gb", "streak_days"),
                        "daily_growth_gb >= {min_delta_gb}GB ({streak_days}d)"),
    "days_to_full": (days_to_full, ("lookback_days", "max_days_left"),
                     "days_to_full <= {max_days_left}d ({lookback_days}d)"),
    "inode_divergence": (inode_divergence, ("min_gap_pct",),
                         "inode_divergence >= {min_gap_pct}%"),
}
WHOLE_DAY_PARAMS = ("streak_days", "lookback_days")


# --- Input -------------------------------------------------------------------

def warn(message):
    print(f"warning: {message}", file=sys.stderr)


def parse_row(row):
    """Return (host, Snapshot), or raise ValueError saying what is wrong."""
    if None in row or None in row.values():
        raise ValueError("wrong number of columns")
    host = row["host"].strip()
    if not host:
        raise ValueError("host is empty")
    day = datetime.strptime(row["date"].strip(), "%Y-%m-%d").date()
    try:
        used, total, inode = (Decimal(row[name]) for name in COLUMNS[2:])
    except InvalidOperation:
        raise ValueError("used_gb, total_gb and inode_pct must be numbers") from None
    if not (used.is_finite() and total.is_finite() and inode.is_finite()):
        raise ValueError("used_gb, total_gb and inode_pct must be finite")
    if total <= 0 or not 0 <= used <= total:
        raise ValueError("need total_gb > 0 and 0 <= used_gb <= total_gb")
    if not 0 <= inode <= 100:
        raise ValueError("inode_pct must be between 0 and 100")
    return host, Snapshot(day, used, total, inode)


def load_usage(path):
    """Return {host: [snapshots in date order]}, skipping bad rows."""
    hosts = {}
    with open(path, newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file)
        reader.fieldnames = [name.strip() for name in reader.fieldnames or []]
        missing = [name for name in COLUMNS if name not in reader.fieldnames]
        if missing:
            raise ValueError(f"{path}: missing columns: {', '.join(missing)}")
        for row in reader:
            try:
                host, snap = parse_row(row)
            except ValueError as error:
                warn(f"{path} line {reader.line_num}: row skipped: {error}")
                continue
            by_day = hosts.setdefault(host, {})
            if snap.day in by_day:
                warn(f"{path} line {reader.line_num}: duplicate for {host} {snap.day}, using this row")
            by_day[snap.day] = snap
    return {host: [by_day[day] for day in sorted(by_day)] for host, by_day in hosts.items()}


def check_rule(rule):
    """Raise ValueError if the rule cannot be evaluated."""
    if not isinstance(rule, dict):
        raise ValueError(f"rule is not an object: {rule!r}")
    name = f"rule {rule.get('id')!r}"
    if not isinstance(rule.get("host"), str) or not isinstance(rule.get("type"), str):
        raise ValueError(f"{name}: host and type must be text")
    if rule["type"] not in RULE_TYPES:
        raise ValueError(f"{name}: unknown type {rule.get('type')!r}")
    _, params, _ = RULE_TYPES[rule["type"]]
    for key in ("id", *params):
        if key not in rule:
            raise ValueError(f"{name}: missing {key}")
    for key in params:
        value = rule[key]
        if key in WHOLE_DAY_PARAMS:
            if type(value) is not int or value < 1:
                raise ValueError(f"{name}: {key} must be a whole number >= 1")
        elif type(value) not in (int, Decimal) or value < 0:
            raise ValueError(f"{name}: {key} must be a number >= 0")


def load_rules(path):
    """Return the rules; any mistake is an error, so no rule is silently lost."""
    with open(path, encoding="utf-8-sig") as file:
        rules = json.load(file, parse_float=Decimal)
    if not isinstance(rules, list):
        raise ValueError(f"{path}: expected a list of rules")
    seen = set()
    for rule in rules:
        check_rule(rule)
        rule["id"] = str(rule["id"])
        if rule["id"] in seen:
            raise ValueError(f"duplicate rule id {rule['id']!r}")
        seen.add(rule["id"])
    return rules


# --- Output ------------------------------------------------------------------

def id_order(rule_id):
    """Numeric ids sort as numbers (2 before 10), then any others as text."""
    return (0, int(rule_id), "") if rule_id.isdecimal() else (1, 0, rule_id)


def evaluate(hosts, rules):
    """Return (day, rule id, host, text) for every alert, in output order."""
    alerts = []
    for rule in rules:
        if rule["host"] not in hosts:
            warn(f"rule {rule['id']!r}: no usage data for host {rule['host']!r}")
            continue
        function, params, text = RULE_TYPES[rule["type"]]
        values = {key: rule[key] for key in params}
        for day in function(hosts[rule["host"]], **values):
            alerts.append((day, rule["id"], rule["host"], text.format(**values)))
    return sorted(alerts, key=lambda alert: (alert[0], id_order(alert[1])))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Print disk capacity alerts.")
    parser.add_argument("usage_csv")
    parser.add_argument("rules_json")
    args = parser.parse_args(argv)
    try:
        alerts = evaluate(load_usage(args.usage_csv), load_rules(args.rules_json))
    except (OSError, ValueError, csv.Error) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    id_width = max((len(alert[1]) for alert in alerts), default=0)
    host_width = max((len(alert[2]) for alert in alerts), default=0)
    for day, rule_id, host, text in alerts:
        print(f"{day}  {rule_id:<{id_width}}  {host:<{host_width}}  {text}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
