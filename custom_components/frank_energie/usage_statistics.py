"""Import completed Frank Energie usage intervals into Recorder."""

import asyncio
import logging
from collections import defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from math import fsum, isfinite
from typing import Final
from zoneinfo import ZoneInfo

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models.statistics import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util.unit_conversion import EnergyConverter, VolumeConverter
from python_frank_energie.models import EnergyCategory, PeriodUsageAndCosts, UsageItem
from sqlalchemy.exc import SQLAlchemyError

from .const import DOMAIN, TIMEZONE_AMSTERDAM
from .usage_intervals import usage_bounds

_LOGGER = logging.getLogger(__name__)
_HOUR: Final = timedelta(hours=1)
_INTERVAL_LENGTHS: Final = (timedelta(minutes=15), _HOUR)
_ENERGY_UNIT: Final = UnitOfEnergy.KILO_WATT_HOUR
_VOLUME_UNIT: Final = UnitOfVolume.CUBIC_METERS
_COST_UNIT: Final = "EUR"
_USAGE_UNITS: Final = {"kwh": _ENERGY_UNIT, "m3": _VOLUME_UNIT, "m³": _VOLUME_UNIT}
_UNIT_CLASSES: Final[dict[str, str]] = {
    _ENERGY_UNIT: EnergyConverter.UNIT_CLASS,
    _VOLUME_UNIT: VolumeConverter.UNIT_CLASS,
}
_IMPORT_STATE_KEY: Final = f"{DOMAIN}_usage_import_state"


@dataclass(slots=True)
class _ImportState:
    """Serialize Recorder imports and keep recovery dates private per entry."""

    store: Store[dict[str, dict[str, str]]]
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    queue_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    deferred: dict[str, dict[date, datetime]] = field(default_factory=dict)
    loaded: bool = False
    dirty: bool = False


def _import_state(hass: HomeAssistant, entry: ConfigEntry) -> _ImportState:
    """Look up the shared Recorder state for one entry."""
    states: dict[str, _ImportState] = hass.data.setdefault(_IMPORT_STATE_KEY, {})
    if entry.entry_id not in states:
        states[entry.entry_id] = _ImportState(
            Store(
                hass,
                1,
                f"{DOMAIN}_usage_recovery_{entry.entry_id}",
                private=True,
                atomic_writes=True,
            )
        )
    return states[entry.entry_id]


def _import_lock(hass: HomeAssistant, entry: ConfigEntry) -> asyncio.Lock:
    """Share one Recorder import lock across coordinators for this entry."""
    return _import_state(hass, entry).lock


def _restore_dates(records: object) -> dict[date, datetime]:
    """Accept only dated retry markers with a timezone-aware deadline."""
    result: dict[date, datetime] = {}
    if not isinstance(records, dict):
        return result
    for raw_day, raw_deadline in records.items():
        try:
            day = date.fromisoformat(raw_day)
            deadline = datetime.fromisoformat(raw_deadline)
        except (TypeError, ValueError):
            continue
        if deadline.tzinfo is not None:
            result[day] = deadline
    return result


def _merge_recovery_dates(state: _ImportState, saved: Mapping[str, object]) -> None:
    """Merge a late store read with dates retained after a transient I/O failure."""
    for key, records in saved.items():
        if (
            not isinstance(key, str)
            or len(key) != 64
            or not all(char in "0123456789abcdef" for char in key)
        ):
            continue
        pending = state.deferred.setdefault(key, {})
        for day, deadline in _restore_dates(records).items():
            pending.setdefault(day, deadline)


async def async_deferred_usage_days(
    hass: HomeAssistant, entry: ConfigEntry, site_reference: str
) -> dict[date, datetime]:
    """Restore only the selected site's dates without persisting site references."""
    state = _import_state(hass, entry)
    scope = sha256(site_reference.encode()).hexdigest()
    async with state.queue_lock:
        if not state.loaded:
            try:
                saved = await state.store.async_load()
            except (HomeAssistantError, OSError) as err:
                _LOGGER.warning(
                    "Unable to load usage recovery dates (%s)", type(err).__name__
                )
                return state.deferred.setdefault(scope, {})
            if isinstance(saved, dict):
                _merge_recovery_dates(state, saved)
            state.loaded = True
        if state.dirty:
            await _async_flush_usage_days(state)
        return state.deferred.setdefault(scope, {})


