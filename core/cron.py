"""Cron expression matching (minute hour day month weekday).

Supports the standard field syntax: `*`, numbers, ranges (`1-5`), steps
(`*/15`, `0-30/10`, `5/15`), comma lists of any of those (`1-5,10,*/20`),
and 7 as an alias for Sunday. As in standard cron, when both day-of-month and
weekday are restricted, a time matches if EITHER of them matches.
"""

from __future__ import annotations

from datetime import datetime

# (min, max) for each field, in order.
_BOUNDS = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]


def _parse_field(field: str, low: int, high: int) -> set[int]:
    """Expand one cron field into the set of values it allows. Raises ValueError if invalid."""
    values: set[int] = set()
    for item in field.split(","):
        item = item.strip()
        if not item:
            raise ValueError("empty list item")
        base, _, step_text = item.partition("/")
        step = int(step_text) if step_text else 1
        if step < 1:
            raise ValueError("step must be at least 1")
        if base == "*":
            start, end = low, high
        elif "-" in base:
            start_text, end_text = base.split("-", 1)
            start, end = int(start_text), int(end_text)
        else:
            start = int(base)
            end = high if step_text else start  # "5/15" means from 5 to the max, every 15
        if not (low <= start <= high and low <= end <= high) or start > end:
            raise ValueError(f"{item} is outside {low}-{high}")
        values.update(range(start, end + 1, step))
    return values


def parse(cron_expr: str) -> list[set[int]]:
    """Expand an expression into five value sets. Raises ValueError if it is invalid."""
    parts = cron_expr.strip().split()
    if len(parts) != 5:
        raise ValueError("expected 5 fields: minute hour day month weekday")
    fields = [_parse_field(part, low, high) for part, (low, high) in zip(parts, _BOUNDS)]
    if 7 in fields[4]:  # 7 and 0 both mean Sunday
        fields[4].add(0)
    return fields


def is_valid(cron_expr: str) -> bool:
    try:
        parse(cron_expr)
        return True
    except ValueError:
        return False


def matches_now(cron_expr: str, now: datetime | None = None) -> bool:
    now = now or datetime.now()
    try:
        minutes, hours, days, months, weekdays = parse(cron_expr)
    except ValueError:
        return False
    if now.minute not in minutes or now.hour not in hours or now.month not in months:
        return False

    cron_weekday = (now.weekday() + 1) % 7  # Python 0=Monday -> cron 0=Sunday
    day_fields = cron_expr.split()[2:5:2]   # (day-of-month, weekday) as written
    day_restricted = not day_fields[0].startswith("*")
    weekday_restricted = not day_fields[1].startswith("*")
    day_ok = now.day in days
    weekday_ok = cron_weekday in weekdays
    if day_restricted and weekday_restricted:
        return day_ok or weekday_ok
    return day_ok and weekday_ok
