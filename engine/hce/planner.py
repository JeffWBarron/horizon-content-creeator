"""Turn the content calendar into concrete posting times."""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

from hce.config import Settings

DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
GROUPS = {"daily": list(range(7)), "weekdays": list(range(5)), "weekends": [5, 6]}


def parse_slot(spec: str) -> tuple[list[int], time]:
    day, _, clock = spec.strip().partition(" ")
    key = day.lower()[:3] if day.lower() not in GROUPS else day.lower()
    if key in GROUPS:
        days = GROUPS[key]
    elif key in DAYS:
        days = [DAYS[key]]
    else:
        raise ValueError(f"bad slot '{spec}': use 'Mon 18:30', 'Daily 19:00', 'Weekdays 17:00' or 'Weekends 11:00'")
    hh, _, mm = clock.strip().partition(":")
    return days, time(int(hh), int(mm or 0))


def candidate_slots(settings: Settings, platform: str, now: datetime,
                    learned: Iterable[tuple[int, int]] = ()) -> list[datetime]:
    """All calendar slots for a platform in the planning horizon, as aware UTC datetimes."""
    tz = ZoneInfo(settings.calendar.timezone)
    local_now = now.astimezone(tz)
    rules = [parse_slot(s) for s in settings.calendar.slots.get(platform, [])]
    rules += [([weekday], time(hour, 0)) for weekday, hour in learned]
    if not rules:
        rules = [(GROUPS["daily"], time(18, 0))]
    out = set()
    for offset in range(settings.calendar.horizon_days + 1):
        day = (local_now + timedelta(days=offset)).date()
        for days, at in rules:
            if day.weekday() in days:
                when = datetime.combine(day, at, tzinfo=tz)
                if when > local_now + timedelta(minutes=15):
                    out.add(when.astimezone(timezone.utc))
    return sorted(out)


def _parse(ts: str | datetime) -> datetime:
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def next_free_slot(settings: Settings, platform: str, taken: Iterable[str | datetime],
                   now: Optional[datetime] = None, learned: Iterable[tuple[int, int]] = ()) -> datetime:
    now = now or datetime.now(timezone.utc)
    gap = timedelta(hours=settings.calendar.min_gap_hours)
    busy = [_parse(t) for t in taken]
    candidates = candidate_slots(settings, platform, now, learned)
    for cand in candidates:
        if all(abs(cand - t) >= gap for t in busy):
            return cand
    # calendar is full for the horizon: queue after the last busy time
    last = max(busy + candidates + [now])
    return last + gap
