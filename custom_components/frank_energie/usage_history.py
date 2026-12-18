"""Backfill verified historical usage independently of operational polling."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from typing import TYPE_CHECKING, Final

from aiohttp import ClientError
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from python_frank_energie.exceptions import FrankEnergieException, RateLimitException
from python_frank_energie.models import DeliverySite, Invoices, PeriodUsageAndCosts

from .const import DATA_DELIVERY_SITE, DATA_INVOICES, DOMAIN
from .consumption_profile import (
    AMSTERDAM,
    CATEGORIES,
    UsageProfile,
    Volume,
    usage_profile,
    valid_amount,
    verified_volumes,
    volume_unit,
)
from .helpers import api_maintenance_active, known_site_contracts

if TYPE_CHECKING:
    from . import FrankEnergieEntryData

_LOGGER = logging.getLogger(__name__)
_MIN_INTERVAL: Final = timedelta(minutes=15)
_RECHECK: Final = timedelta(days=30)
_RETRY: Final = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class _Reading:
    """Keep the original verification time when another stream is retried."""

    volume: Volume
    verified: datetime


@dataclass(frozen=True, slots=True)
class _Month:
    """Track the last monthly request separately from its verified streams."""

    revision: str
    checked: datetime
    readings: dict[str, _Reading]

    def next_check(self, expected: set[str]) -> datetime:
        """Retry missing streams daily without extending older readings' lifetimes."""
        retry = self.checked + _RETRY
        if not expected.issubset(self.readings):
            return retry
        oldest = min(self.readings[kind].verified for kind in expected)
        return max(retry, oldest + _RECHECK)

    def serialize(self) -> dict[str, object]:
        """Keep raw provider records and identities out of storage."""
        return {
            "revision": self.revision,
            "checked": self.checked.isoformat(),
            "volumes": {
                kind: {
                    "unit": reading.volume.unit,
                    "amount": reading.volume.amount,
                    "verified": reading.verified.isoformat(),
                }
                for kind, reading in self.readings.items()
            },
        }


@dataclass(frozen=True, slots=True)
class ProfileStatus:
    """Describe the verified inputs behind a single stream's current profile."""

    profile: UsageProfile
    last_verified: datetime
    stale: bool


def usage_history_store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, object]]:
    """Create the versioned private history store for one config entry."""
    return Store(hass, 1, f"{DOMAIN}_usage_history_{entry_id}", private=True)


def _read_volume(
    kind: str, raw: object, month: date, checked: datetime
) -> _Reading | None:
    """Require a verification after the month and no later than its last check."""
    if not isinstance(raw, dict):
        return None
    unit = volume_unit(kind, raw.get("unit"))
    amount = raw.get("amount")
    if not unit or not valid_amount(amount):
        return None
    try:
        # Older records used the request time for every returned stream.
        verified = datetime.fromisoformat(raw.get("verified", checked.isoformat()))
        if verified.tzinfo is None or verified > checked:
            return None
        if month >= verified.astimezone(AMSTERDAM).date().replace(day=1):
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    return _Reading(Volume(unit, amount), verified)


def _read_month(raw: object, month: date, now: datetime) -> _Month | None:
    """Reject invalid times or malformed monthly cache records."""
    if not isinstance(raw, dict) or not isinstance(raw.get("volumes"), dict):
        return None
    revision = raw.get("revision")
    if not isinstance(revision, str) or not isinstance(raw.get("checked"), str):
        return None
    try:
        checked = datetime.fromisoformat(raw["checked"])
    except ValueError:
        return None
    if checked.tzinfo is None or checked > now:
        return None
    readings = {}
    for kind in CATEGORIES:
        reading = _read_volume(kind, raw["volumes"].get(kind), month, checked)
        if reading is not None:
            readings[kind] = reading
    return _Month(revision, checked, readings)


def _invoice_months(
    invoices: Invoices, site: DeliverySite, period: date
) -> dict[date, str]:
    """Discover closed candidate periods without treating a bill as proof of usage."""
    by_month: dict[date, set[tuple[str, float]]] = {}
    for invoice in invoices.all_periods_invoices:
        start = invoice.StartDate
        if start.tzinfo is None:
            continue
        month = start.astimezone(AMSTERDAM).date().replace(day=1)
        if month >= period or (
            site.deliveryStartDate and month < site.deliveryStartDate
        ):
            continue
        by_month.setdefault(month, set()).add((invoice.id, invoice.TotalAmount))
    return {
        month: sha256(repr(sorted(records)).encode()).hexdigest()
        for month, records in by_month.items()
    }


