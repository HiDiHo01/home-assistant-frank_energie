"""Calculate site-local seasonal usage profiles from complete calendar months."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from math import fsum, isclose, isfinite
from sys import float_info
from typing import Final, TypeGuard
from zoneinfo import ZoneInfo

from homeassistant.const import UnitOfEnergy, UnitOfVolume
from python_frank_energie.models import EnergyCategory, PeriodUsageAndCosts, UsageItem

from .const import TIMEZONE_AMSTERDAM
from .usage_intervals import usage_bounds

AMSTERDAM: Final = ZoneInfo(TIMEZONE_AMSTERDAM)
CATEGORIES: Final = ("electricity", "gas", "feed_in")
_KWH: Final = UnitOfEnergy.KILO_WATT_HOUR
_M3: Final = UnitOfVolume.CUBIC_METERS
_MONTHS: Final = range(1, 13)
_STEPS: Final = (timedelta(minutes=15), timedelta(hours=1))


@dataclass(frozen=True, slots=True)
class Volume:
    """One verified calendar month in its original physical unit."""

    unit: str
    amount: float


@dataclass(frozen=True, slots=True)
class UsageForecast:
    """Annual projection from the contiguous prefix of verified months."""

    through: date
    actual: float
    covered_weight: float
    annual: float
    current_month: float
    remaining: float


@dataclass(frozen=True, slots=True)
class UsageProfile:
    """Normalized January–December shares and optional current-year estimates."""

    period: date
    unit: str
    years: tuple[int, ...]
    excluded_years: int
    weights: tuple[float, ...]
    forecast: UsageForecast | None


def next_month(month: date) -> date:
    """Return the first day of the next local calendar month."""
    return (month.replace(day=28) + timedelta(days=4)).replace(day=1)


def volume_unit(kind: str, raw: object) -> str | None:
    """Keep energy and gas volume distinct, including gas reported in kWh."""
    if not isinstance(raw, str):
        return None
    unit = raw.strip().lower()
    if unit == "kwh" and kind in CATEGORIES:
        return _KWH
    if kind == "gas" and unit in {"m³", "m3"}:
        return _M3
    return None


def valid_amount(value: object) -> TypeGuard[float]:
    """Accept real, finite, nonnegative observations, including measured zero."""
    return (
        isinstance(value, (float, int))
        and not isinstance(value, bool)
        and 0 <= value <= float_info.max
    )


type _Intervals = dict[tuple[datetime, datetime], float]
# Allow two copies of every quarter in a leap year, including a repeated hour.
_MAX_YEAR_ROWS: Final = 2 * 366 * 96


def _valid_interval(start: datetime, end: datetime, item: UsageItem) -> bool:
    """Require aligned quarters, hours, explicit local days or whole calendar months."""
    if end - start in _STEPS:
        return not (start.minute % 15 or start.second or start.microsecond)
    if item.till_time not in {"24:00", "24:00:00"}:
        # Clock-only midnight to midnight has no explicit end date.
        try:
            datetime.fromisoformat(item.till_time)
        except ValueError:
            return False
    local_start = start.astimezone(AMSTERDAM)
    local_end = end.astimezone(AMSTERDAM)
    if local_start.time() != time.min or local_end.time() != time.min:
        return False
    first = local_start.date()
    last = local_end.date()
    return last - first == timedelta(days=1) or (
        first.day == 1 and last == next_month(first)
    )


def _add_interval(
    intervals: _Intervals,
    kind: str,
    unit: str,
    item: UsageItem,
    start: datetime,
    end: datetime,
) -> bool:
    """Count exact duplicates once and reject inconsistent readings."""
    if not valid_amount(item.usage) or volume_unit(kind, item.unit) != unit:
        return False
    if not _valid_interval(start, end, item):
        return False
    return intervals.setdefault((start, end), item.usage) == item.usage


def _group_intervals(
    kind: str, items: list[UsageItem], unit: str
) -> dict[date, _Intervals]:
    """Group once by local start month and isolate invalid rows with known dates."""
    groups: dict[date, _Intervals] = {}
    invalid: set[date] = set()
    for item in items:
        if not isinstance(item, UsageItem):
            return {}
        try:
            start, end = usage_bounds(item)
        except (OverflowError, TypeError, ValueError):
            start = end = None
        if start is None or end is None:
            # A row without even an identifiable month invalidates this stream.
            invalid.add(date.fromisoformat(item.date).replace(day=1))
            continue
        month = start.astimezone(AMSTERDAM).date().replace(day=1)
        intervals = groups.setdefault(month, {})
        if not _add_interval(intervals, kind, unit, item, start, end):
            invalid.add(month)
    for month in invalid:
        groups[month] = {}
    return groups


def _monthly_volume(intervals: _Intervals, unit: str, month: date) -> Volume | None:
    """Cover exactly one local month on the UTC timeline, including DST changes."""
    cursor = datetime.combine(month, time.min, AMSTERDAM).astimezone(UTC)
    for start, end in sorted(intervals):
        if start != cursor:
            return None
        cursor = end
    if cursor != datetime.combine(next_month(month), time.min, AMSTERDAM).astimezone(
        UTC
    ):
        return None
    return Volume(unit, fsum(intervals.values()))


def _period_volumes(
    kind: str, category: EnergyCategory, year: int, month: date | None
) -> dict[date, Volume]:
    """Check a reported total only against the same complete request period."""
    unit = volume_unit(kind, category.unit)
    rows = category.items
    if not unit or not isinstance(rows, list) or not 0 < len(rows) <= _MAX_YEAR_ROWS:
        return {}
    groups = _group_intervals(kind, rows, unit)
    if any(key.year != year or (month is not None and month != key) for key in groups):
        return {}
    volumes = {
        key: volume
        for key, intervals in groups.items()
        if (volume := _monthly_volume(intervals, unit, key)) is not None
    }
    total = category.usage_total
    if total is not None:
        if not valid_amount(total):
            return {}
        if len(volumes) == (1 if month else 12):
            amount = fsum(volume.amount for volume in volumes.values())
            if not isclose(amount, total, abs_tol=1e-9):
                return {}
    return volumes


def _verified_period(
    usage: PeriodUsageAndCosts, year: int, month: date | None
) -> dict[date, dict[str, Volume]]:
    """Keep usage independent of prices and isolate malformed provider streams."""
    result: dict[date, dict[str, Volume]] = {}
    for kind in CATEGORIES:
        category = getattr(usage, kind)
        if not isinstance(category, EnergyCategory):
            continue
        try:
            volumes = _period_volumes(kind, category, year, month)
        except (OverflowError, TypeError, ValueError):
            continue
        for key, value in volumes.items():
            result.setdefault(key, {})[kind] = value
    return result


def verified_year(
    usage: PeriodUsageAndCosts, year: int
) -> dict[date, dict[str, Volume]]:
    """Return only verified months, leaving gaps for targeted retrieval."""
    return _verified_period(usage, year, None)


def verified_volumes(usage: PeriodUsageAndCosts, month: date) -> dict[str, Volume]:
    """Validate a targeted monthly response, including its own usage total."""
    return _verified_period(usage, month.year, month).get(month, {})


def _year_weights(months: Mapping[date, float], year: int) -> tuple[float, ...] | None:
    """Normalize a full, positive year, omitting partial and all-zero years."""
    try:
        values = tuple(months[date(year, month, 1)] for month in _MONTHS)
        total = fsum(values)
    except (KeyError, OverflowError):
        return None
    return tuple(value / total for value in values) if total > 0 else None


def _forecast(
    months: Mapping[date, float], period: date, weights: tuple[float, ...]
) -> UsageForecast | None:
    """Stop at the first missing closed month and expose the exact cutoff."""
    observed: list[float] = []
    for number in range(1, period.month):
        value = months.get(date(period.year, number, 1))
        if value is None:
            break
        observed.append(value)
    covered = min(1.0, fsum(weights[: len(observed)]))
    if not covered:
        return None
    try:
        actual = fsum(observed)
    except OverflowError:
        return None
    annual = actual / covered
    if not isfinite(annual):
        return None
    return UsageForecast(
        date(period.year, len(observed) + 1, 1) - timedelta(days=1),
        actual,
        covered,
        annual,
        annual * weights[period.month - 1],
        annual - actual,
    )


def usage_profile(
    history: Mapping[date, dict[str, Volume]], kind: str, period: date
) -> UsageProfile | None:
    """Give each completed year equal influence in the latest observed unit."""
    period_start = period.replace(day=1)
    series = {
        month: values[kind]
        for month, values in history.items()
        if month < period_start and month.day == 1 and kind in values
    }
    if not series:
        return None
    unit = series[max(series)].unit
    months = {
        month: value.amount for month, value in series.items() if value.unit == unit
    }
    first_year = min(history).year
    eligible = {
        year: shares
        for year in range(first_year, period_start.year)
        if (shares := _year_weights(months, year)) is not None
    }
    if not eligible:
        return None
    weights = tuple(
        fsum(shares) / len(eligible) for shares in zip(*eligible.values(), strict=True)
    )
    return UsageProfile(
        period_start,
        unit,
        tuple(eligible),
        period_start.year - first_year - len(eligible),
        weights,
        _forecast(months, period_start, weights),
    )
