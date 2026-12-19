"""Resolve Frank Energie usage interval boundaries without requiring Recorder."""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from python_frank_energie.models import UsageItem

from .const import TIMEZONE_AMSTERDAM

_LOCAL_ZONE = ZoneInfo(TIMEZONE_AMSTERDAM)


def _utc_time(value: datetime) -> datetime | None:
    """Resolve an offset or an unambiguous Amsterdam wall time to UTC."""
    if value.utcoffset() is not None:
        return value.astimezone(UTC)
    local = value.replace(tzinfo=_LOCAL_ZONE, fold=0)
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        return None
    return local.astimezone(UTC)


def _clock_bounds(item: UsageItem) -> tuple[datetime, datetime]:
    """Combine separate provider date and clock fields across midnight."""
    day = date.fromisoformat(item.date)
    start_clock = time.fromisoformat(item.from_time)
    if item.till_time in {"24:00", "24:00:00"}:
        return datetime.combine(day, start_clock), datetime.combine(
            day + timedelta(days=1), time.min
        )
    end_clock = time.fromisoformat(item.till_time)
    end_day = day
    if end_clock.replace(tzinfo=None) <= start_clock.replace(tzinfo=None):
        end_day += timedelta(days=1)
    return datetime.combine(day, start_clock), datetime.combine(end_day, end_clock)


def usage_bounds(item: UsageItem) -> tuple[datetime | None, datetime | None]:
    """Read ISO timestamps or provider date and clock fields."""
    try:
        start = datetime.fromisoformat(item.from_time)
        end = datetime.fromisoformat(item.till_time)
    except ValueError:
        start, end = _clock_bounds(item)
    return _utc_time(start), _utc_time(end)