class UsageHistoryCoordinator(DataUpdateCoordinator[dict[str, ProfileStatus]]):
    """Share one optional, bounded monthly fetch across all enabled profiles."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry[FrankEnergieEntryData], site: str
    ) -> None:
        """Bind this coordinator to the current runtime and selected site."""
        self._entry = entry
        self._owner = entry.runtime_data
        interval = self._owner.invoice_coordinator.update_interval or _MIN_INTERVAL
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name="Frank Energie usage history",
            update_interval=max(interval, _MIN_INTERVAL),
            always_update=False,
        )
        self.data = {}
        self._site = site
        self._scope = sha256(site.encode()).hexdigest()
        self._store = usage_history_store(hass, entry.entry_id)
        self._months: dict[date, _Month] = {}
        self._last_input: dict[str, tuple[date, dict[date, Volume | None]]] = {}
        self._last_profile: dict[str, UsageProfile | None] = {}
        self._retry: dict[date, datetime] = {}
        self._next_fetch: datetime | None = None
        self._started = False
        self._loaded = False
        self._export_seen = False

    @callback
    def async_start(self) -> None:
        """Start the background backfill only once an entity is enabled."""
        if not self._started:
            self._started = True
            # Finish attaching the other enabled streams before the first fetch.
            self._entry.async_create_background_task(
                self.hass,
                self.async_refresh(),
                "Frank Energie usage history",
                eager_start=False,
            )

    async def async_restore_export(self) -> bool:
        """Check the selected site's private cache before registering sensors."""
        try:
            await self._async_restore(datetime.now(UTC))
        except UpdateFailed:
            # Optional history must not block setup of the regular sensors.
            return False
        return self._export_seen or any(
            (reading := month.readings.get("feed_in")) is not None
            and reading.volume.amount > 0
            for month in self._months.values()
        )

    @callback
    def async_note_export(self) -> None:
        """Remember a positive daily reading even before a profile is enabled."""
        if self._export_seen:
            return
        self._export_seen = True
        if self._loaded:
            self._entry.async_create_task(
                self.hass, self._async_save(), "Remember Frank Energie export"
            )

    @property
    def site_active(self) -> bool:
        """Check ownership before adding entities or saving a late result."""
        try:
            self._active_site()
        except UpdateFailed:
            return False
        return True

    def _active_site(self) -> DeliverySite:
        """Reject a superseded runtime or changed site before using its data."""
        site = self._owner.settings_coordinator.data.get(DATA_DELIVERY_SITE)
        statistics = self._owner.statistics_coordinator
        if (
            getattr(self._entry, "runtime_data", None) is not self._owner
            or self._entry.data.get("site_reference") != self._site
            or statistics.site_reference != self._site
            or not statistics.api.is_authenticated
            or not isinstance(site, DeliverySite)
            or site.reference != self._site
        ):
            raise UpdateFailed("Usage history requires the original authenticated site")
        return site

    async def _async_restore(self, now: datetime) -> None:
        """Read only validated closed months belonging to the selected site."""
        try:
            stored = await self._store.async_load()
        except (HomeAssistantError, OSError) as err:
            raise UpdateFailed("Unable to load usage history") from err
        self._loaded = True
        if not isinstance(stored, dict) or stored.get("scope") != self._scope:
            return
        self._export_seen = self._export_seen or stored.get("export_seen") is True
        months = stored.get("months")
        if not isinstance(months, dict):
            return
        for key, raw in months.items():
            try:
                month = date.fromisoformat(key)
            except (TypeError, ValueError):
                continue
            value = _read_month(raw, month, now)
            if (
                value
                and month.day == 1
                and month < value.checked.astimezone(AMSTERDAM).date().replace(day=1)
            ):
                self._months[month] = value

    async def _async_save(self) -> None:
        """Persist only normalized aggregates, never intervals or invoice details."""
        if not self.site_active:
            return
        payload: dict[str, object] = {
            "scope": self._scope,
            "export_seen": self._export_seen,
            "months": {
                month.isoformat(): record.serialize()
                for month, record in self._months.items()
            },
        }
        try:
            await self._store.async_save(payload)
        except (HomeAssistantError, OSError) as err:
            _LOGGER.warning("Unable to save usage history (%s)", type(err).__name__)

    def _enabled_streams(self) -> set[str]:
        """Limit retries and publication to enabled sensors on active contracts."""
        contracts = known_site_contracts(self._active_site()) or set()
        return {
            kind
            for kind in self.async_contexts()
            if ("GAS" if kind == "gas" else "ELECTRICITY") in contracts
        }

    def _due_since(
        self, month: date, revision: str, now: datetime, expected: set[str]
    ) -> datetime | None:
        """Return the queue timestamp, prioritizing untried or corrected periods."""
        retry = self._retry.get(month)
        if retry is not None and retry > now:
            return None
        cached = self._months.get(month)
        if cached is None or cached.revision != revision:
            return retry or datetime.min.replace(tzinfo=UTC)
        if now < cached.next_check(expected):
            return None
        return retry or cached.checked

    def _due_month(
        self,
        candidates: dict[date, str],
        period: date,
        now: datetime,
        expected: set[str],
    ) -> date | None:
        """Fill the previous year first, then YTD and older years before rechecks."""
        due: list[tuple[datetime, int, date]] = []
        for month, revision in candidates.items():
            previous = self._due_since(month, revision, now, expected)
            if previous is None:
                continue
            priority = (
                0 if month.year == period.year - 1 else period.year - month.year + 1
            )
            due.append((previous, priority, month))
        return min(due)[-1] if due else None

    async def _async_fetch(self, month: date, revision: str, now: datetime) -> None:
        """Use the shared SDK cooldown and isolate failures from other resources."""
        statistics = self._owner.statistics_coordinator
        self._next_fetch = now + _MIN_INTERVAL
        try:
            async with asyncio.timeout(20):
                usage = await statistics.async_api_call(
                    "period_usage_and_costs",
                    statistics.api.period_usage_and_costs,
                    self._site,
                    month.strftime("%Y-%m"),
                )
        except RateLimitException:
            # The shared client already guards the full server deadline.
            self._retry[month] = self._next_fetch
            return
        except (
            FrankEnergieException,
            ClientError,
            TimeoutError,
            ValueError,
            TypeError,
        ) as err:
            _LOGGER.debug("Historical usage unavailable (%s)", type(err).__name__)
            self._retry[month] = now + _RETRY
            return
        if not isinstance(usage, PeriodUsageAndCosts):
            self._retry[month] = now + _RETRY
            return
        volumes = await self.hass.async_add_executor_job(verified_volumes, usage, month)
        if not (enabled := self._enabled_streams()):
            return
        checked = datetime.now(UTC)
        previous = self._months.get(month)
        readings = {
            kind: _Reading(volume, checked)
            for kind, volume in volumes.items()
            if kind in enabled
        }
        if previous is not None and previous.revision == revision:
            # An omitted category says nothing about an earlier verified value.
            # A present but invalid category must still fail validation.
            for kind, reading in previous.readings.items():
                if kind in enabled and getattr(usage, kind) is None:
                    readings[kind] = reading
        self._months[month] = _Month(revision, checked, readings)
        self._retry.pop(month, None)
        await self._async_save()

    def _profile_for(
        self, history: dict[date, dict[str, Volume]], kind: str, period: date
    ) -> UsageProfile | None:
        """Recalculate only when a stream's volumes, coverage or calendar change."""
        inputs = (
            period,
            {month: values.get(kind) for month, values in history.items()},
        )
        if inputs != self._last_input.get(kind):
            self._last_profile[kind] = usage_profile(history, kind, period)
            self._last_input[kind] = inputs
        return self._last_profile[kind]

    def _profiles(
        self, candidates: dict[date, str], period: date, stale: bool
    ) -> dict[str, ProfileStatus]:
        """Exclude unconfirmed corrections, retaining timestamps on failed fetches."""
        history = {}
        for month, revision in candidates.items():
            cached = self._months.get(month)
            history[month] = (
                {kind: reading.volume for kind, reading in cached.readings.items()}
                if cached and cached.revision == revision
                else {}
            )
        output: dict[str, ProfileStatus] = {}
        for kind in self._enabled_streams():
            profile = self._profile_for(history, kind, period)
            if profile is not None:
                verified = [
                    self._months[month].readings[kind].verified
                    for month, values in history.items()
                    if kind in values and values[kind].unit == profile.unit
                ]
                output[kind] = ProfileStatus(
                    profile,
                    max(verified),
                    stale
                    or bool(self._retry.keys() & candidates.keys())
                    or datetime.now(UTC) - min(verified) >= _RECHECK,
                )
        return output

    def _invoice_index(self) -> tuple[date, dict[date, str], bool]:
        """Snapshot the current billing revisions, local month and source status."""
        site = self._active_site()
        source = self._owner.invoice_coordinator
        invoices = source.data.get(DATA_INVOICES)
        if not isinstance(invoices, Invoices):
            raise UpdateFailed("No invoice history available")
        period = datetime.now(AMSTERDAM).date().replace(day=1)
        return (
            period,
            _invoice_months(invoices, site, period),
            not source.last_update_success,
        )

    async def _async_update_data(self) -> dict[str, ProfileStatus]:
        """Reconcile the current invoice index and fetch at most one due month."""
        if not self._loaded:
            await self._async_restore(datetime.now(UTC))
        period, candidates, stale = self._invoice_index()
        expected = self._enabled_streams()
        now = datetime.now(UTC)
        if (
            expected
            and not stale
            and not self._entry.pref_disable_polling
            and not api_maintenance_active(now)
            and (self._next_fetch is None or now >= self._next_fetch)
        ):
            month = self._due_month(candidates, period, now, expected)
            if month is not None:
                await self._async_fetch(month, candidates[month], now)
                # The independent invoice refresh may have corrected a month in flight.
                period, candidates, stale = self._invoice_index()
        return self._profiles(candidates, period, stale)