async def async_save_usage_days(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Save only recovery days and deadlines, without readings or identifiers."""
    state = _import_state(hass, entry)
    async with state.queue_lock:
        state.dirty = True
        if state.loaded:
            await _async_flush_usage_days(state)


async def _async_flush_usage_days(state: _ImportState) -> None:
    """Verify the merged queue under queue_lock before clearing the retry flag."""
    payload = {
        key: {day.isoformat(): retry.isoformat() for day, retry in days.items()}
        for key, days in state.deferred.items()
        if days
    }
    try:
        await state.store.async_save(payload)
        # Core can log write failures or defer writes until shutdown. A fresh
        # reader cannot return the writer's pending in-memory data.
        reader: Store[dict[str, dict[str, str]]] = Store(
            state.store.hass, state.store.version, state.store.key, private=True
        )
        if await reader.async_load() != payload:
            return
    except (HomeAssistantError, OSError) as err:
        _LOGGER.warning("Unable to save usage recovery dates (%s)", type(err).__name__)
    else:
        state.dirty = False


async def async_remove_import_state(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop the private retry dates and locks on permanent entry removal."""
    state = _import_state(hass, entry)
    async with state.queue_lock:
        await state.store.async_remove()
        hass.data[_IMPORT_STATE_KEY].pop(entry.entry_id, None)


def _current_import_owner(
    entry: ConfigEntry, owner: object | None, site_reference: str
) -> bool:
    """Reject a stale coordinator or a replaced site before writing statistics."""
    if owner is None:
        return True
    runtime = getattr(entry, "runtime_data", None)
    return (
        getattr(runtime, "statistics_coordinator", None) is owner
        and entry.data.get("site_reference") == site_reference
    )


@dataclass(frozen=True, slots=True)
class _UsageInterval:
    """One provider interval after UTC and unit normalization."""

    start: datetime
    end: datetime
    unit: str
    usage: float
    costs: float


def _usage_interval(
    item: UsageItem, category_unit: str, now_utc: datetime, *, gas: bool
) -> _UsageInterval | None:
    """Accept only finite measurements in closed, aligned provider intervals."""
    raw_unit = item.unit or category_unit
    if not isinstance(raw_unit, str):
        return None
    unit = _USAGE_UNITS.get(raw_unit.strip().lower())
    if unit is None or (not gas and unit != _ENERGY_UNIT):
        return None
    if any(
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not isfinite(value)
        for value in (item.usage, item.costs)
    ):
        return None
    try:
        start, end = usage_bounds(item)
    except (ValueError, OverflowError):
        return None
    if start is None or end is None or end > now_utc:
        return None
    if start.minute % 15 or start.second or start.microsecond:
        return None
    if end - start not in _INTERVAL_LENGTHS or end > start.replace(minute=0) + _HOUR:
        return None
    return _UsageInterval(start, end, unit, item.usage, item.costs)


def _completed_usage_hours(
    category: EnergyCategory, now_utc: datetime, *, gas: bool
) -> Iterator[tuple[datetime, str, float, float]]:
    """Yield complete UTC hours and ignore gaps and conflicting readings."""
    hours: dict[datetime, set[_UsageInterval]] = defaultdict(set)
    for item in category.items:
        if interval := _usage_interval(item, category.unit, now_utc, gas=gas):
            hours[interval.start.replace(minute=0)].add(interval)

    for hour, intervals in hours.items():
        ordered = sorted(intervals, key=lambda interval: interval.start)
        if ordered[0].start != hour or ordered[-1].end - hour != _HOUR:
            continue
        if any(left.end != right.start for left, right in zip(ordered, ordered[1:])):
            continue
        if len(units := {interval.unit for interval in ordered}) != 1:
            continue
        yield (
            hour,
            next(iter(units)),
            fsum(interval.usage for interval in ordered),
            fsum(interval.costs for interval in ordered),
        )


def _metadata(statistic: str, name: str, unit: str) -> StatisticMetaData:
    """Describe an hourly sum with the unit understood by Core 2026.11."""
    return {
        "statistic_id": f"{DOMAIN}:{statistic}",
        "source": DOMAIN,
        "name": name,
        "unit_of_measurement": unit,
        "unit_class": _UNIT_CLASSES.get(unit),
        "has_sum": True,
        "mean_type": StatisticMeanType.NONE,
    }


def _collect_usage_measurements(
    category: EnergyCategory, now_utc: datetime, day: date | None, *, gas: bool
) -> tuple[dict[str, dict[datetime, float]], dict[datetime, float]]:
    """Collect complete hourly usage and costs for the requested local day."""
    amounts: dict[str, dict[datetime, float]] = defaultdict(dict)
    costs: dict[datetime, float] = {}
    for hour, unit, amount, cost in _completed_usage_hours(category, now_utc, gas=gas):
        if (
            day is not None
            and hour.astimezone(ZoneInfo(TIMEZONE_AMSTERDAM)).date() != day
        ):
            continue
        amounts[unit][hour] = amount
        costs[hour] = cost
    return amounts, costs


def _usage_series(
    entry: ConfigEntry,
    site_reference: str,
    usage: PeriodUsageAndCosts,
    now_utc: datetime,
    day: date | None,
) -> Iterator[tuple[str, StatisticMetaData, dict[datetime, float]]]:
    """Create independent series for each site, direction, and measurement unit."""
    site_key = sha256(f"{entry.entry_id}\0{site_reference}".encode()).hexdigest()[:24]
    categories = (
        (
            "electricity",
            usage.electricity,
            "Electricity consumption",
            "Electricity cost",
        ),
        ("gas", usage.gas, "Gas consumption", "Gas cost"),
        ("feed_in", usage.feed_in, "Electricity feed-in", "Feed-in compensation"),
    )
    for kind, category, usage_name, cost_name in categories:
        if category is None:
            continue
        amounts, costs = _collect_usage_measurements(
            category, now_utc, day, gas=kind == "gas"
        )
        for unit, measurements in amounts.items():
            unit_key = "kwh" if unit == _ENERGY_UNIT else "m3"
            yield (
                kind.upper(),
                _metadata(
                    f"{kind}_usage_{unit_key}_{site_key}",
                    f"{entry.title} {usage_name}",
                    unit,
                ),
                measurements,
            )
        if costs:
            yield (
                kind.upper(),
                _metadata(
                    f"{kind}_cost_{site_key}",
                    f"{entry.title} {cost_name}",
                    _COST_UNIT,
                ),
                costs,
            )


def _saved_usage(
    hass: HomeAssistant, statistic_id: str, start: datetime
) -> tuple[float, dict[datetime, float]]:
    """Read the prior sum and recorded contributions from the correction point."""
    if not (
        latest := get_last_statistics(hass, 1, statistic_id, False, {"sum"}).get(
            statistic_id
        )
    ):
        return 0.0, {}
    if latest[0]["start"] < start.timestamp():
        return _recorded_number(latest[0].get("sum")), {}

    saved = statistics_during_period(
        hass, start, None, {statistic_id}, "hour", None, {"state", "sum"}
    ).get(statistic_id)
    if not saved:
        raise ValueError("Recorder did not return the expected usage history")
    first = saved[0]
    previous_sum = fsum(
        (_recorded_number(first.get("sum")), -_recorded_number(first.get("state")))
    )
    amounts = {
        datetime.fromtimestamp(row["start"], UTC): _recorded_number(row.get("state"))
        for row in saved
    }
    return previous_sum, amounts


def _recorded_number(value: float | None) -> float:
    """Require a usable saved value before overwriting a cumulative sum."""
    if value is None or not isfinite(value):
        raise ValueError("Recorder usage history has an invalid numeric value")
    return value


def _cumulative_usage(
    amounts: dict[datetime, float], previous_sum: float
) -> list[StatisticData]:
    """Recalculate later sums when the provider corrects a recorded hour."""
    statistics: list[StatisticData] = []
    total = previous_sum
    for hour, value in sorted(amounts.items()):
        total = fsum((total, value))
        statistics.append({"start": hour, "state": value, "sum": total})
    return statistics


async def async_record_period_usage(
    hass: HomeAssistant,
    entry: ConfigEntry,
    site_reference: str,
    usage: PeriodUsageAndCosts,
    now_utc: datetime,
    *,
    owner: object | None = None,
    day: date | None = None,
    required: set[str] | None = None,
) -> bool:
    """Queue available readings and confirm coverage of all required contracts."""
    try:
        series = list(_usage_series(entry, site_reference, usage, now_utc, day))
        if not series:
            return False
        recorder = get_instance(hass)
        async with asyncio.timeout(10), _import_lock(hass, entry):
            # A retired coordinator must never overwrite the replacement's data.
            if not _current_import_owner(entry, owner, site_reference):
                return False
            # Read and queue all series under the same entry-scoped lock.
            await recorder.async_block_till_done()
            prepared: list[tuple[StatisticMetaData, list[StatisticData]]] = []
            for _, metadata, measurements in series:
                try:
                    previous_sum, recorded = await recorder.async_add_executor_job(
                        _saved_usage, hass, metadata["statistic_id"], min(measurements)
                    )
                except ValueError as err:
                    _LOGGER.warning(
                        "Unable to read Frank Energie usage history (%s)",
                        type(err).__name__,
                    )
                    continue
                recorded.update(measurements)
                prepared.append((metadata, _cumulative_usage(recorded, previous_sum)))
            # Reads yield to other tasks. Recheck ownership once before the
            # synchronous batch so a reload cannot split usage from its costs.
            if not _current_import_owner(entry, owner, site_reference):
                return False
            for metadata, statistics in prepared:
                async_add_external_statistics(hass, metadata, statistics)
            return len(prepared) == len(series) and (required or set()).issubset(
                kind for kind, _, _ in series
            )
    except (
        HomeAssistantError,
        KeyError,
        OverflowError,
        RuntimeError,
        SQLAlchemyError,
        TimeoutError,
    ) as err:
        _LOGGER.warning(
            "Unable to import Frank Energie usage statistics (%s)", type(err).__name__
        )
        return False
