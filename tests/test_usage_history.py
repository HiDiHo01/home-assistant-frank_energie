"""Exercise optional history retrieval and profile sensors through Home Assistant."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from freezegun import api as freezegun_api
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import Recorder
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, State
from homeassistant.config_entries import RELOAD_AFTER_UPDATE_DELAY, ConfigEntry
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.icon import async_get_icons
from homeassistant.helpers.storage import Store
from homeassistant.util.file import WriteError
from python_frank_energie.exceptions import (
    AuthException,
    RateLimitException,
    RequestException,
)
from python_frank_energie.models import (
    Authentication,
    Invoice,
    Invoices,
    PeriodUsageAndCosts,
)
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.frank_energie import FrankEnergieEntryData
from custom_components.frank_energie.const import (
    CONF_INSIGHT_PERIOD,
    DATA_INSIGHT_PERIOD,
    DATA_INSIGHT_USAGE,
    DATA_INVOICES,
    DATA_USAGE,
    DOMAIN,
)
from custom_components.frank_energie.consumption_profile import AMSTERDAM
from custom_components.frank_energie.coordinator import AnnualUsage
from custom_components.frank_energie.usage_history import (
    UsageHistoryCoordinator,
    usage_history_store,
)
from custom_components.frank_energie.usage_statistics import (
    async_deferred_usage_days,
    async_save_usage_days,
)

from .test_consumption_profile import annual_usage, monthly_usage
from .test_contract_support import _api_for_contracts
from .test_usage_statistics import _category, _entry, _history, _reading, _setup

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

_START = datetime(2026, 2, 15, 8, tzinfo=UTC)
_METRICS = ("weight", "annual", "current_month", "remaining")


def _invoice(year: int, month: int) -> Invoice:
    """Identify a candidate local month by its offset-aware billing start."""
    start = datetime(year, month, 1, tzinfo=AMSTERDAM).astimezone(UTC)
    return Invoice(f"private-{year}-{month}", start, "private description", 400.0)


def _api(contracts: tuple[str, ...] = ("ELECTRICITY",)) -> AsyncMock:
    """Supply one full year plus January and duplicate, current and future bills."""
    api = _api_for_contracts(contracts, 15)
    records = [_invoice(2025, i) for i in range(1, 13)]
    api.invoices.return_value = Invoices(
        records + [records[0], _invoice(2026, 1), _invoice(2026, 2), _invoice(2026, 3)]
    )

    def usage(site: str, period: str) -> PeriodUsageAndCosts | None:
        """Return annual or monthly readings independently of the Insight day."""
        if len(period) == 4:
            return annual_usage(int(period))
        if len(period) != 7:
            return None
        return monthly_usage(date.fromisoformat(f"{period}-01"))

    api.period_usage_and_costs.side_effect = usage
    return api


def _requests(api: AsyncMock) -> list[tuple[str, str]]:
    """Ignore regular daily usage traffic when checking annual and monthly calls."""
    return [
        request.args
        for request in api.period_usage_and_costs.await_args_list
        if len(request.args[1]) in (4, 7)
    ]


def _state(hass: HomeAssistant, entity_id: str) -> State:
    """Require the sensor to exist even when data are temporarily unavailable."""
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state


def _enable(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, str]:
    """Restore the user's enabled electricity profile registry entries at setup."""
    registry = er.async_get(hass)
    return {
        metric: registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{entry.entry_id}_usage_profile_electricity_{metric}",
            config_entry=entry,
            suggested_object_id=f"electricity_{metric}",
        ).entity_id
        for metric in _METRICS
    }


async def _start(
    hass: HomeAssistant, entry: MockConfigEntry, api: AsyncMock
) -> UsageHistoryCoordinator:
    """Capture the real coordinator while exercising normal platform setup."""
    coordinator: UsageHistoryCoordinator | None = None

    def capture(
        instance: HomeAssistant, config: ConfigEntry[FrankEnergieEntryData], site: str
    ) -> UsageHistoryCoordinator:
        """Observe the instance without replacing its behavior."""
        nonlocal coordinator
        coordinator = UsageHistoryCoordinator(instance, config, site)
        return coordinator

    with patch(
        "custom_components.frank_energie.profile_sensor.UsageHistoryCoordinator",
        side_effect=capture,
    ):
        await _setup(hass, entry, api)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator is not None
    return coordinator


async def _fill(
    coordinator: UsageHistoryCoordinator, freezer: FrozenDateTimeFactory
) -> None:
    """Advance one interval for the remaining closed January after the full year."""
    freezer.tick(timedelta(hours=1))
    await coordinator.async_refresh()


@pytest.mark.parametrize(
    "contracts", [("GAS",), ("ELECTRICITY",), ("GAS", "ELECTRICITY")]
)
async def test_opt_in_and_feed_in_discovery(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, contracts: tuple[str, ...]
) -> None:
    """Only registered contracts appear and disabled sensors never fetch history."""
    freezer.move_to(_START)
    api = _api(contracts)
    entry = _entry(hass)
    await _setup(hass, entry, api)
    registry = er.async_get(hass)

    def registered() -> set[str]:
        """Get just the optional profile IDs and verify their default state."""
        prefix = f"{entry.entry_id}_usage_profile_"
        profiles = [
            item
            for item in er.async_entries_for_config_entry(registry, entry.entry_id)
            if item.unique_id.startswith(prefix)
        ]
        assert all(
            item.disabled_by == er.RegistryEntryDisabler.INTEGRATION
            for item in profiles
        )
        return {item.unique_id.removeprefix(prefix) for item in profiles}

    expected = {f"{kind.lower()}_{metric}" for kind in contracts for metric in _METRICS}
    assert registered() == expected
    statistics = entry.runtime_data.statistics_coordinator
    usage = monthly_usage(date(2026, 1, 1))
    statistics.async_set_updated_data(
        {**statistics.data, DATA_USAGE: replace(usage, feed_in=usage.electricity)}
    )
    await hass.async_block_till_done()
    if "ELECTRICITY" in contracts:
        expected.update(f"feed_in_{metric}" for metric in _METRICS)
    assert registered() == expected
    assert not _requests(api)


async def test_feed_in_discovery_survives_zero_export_only_for_the_same_site(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Keep the original feed-in entity through winter without crossing sites."""
    freezer.move_to(_START)
    entry = _entry(hass)
    api = _api()
    registry = er.async_get(hass)
    unique_id = f"{entry.entry_id}_usage_profile_feed_in_weight"
    zero = monthly_usage(date(2026, 1, 1), 0)
    positive = monthly_usage(date(2026, 1, 1))

    def usage(site: str, period: str) -> PeriodUsageAndCosts:
        """Report a zero day and return independent, complete export months."""
        if len(period) == 4:
            year = annual_usage(int(period))
            return replace(year, feed_in=year.electricity)
        if len(period) != 7:
            return replace(zero, feed_in=zero.electricity)
        month = monthly_usage(date.fromisoformat(f"{period}-01"))
        return replace(month, feed_in=month.electricity)

    api.period_usage_and_costs.side_effect = usage
    await _setup(hass, entry, api)
    assert registry.async_get_entity_id("sensor", DOMAIN, unique_id) is None
    stats = entry.runtime_data.statistics_coordinator
    assert positive.electricity is not None
    invalid = replace(positive.electricity, unit="m³")
    stats.async_set_updated_data(
        {**stats.data, DATA_USAGE: replace(positive, feed_in=invalid)}
    )
    await hass.async_block_till_done()
    assert registry.async_get_entity_id("sensor", DOMAIN, unique_id) is None
    stats.async_set_updated_data(
        {**stats.data, DATA_USAGE: replace(positive, feed_in=positive.electricity)}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
    assert entity_id is not None
    assert not _requests(api)
    with patch("custom_components.frank_energie.FrankEnergie", return_value=api):
        registry.async_update_entity(entity_id, disabled_by=None)
        await hass.async_block_till_done()
        freezer.tick(timedelta(seconds=RELOAD_AFTER_UPDATE_DELAY + 1))
        async_fire_time_changed(hass, datetime.now(UTC))
        await hass.async_block_till_done(wait_background_tasks=True)
    assert _requests(api) == [("test-site", "2025")]
    assert await hass.config_entries.async_unload(entry.entry_id)
    coordinator = await _start(hass, entry, api)
    await _fill(coordinator, freezer)
    original = _state(hass, entity_id).state
    assert float(original) == pytest.approx(100 * 28 / 365)
    assert await hass.config_entries.async_unload(entry.entry_id)
    store = usage_history_store(hass, entry.entry_id)
    cached = await store.async_load()
    assert cached is not None
    assert cached.pop("export_seen") is True
    await store.async_save(cached)
    await _start(hass, entry, api)
    assert _state(hass, entity_id).state == original
    assert len(_requests(api)) == 2

    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "site_reference": "other-site"}
    )
    await _start(hass, entry, api)
    assert len(_requests(api)) == 2
    state = hass.states.get(entity_id)
    assert state is None or state.state == STATE_UNAVAILABLE


async def test_profile_backfill_and_restore(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Bound requests across sensors, preserve selection and reuse private history."""
    freezer.move_to(_START)
    api = _api()
    entry = _entry(hass)
    entity_ids = _enable(hass, entry)
    coordinator = await _start(hass, entry, api)
    stats = entry.runtime_data.statistics_coordinator
    selected = stats.insight_period
    assert float(_state(hass, entity_ids["weight"]).state) == pytest.approx(
        100 * 28 / 365
    )
    assert _state(hass, entity_ids["annual"]).state == STATE_UNAVAILABLE
    await asyncio.gather(coordinator.async_refresh(), coordinator.async_refresh())
    assert _requests(api) == [("test-site", "2025")]
    await _fill(coordinator, freezer)
    assert _requests(api) == [("test-site", "2025"), ("test-site", "2026-01")]
    assert stats.insight_period == selected
    expected = {
        "weight": 100 * 28 / 365,
        "annual": 365,
        "current_month": 28,
        "remaining": 334,
    }
    for metric, value in expected.items():
        state = _state(hass, entity_ids[metric])
        assert float(state.state) == pytest.approx(value)
        assert state.attributes["unit_of_measurement"] == (
            "%" if metric == "weight" else "kWh"
        )
        assert "state_class" not in state.attributes
        assert state.attributes["stale"] is False
        assert "test-site" not in str(state.attributes)
    weights = _state(hass, entity_ids["weight"]).attributes
    assert weights["reference_years"] == [2025]
    assert sum(weights["monthly_weights"].values()) == pytest.approx(100)
    annual = _state(hass, entity_ids["annual"]).attributes
    assert annual["through"] == "2026-01-31"
    assert annual["ytd_complete"] is True
    cache = await usage_history_store(hass, entry.entry_id).async_load()
    assert cache is not None
    assert isinstance(cache["months"], dict)
    assert len(cache["months"]) == 13
    assert all(
        value not in str(cache) for value in ("private-", "test-site", "items", "costs")
    )
    assert await hass.config_entries.async_unload(entry.entry_id)
    await _start(hass, entry, api)
    assert len(_requests(api)) == 2
    assert float(_state(hass, entity_ids["annual"]).state) == pytest.approx(365)
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert await usage_history_store(hass, entry.entry_id).async_load() is None


async def test_correction_invalidation_and_stale_recovery(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Do not reuse a superseded month or advance verification times on failure."""
    freezer.move_to(_START)
    entry = _entry(hass)
    api = _api()
    ids = _enable(hass, entry)
    coordinator = await _start(hass, entry, api)
    await _fill(coordinator, freezer)
    original = _state(hass, ids["annual"])
    invoices = entry.runtime_data.invoice_coordinator
    invoices.last_update_success = False
    await coordinator.async_refresh()
    stale = _state(hass, ids["annual"])
    assert stale.attributes["stale"] is True
    assert stale.attributes["last_verified"] == original.attributes["last_verified"]
    assert stale.state == original.state
    invoices.last_update_success = True
    source = invoices.data[DATA_INVOICES].all_periods_invoices
    source[-3] = replace(source[-3], TotalAmount=500)
    freezer.tick(timedelta(hours=1))
    api.period_usage_and_costs.side_effect = RequestException(
        "sensitive provider message"
    )
    await coordinator.async_refresh()
    assert _requests(api)[-1] == ("test-site", "2026-01")
    assert _state(hass, ids["annual"]).state == STATE_UNAVAILABLE
    assert _state(hass, ids["weight"]).attributes["stale"] is True
    assert entry.runtime_data.price_coordinator.last_update_success
    assert entry.runtime_data.statistics_coordinator.last_update_success
    freezer.tick(timedelta(days=1))
    api.period_usage_and_costs.side_effect = None
    api.period_usage_and_costs.return_value = monthly_usage(date(2026, 1, 1), 2)
    await coordinator.async_refresh()
    assert float(_state(hass, ids["annual"]).state) == pytest.approx(730)
    assert _state(hass, ids["weight"]).attributes["stale"] is False
    assert _requests(api)[-2:] == [("test-site", "2026-01")] * 2


async def test_monthly_history_defers_a_recovered_read(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Keep annual data available and respect the normal monthly retry delay."""
    freezer.move_to(_START)
    entry = _entry(hass)
    api = _api()
    ids = _enable(hass, entry)
    coordinator = await _start(hass, entry, api)
    api.renew_token.return_value = Authentication("new-access", "new-refresh", None)
    api.period_usage_and_costs.side_effect = AuthException("expired")
    await _fill(coordinator, freezer)
    assert coordinator.last_update_success
    assert _state(hass, ids["weight"]).attributes["stale"] is True
    freezer.tick(timedelta(hours=1))
    await coordinator.async_refresh()
    api.renew_token.assert_awaited_once()
    assert _requests(api) == [("test-site", "2025"), ("test-site", "2026-01")]


async def test_history_respects_maintenance_and_shared_cooldown(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Avoid requests while maintenance or the shared usage cooldown applies."""
    freezer.move_to(_START)
    entry = _entry(hass)
    api = _api()
    _enable(hass, entry)
    coordinator = await _start(hass, entry, api)
    freezer.move_to("2026-02-16T00:15:00Z")
    await coordinator.async_refresh()
    assert len(_requests(api)) == 1
    stats = entry.runtime_data.statistics_coordinator
    api.period_usage_and_costs.side_effect = RateLimitException(
        "PeriodUsageAndCosts", retry_after=7200
    )
    freezer.tick(timedelta(hours=1))
    with pytest.raises(RateLimitException):
        await stats.async_api_call(
            "period_usage_and_costs",
            api.period_usage_and_costs,
            "test-site",
            "2026-02-15",
        )
    await coordinator.async_refresh()
    assert len(_requests(api)) == 1
    freezer.tick(timedelta(hours=2))
    api.period_usage_and_costs.side_effect = _api().period_usage_and_costs.side_effect
    await coordinator.async_refresh()
    assert len(_requests(api)) == 2


async def test_new_runtime_cannot_receive_retired_history(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Reject an in-flight response when the runtime changes and isolate the cache."""
    freezer.move_to(_START)
    entry = _entry(hass)
    api = _api()
    _enable(hass, entry)
    coordinator = await _start(hass, entry, api)
    store = usage_history_store(hass, entry.entry_id)
    original = await store.async_load()
    assert original is not None
    owner = entry.runtime_data

    async def replace_owner(site: str, period: str) -> PeriodUsageAndCosts:
        """Publish a replacement owner before returning this month's data."""
        entry.runtime_data = replace(owner)
        return monthly_usage(date.fromisoformat(f"{period}-01"))

    api.period_usage_and_costs.side_effect = replace_owner
    freezer.tick(timedelta(hours=1))
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert await store.async_load() == original
    entry.runtime_data = owner


async def test_cache_scope_and_invalid_rows(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Never use another site's totals, invalid months, future or non-finite rows."""
    freezer.move_to(_START)
    entry = _entry(hass)
    api = _api()
    ids = _enable(hass, entry)
    coordinator = await _start(hass, entry, api)
    await _fill(coordinator, freezer)
    store = usage_history_store(hass, entry.entry_id)
    original = await store.async_load()
    assert original is not None
    assert await hass.config_entries.async_unload(entry.entry_id)
    await store.async_save({**original, "scope": "other-site"})
    # A failed year fetch must leave foreign data unavailable.
    api.period_usage_and_costs.side_effect = None
    api.period_usage_and_costs.return_value = None
    await _start(hass, entry, api)
    assert _state(hass, ids["weight"]).state == STATE_UNAVAILABLE
    assert _requests(api)[-1] == ("test-site", "2025")
    assert await hass.config_entries.async_unload(entry.entry_id)
    api.period_usage_and_costs.side_effect = _api().period_usage_and_costs.side_effect
    months = original["months"]
    assert isinstance(months, dict)
    months["bad"] = []
    months["2025-03-01"]["volumes"]["electricity"]["amount"] = "nan"
    months["2025-04-01"]["checked"] = "2099-01-01T10:00:00+00:00"
    await store.async_save(original)
    await _start(hass, entry, api)
    assert _state(hass, ids["weight"]).state == STATE_UNAVAILABLE
    assert _requests(api)[-1] == ("test-site", "2025-04")


async def test_local_month_rollover_and_missing_ytd(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Expose gaps through the last verified cutoff and reset forecasts in January."""
    freezer.move_to(_START)
    entry = _entry(hass)
    api = _api()
    ids = _enable(hass, entry)
    coordinator = await _start(hass, entry, api)
    await _fill(coordinator, freezer)
    freezer.move_to("2026-02-28T23:00:00Z")
    api.period_usage_and_costs.side_effect = None
    api.period_usage_and_costs.return_value = None
    await coordinator.async_refresh()
    annual = _state(hass, ids["annual"])
    assert annual.attributes["through"] == "2026-01-31"
    assert annual.attributes["ytd_complete"] is False
    assert float(_state(hass, ids["current_month"]).state) == pytest.approx(31)
    freezer.move_to("2026-12-31T23:00:00Z")
    await coordinator.async_refresh()
    assert _state(hass, ids["annual"]).state == STATE_UNAVAILABLE
    assert _state(hass, ids["weight"]).attributes["reference_years"] == [2025]
    assert float(_state(hass, ids["weight"]).state) == pytest.approx(100 * 31 / 365)


@pytest.mark.parametrize("signal_start", [True, False])
async def test_history_cancellation_preserves_verified_cache(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, signal_start: bool
) -> None:
    """Cancel and await the refresh even when the start barrier times out."""
    freezer.move_to(_START)
    entry = _entry(hass)
    api = _api()
    _enable(hass, entry)
    coordinator = await _start(hass, entry, api)
    store = usage_history_store(hass, entry.entry_id)
    original = await store.async_load()
    assert original is not None
    freezer.tick(timedelta(hours=1))
    started = asyncio.Event()

    async def hold_request(site: str, period: str) -> None:
        """Block this request until the caller cancels its actual task."""
        assert (site, period) == ("test-site", "2026-01")
        if signal_start:
            started.set()
        async with asyncio.timeout(5):
            await asyncio.Event().wait()

    api.period_usage_and_costs.side_effect = hold_request
    outcome = nullcontext() if signal_start else pytest.raises(TimeoutError)
    with patch.object(asyncio.get_running_loop(), "time", freezegun_api.real_monotonic):
        task = hass.async_create_task(coordinator.async_refresh())
        try:
            with outcome:
                async with asyncio.timeout(3 if signal_start else 0.1):
                    await started.wait()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert task.cancelled()
    assert await store.async_load() == original


async def test_profile_sensor_icons(hass: HomeAssistant) -> None:
    """Check all twelve profile defaults independently of other service icons."""
    icons = (await async_get_icons(hass, "entity", (DOMAIN,)))[DOMAIN]["sensor"]
    expected = {
        "weight": "mdi:chart-pie",
        "annual": "mdi:chart-line",
        "current_month": "mdi:calendar-month",
        "remaining": "mdi:calendar-clock",
    }
    assert {
        key: value for key, value in icons.items() if key.startswith("usage_profile_")
    } == {
        f"usage_profile_{kind}_{metric}": {"default": icon}
        for kind in ("electricity", "feed_in", "gas")
        for metric, icon in expected.items()
    }


async def test_history_retains_only_enabled_streams(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Keep bundled gas and export totals out of an electricity-only cache."""
    freezer.move_to(_START)
    entry = _entry(hass)
    api = _api(("ELECTRICITY", "GAS"))
    _enable(hass, entry)
    year = annual_usage(2025)

    def usage(site: str, period: str) -> PeriodUsageAndCosts | None:
        """Supply three valid streams together for the annual request."""
        if period != "2025":
            return None
        return replace(year, gas=year.electricity, feed_in=year.electricity)

    api.period_usage_and_costs.side_effect = usage
    await _start(hass, entry, api)
    cached = await usage_history_store(hass, entry.entry_id).async_load()
    assert cached is not None
    months = cached["months"]
    assert isinstance(months, dict)
    assert set(months["2025-01-01"]["volumes"]) == {"electricity"}


@pytest.mark.parametrize("gas_only", [False, True])
async def test_partial_dual_contract_retries_missing_gas_after_one_day(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, gas_only: bool
) -> None:
    """Recover gas promptly without treating optional feed-in as mandatory."""
    freezer.move_to(_START)
    api = _api(("ELECTRICITY", "GAS"))
    entry = _entry(hass)
    electricity = _enable(hass, entry)
    gas = er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_usage_profile_gas_weight",
        config_entry=entry,
        suggested_object_id="gas_weight",
    )
    api.invoices.return_value = Invoices(
        [_invoice(2025, month) for month in range(1, 13)]
    )
    first = date(2025, 1, 1)

    def usage(site: str, period: str) -> PeriodUsageAndCosts | None:
        """Supply gas only after the provider has corrected the missing month."""
        if period == "2025":
            year = annual_usage(2025)
            assert year.electricity
            if datetime.now(UTC) >= _START + timedelta(days=30):
                return replace(year, gas=year.electricity, electricity=None)
            gas_rows = year.electricity.items[:-1]
            return replace(year, gas=replace(year.electricity, items=gas_rows))
        if len(period) != 7:
            return None
        month = date.fromisoformat(f"{period}-01")
        result = monthly_usage(month)
        if month == first:
            if datetime.now(UTC) < _START + timedelta(days=1):
                return result
            if gas_only:
                return replace(result, gas=result.electricity, electricity=None)
        return replace(result, gas=result.electricity)

    api.period_usage_and_costs.side_effect = usage
    coordinator = await _start(hass, entry, api)
    cached = await usage_history_store(hass, entry.entry_id).async_load()
    assert cached is not None
    months = cached["months"]
    assert isinstance(months, dict)
    assert set(months["2025-01-01"]["volumes"]) == {"electricity"}
    original = _state(hass, electricity["weight"]).state
    verified = _state(hass, electricity["weight"]).attributes["last_verified"]
    assert float(original) == pytest.approx(100 * 28 / 365)
    assert _state(hass, gas.entity_id).state == STATE_UNAVAILABLE
    assert _requests(api) == [("test-site", "2025")]

    freezer.move_to(_START + timedelta(days=1))
    await coordinator.async_refresh()
    assert _requests(api)[-1] == ("test-site", "2025-01")
    assert _state(hass, electricity["weight"]).state == original
    assert float(_state(hass, gas.entity_id).state) == pytest.approx(100 * 28 / 365)

    freezer.tick(timedelta(days=1))
    await coordinator.async_refresh()
    assert len(_requests(api)) == 2
    if not gas_only:
        return
    assert await hass.config_entries.async_unload(entry.entry_id)
    coordinator = await _start(hass, entry, api)
    assert _state(hass, electricity["weight"]).attributes["last_verified"] == verified
    assert _state(hass, gas.entity_id).attributes["last_verified"] != verified
    assert len(_requests(api)) == 2

    with patch.object(asyncio.get_running_loop(), "time", freezegun_api.real_monotonic):
        # A gas-only retry must not reset the electricity recheck deadline.
        freezer.move_to(_START + timedelta(days=30))
        await coordinator.async_refresh()
        assert _requests(api)[-1] == ("test-site", "2025")
        assert len(_requests(api)) == 3
        assert _state(hass, electricity["weight"]).attributes["stale"] is True
        assert _state(hass, gas.entity_id).attributes["stale"] is False

        # A different invoice must not inherit the older electricity reading.
        invoices = api.invoices.return_value.all_periods_invoices
        invoices[0] = replace(invoices[0], TotalAmount=500)
        freezer.tick(timedelta(hours=1))
        await coordinator.async_refresh()
        assert len(_requests(api)) == 4
        assert _state(hass, electricity["weight"]).state == STATE_UNAVAILABLE
        assert float(_state(hass, gas.entity_id).state) == pytest.approx(100 * 31 / 365)


@pytest.mark.parametrize("corrected", [True, False])
async def test_invoice_changes_during_history_retrieval(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, corrected: bool
) -> None:
    """Apply the latest invoice revision and availability to the same publication."""
    freezer.move_to(_START)
    api = _api()
    entry = _entry(hass)
    ids = _enable(hass, entry)
    coordinator = await _start(hass, entry, api)
    source = entry.runtime_data.invoice_coordinator

    async def usage(site: str, period: str) -> PeriodUsageAndCosts | None:
        """Publish a new invoice snapshot while fetching January's readings."""
        if len(period) != 7:
            return None
        if period == "2026-01":
            if corrected:
                records = list(source.data[DATA_INVOICES].all_periods_invoices)
                records[-3] = replace(records[-3], TotalAmount=500)
                # The next scheduled invoice poll must also see the correction.
                api.invoices.return_value = Invoices(records)
                source.async_set_updated_data(
                    {**source.data, DATA_INVOICES: api.invoices.return_value}
                )
            else:
                source.last_update_success = False
        return monthly_usage(date.fromisoformat(f"{period}-01"))

    api.period_usage_and_costs.side_effect = usage
    # Advance only the wall clock while driving history explicitly, so a
    # scheduled invoice refresh cannot replace the simulated outage.
    with patch.object(asyncio.get_running_loop(), "time", freezegun_api.real_monotonic):
        await _fill(coordinator, freezer)
        weight = _state(hass, ids["weight"])
        assert weight.attributes["stale"] is (not corrected)
        if corrected:
            assert _state(hass, ids["annual"]).state == STATE_UNAVAILABLE
            freezer.tick(timedelta(hours=1))
            api.period_usage_and_costs.side_effect = None
            api.period_usage_and_costs.return_value = monthly_usage(date(2026, 1, 1), 2)
            await coordinator.async_refresh()
            assert _requests(api)[-2:] == [("test-site", "2026-01")] * 2
            assert float(_state(hass, ids["annual"]).state) == pytest.approx(730)


@pytest.mark.usefixtures("recorder_db_url")
@pytest.mark.parametrize("retry_fails", [False, True])
async def test_history_cooldown_replays_missed_recorder_day_after_midnight(
    async_setup_recorder_instance: Callable[[HomeAssistant], Awaitable[Recorder]],
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    retry_fails: bool,
) -> None:
    """Recover a throttled day after reload without replacing yesterday's values."""
    recorder = await async_setup_recorder_instance(hass)
    freezer.move_to("2026-07-19T21:30:00Z")
    entry = _entry(hass)
    api = _api()
    _enable(hass, entry)
    days: list[str] = []
    first = datetime(2026, 7, 19, 2, tzinfo=UTC)
    missed = PeriodUsageAndCosts(
        "missed", None, _category(_reading(first, 1, 0.1)), None
    )
    latest = PeriodUsageAndCosts(
        "latest", None, _category(_reading(first + timedelta(days=1), 2, 0.2)), None
    )

    def usage(site: str, period: str) -> PeriodUsageAndCosts | None:
        """Have the optional backfill initiate a cooldown across midnight."""
        assert site == "test-site"
        if len(period) in (4, 7):
            if days == ["2026-07-18"]:
                raise RateLimitException("PeriodUsageAndCosts", retry_after=26 * 3600)
            return None
        if retry_fails and period == "2026-07-19" and period not in days:
            days.append(period)
            raise TimeoutError
        days.append(period)
        if period == "2026-07-18":
            prior = _reading(first - timedelta(days=1), 0, 0)
            return PeriodUsageAndCosts("prior", None, _category(prior), None)
        return {"2026-07-19": missed, "2026-07-20": latest}.get(period)

    api.period_usage_and_costs.side_effect = usage
    await _start(hass, entry, api)
    assert len(_requests(api)) == 1
    stats = entry.runtime_data.statistics_coordinator
    freezer.tick(timedelta(hours=1))
    await stats.async_refresh()
    assert not stats.last_update_success
    assert days == ["2026-07-18"]
    assert await hass.config_entries.async_unload(entry.entry_id)
    freezer.move_to("2026-07-20T23:45:00Z")
    await _start(hass, entry, api)
    assert days == ["2026-07-18", "2026-07-20", "2026-07-19"]
    current = entry.runtime_data.statistics_coordinator
    assert current.last_update_success
    assert current.data[DATA_USAGE] is latest
    if retry_fails:
        freezer.tick(timedelta(minutes=5))
        await current.async_refresh()
        assert days[-2:] == ["2026-07-20", "2026-07-19"]
    freezer.tick(timedelta(minutes=5))
    await current.async_refresh()
    assert days[-1] == "2026-07-20"
    assert days.count("2026-07-19") == 1 + int(retry_fails)
    assert current.data[DATA_USAGE] is latest
    metadata, rows = await _history(hass, recorder)
    key = next(key for key in metadata if "electricity_usage" in key)
    assert [row["state"] for row in rows[key]] == pytest.approx([1, 2])
    assert [row["sum"] for row in rows[key]] == pytest.approx([1, 3])


@pytest.mark.usefixtures("recorder_db_url")
async def test_long_history_limit_recovers_unpolled_dates_after_restart(
    async_setup_recorder_instance: Callable[[HomeAssistant], Awaitable[Recorder]],
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Recover each missed local day even when HA never polled during the limit."""
    recorder = await async_setup_recorder_instance(hass)
    freezer.move_to("2026-07-19T21:30:00Z")
    entry = _entry(hass)
    api = _api()
    _enable(hass, entry)
    days: list[str] = []

    def usage(site: str, period: str) -> PeriodUsageAndCosts | None:
        """Block the annual request across three local midnights."""
        assert site == "test-site"
        if len(period) != 10:
            if len(days) == 1:
                raise RateLimitException("PeriodUsageAndCosts", retry_after=50 * 3600)
            return None
        days.append(period)
        start = datetime.fromisoformat(f"{period}T02:00:00+00:00")
        interval = _reading(start, start.day - 18, 0.1)
        return PeriodUsageAndCosts("daily", None, _category(interval), None)

    api.period_usage_and_costs.side_effect = usage
    await _start(hass, entry, api)
    assert days == ["2026-07-18"]
    assert await hass.config_entries.async_unload(entry.entry_id)
    # Discard process-local import state without deleting private HA storage.
    hass.data.pop(f"{DOMAIN}_usage_import_state", None)
    freezer.move_to("2026-07-21T23:45:00Z")
    await _start(hass, entry, api)
    assert days == ["2026-07-18", "2026-07-21", "2026-07-19"]
    stats = entry.runtime_data.statistics_coordinator
    await stats.async_refresh()
    assert days[-2:] == ["2026-07-21", "2026-07-20"]
    await stats.async_refresh()
    assert days.count("2026-07-19") == days.count("2026-07-20") == 1
    metadata, rows = await _history(hass, recorder)
    key = next(key for key in metadata if "electricity_usage" in key)
    assert [row["state"] for row in rows[key]] == pytest.approx([1, 2, 3])
    assert [row["sum"] for row in rows[key]] == pytest.approx([1, 3, 6])


@pytest.mark.usefixtures("recorder_db_url")
async def test_ordinary_daily_limit_does_not_trigger_optional_replay(
    async_setup_recorder_instance: Callable[[HomeAssistant], Awaitable[Recorder]],
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A normal daily-only site must never start the history recovery loop."""
    await async_setup_recorder_instance(hass)
    freezer.move_to("2026-07-19T21:30:00Z")
    entry = _entry(hass)
    api = _api()
    await _setup(hass, entry, api)
    stats = entry.runtime_data.statistics_coordinator
    with patch.object(asyncio.get_running_loop(), "time", freezegun_api.real_monotonic):
        freezer.move_to("2026-07-19T23:30:00Z")
        api.period_usage_and_costs.side_effect = RateLimitException(
            "PeriodUsageAndCosts", retry_after=3600
        )
        await stats.async_refresh()
        assert not stats.last_update_success
        freezer.move_to("2026-07-20T23:45:00Z")
        api.period_usage_and_costs.reset_mock(side_effect=True)
        latest = _reading(datetime(2026, 7, 20, 2, tzinfo=UTC), 2, 0.2)
        result = PeriodUsageAndCosts("latest", None, _category(latest), None)
        api.period_usage_and_costs.return_value = result
        await stats.async_refresh()
    assert stats.last_update_success
    assert stats.data[DATA_USAGE] is result
    api.period_usage_and_costs.assert_awaited_once_with("test-site", "2026-07-20")


@pytest.mark.usefixtures("recorder_db_url")
@pytest.mark.parametrize("recovered", [True, False])
async def test_deferred_auth_failure_saves_daily_progress(
    async_setup_recorder_instance: Callable[[HomeAssistant], Awaitable[Recorder]],
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    recovered: bool,
) -> None:
    """Checkpoint yesterday even when a deferred date requires a new session."""
    recorder = await async_setup_recorder_instance(hass)
    now = datetime(2026, 7, 21, 12, tzinfo=UTC)
    freezer.move_to(now)
    entry = _entry(hass)
    api = _api()
    await _setup(hass, entry, api)
    stats = entry.runtime_data.statistics_coordinator
    pending = await async_deferred_usage_days(hass, entry, "test-site")
    yesterday = now - timedelta(days=1)
    missed = now - timedelta(days=3)
    other = now - timedelta(days=2)
    pending.update({day.date(): day for day in (missed, other, yesterday)})
    await async_save_usage_days(hass, entry)
    daily = PeriodUsageAndCosts(
        "daily", None, _category(_reading(yesterday, 2, 0.2)), None
    )
    api.period_usage_and_costs.side_effect = [daily, AuthException("expired")]
    api.renew_token.return_value = Authentication("new-access", "new-refresh", None)
    daily_date = yesterday.date()
    if recovered:
        result = await stats._async_fetch_and_record_usage(daily_date, now)
        assert result is daily
        assert pending[missed.date()] == now
        assert pending[other.date()] < pending[missed.date()]
    else:
        api.renew_token.side_effect = AuthException("expired")
        with pytest.raises(ConfigEntryAuthFailed):
            await stats._async_fetch_and_record_usage(daily_date, now)
    assert set(pending) == {missed.date(), other.date()}
    api.renew_token.assert_awaited_once()
    metadata, rows = await _history(hass, recorder)
    key = next(name for name in metadata if "electricity_usage" in name)
    assert [row["sum"] for row in rows[key]] == pytest.approx([2])
    state = hass.data[f"{DOMAIN}_usage_import_state"][entry.entry_id]
    saved = await state.store.async_load()
    assert saved is not None
    assert next(iter(saved.values())) == {
        day.isoformat(): retry.isoformat() for day, retry in pending.items()
    }


@pytest.mark.usefixtures("recorder_db_url")
async def test_replay_limit_persists_only_scoped_dates_until_removal(
    async_setup_recorder_instance: Callable[[HomeAssistant], Awaitable[Recorder]],
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Preserve another interrupted day without losing the successful daily result."""
    await async_setup_recorder_instance(hass)
    now = datetime(2026, 7, 21, 12, tzinfo=UTC)
    freezer.move_to(now)
    entry = _entry(hass)
    api = _api()
    await _setup(hass, entry, api)
    stats = entry.runtime_data.statistics_coordinator
    missed = date(2026, 7, 19)
    pending = await async_deferred_usage_days(hass, entry, "test-site")
    pending[missed] = now
    latest = _reading(now - timedelta(days=1), 2, 0.2)
    result = PeriodUsageAndCosts("daily", None, _category(latest), None)
    api.period_usage_and_costs.side_effect = [
        result,
        RateLimitException("PeriodUsageAndCosts", retry_after=36 * 3600),
    ]
    await stats.async_refresh()
    assert stats.last_update_success
    assert stats.data[DATA_USAGE] is result
    assert set(pending) == {missed, date(2026, 7, 21), date(2026, 7, 22)}
    assert set(pending.values()) == {now + timedelta(hours=36)}
    assert not await async_deferred_usage_days(hass, entry, "other-site")
    state = hass.data[f"{DOMAIN}_usage_import_state"][entry.entry_id]
    saved = await state.store.async_load()
    assert saved is not None
    assert len(saved) == 1
    assert "test-site" not in str(saved)
    assert next(iter(saved.values())) == {
        day.isoformat(): retry.isoformat() for day, retry in pending.items()
    }
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert await state.store.async_load() is None


@pytest.mark.usefixtures("recorder_db_url")
async def test_replaced_replay_leaves_recorder_and_retry_date_untouched(
    async_setup_recorder_instance: Callable[[HomeAssistant], Awaitable[Recorder]],
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Replace the coordinator during the last Recorder read before submission."""
    recorder = await async_setup_recorder_instance(hass)
    now = datetime(2026, 7, 21, 12, tzinfo=UTC)
    freezer.move_to(now)
    entry = _entry(hass)
    api = _api()
    await _setup(hass, entry, api)
    owner = entry.runtime_data
    stats = owner.statistics_coordinator
    missed = now - timedelta(days=2)
    pending = await async_deferred_usage_days(hass, entry, "test-site")
    pending[missed.date()] = missed
    api.period_usage_and_costs.side_effect = None
    api.period_usage_and_costs.return_value = PeriodUsageAndCosts(
        "deferred", None, _category(_reading(missed, 2, 0.1)), None
    )
    run_job = recorder.async_add_executor_job

    async def replace_owner(job: Callable[..., Any], *args: Any) -> Any:
        """Let the read complete, then publish the successor before returning."""
        result = await run_job(job, *args)
        if len(args) > 1 and "electricity_cost" in str(args[1]):
            entry.runtime_data = replace(owner, statistics_coordinator=AsyncMock())
        return result

    try:
        with patch.object(recorder, "async_add_executor_job", replace_owner):
            await stats._async_recover_deferred_usage(
                pending, "test-site", date(2026, 7, 20), now
            )
        assert entry.runtime_data is not owner
        metadata, _ = await _history(hass, recorder)
        assert (metadata, pending) == ({}, {missed.date(): missed})
    finally:
        entry.runtime_data = owner


@pytest.mark.parametrize("selected", ["2025", "2024", "2025-03"])
async def test_history_reuses_only_the_matching_annual_insight(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, selected: str
) -> None:
    """An existing annual result costs no extra call and selection remains intact."""
    freezer.move_to(_START)
    api = _api()
    api.invoices.return_value = Invoices([_invoice(2025, i) for i in range(1, 13)])
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry, options={CONF_INSIGHT_PERIOD: selected}
    )
    ids = _enable(hass, entry)
    coordinator = await _start(hass, entry, api)
    stats = entry.runtime_data.statistics_coordinator
    expected = [("test-site", selected)]
    if selected != "2025":
        expected.append(("test-site", "2025"))
    assert _requests(api) == expected
    assert float(_state(hass, ids["weight"]).state) == pytest.approx(100 * 28 / 365)
    assert stats.data[DATA_INSIGHT_PERIOD] == stats.insight_period == selected
    original = stats.data[DATA_INSIGHT_USAGE]
    assert isinstance(original, PeriodUsageAndCosts)
    # Advance only wall time so the scheduled Insight poll cannot add its own call.
    with patch.object(asyncio.get_running_loop(), "time", freezegun_api.real_monotonic):
        freezer.tick(timedelta(hours=1))
        await coordinator.async_refresh()
    assert _requests(api) == expected
    assert stats.data[DATA_INSIGHT_USAGE] is original


async def test_initial_year_waits_for_billing_snapshot(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Never mark a pre-correction year as verified against later invoices."""
    freezer.move_to(_START)
    api = _api()
    entry = _entry(hass)
    hass.config_entries.async_update_entry(entry, options={CONF_INSIGHT_PERIOD: "2025"})
    ids = _enable(hass, entry)
    records = [_invoice(2025, month) for month in range(1, 13)]
    records[0] = replace(records[0], TotalAmount=700)
    invoices = Invoices(records)
    daily = asyncio.Event()
    snapshots: list[bool] = []

    async def delayed_invoices(site: str) -> Invoices:
        """Hold the correction until the independent daily poll has started."""
        assert site == "test-site"
        async with asyncio.timeout(3):
            await daily.wait()
        return invoices

    def usage(site: str, period: str) -> PeriodUsageAndCosts | None:
        """Return the old January volume if billing has not caught up yet."""
        if period == "2026-02-14":
            asyncio.get_running_loop().call_soon(daily.set)
            return None
        assert site == "test-site"
        assert period == "2025"
        published = entry.runtime_data.invoice_coordinator.data.get(DATA_INVOICES)
        snapshots.append(published is invoices)
        year = annual_usage(2025)
        if published is invoices:
            return year
        assert year.electricity is not None
        rows = list(year.electricity.items)
        rows[-1] = replace(rows[-1], usage=62)
        older = replace(year.electricity, items=rows, usage_total=396)
        return replace(year, electricity=older)

    api.invoices.side_effect = delayed_invoices
    api.period_usage_and_costs.side_effect = usage
    with patch.object(asyncio.get_running_loop(), "time", freezegun_api.real_monotonic):
        try:
            await _start(hass, entry, api)
        finally:
            daily.set()
    assert snapshots == [True]
    assert _requests(api) == [("test-site", "2025")]
    assert float(_state(hass, ids["weight"]).state) == pytest.approx(100 * 28 / 365)


async def test_year_without_initial_invoices_is_display_only(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Keep Insight available while excluding an annual result without provenance."""
    freezer.move_to(_START)
    api = _api()
    entry = _entry(hass)
    hass.config_entries.async_update_entry(entry, options={CONF_INSIGHT_PERIOD: "2025"})
    ids = _enable(hass, entry)
    records = Invoices([_invoice(2025, month) for month in range(1, 13)])
    api.invoices.side_effect = [RequestException("Invoices unavailable"), records]
    coordinator = await _start(hass, entry, api)
    stats = entry.runtime_data.statistics_coordinator
    assert stats.last_update_success
    assert stats.insight_year is None
    assert isinstance(stats.data[DATA_INSIGHT_USAGE], PeriodUsageAndCosts)
    assert _state(hass, ids["weight"]).state == STATE_UNAVAILABLE
    await entry.runtime_data.invoice_coordinator.async_refresh()
    await coordinator.async_refresh()
    assert _requests(api) == [("test-site", "2025")] * 2
    assert float(_state(hass, ids["weight"]).state) == pytest.approx(100 * 28 / 365)


@pytest.mark.parametrize("start", [date(2025, 7, 15), date(2026, 1, 15)])
async def test_usage_history_across_contract_renewals(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, start: date
) -> None:
    """Keep earlier years and the renewal month through reload and renewal."""
    freezer.move_to(_START)
    api = _api()
    site = api.UserSites.return_value.deliverySites[1]
    site.deliveryStartDate = start
    records = [_invoice(y, m) for y in range(2023, 2026) for m in range(1, 13)]
    renewal = _invoice(start.year, start.month)
    api.invoices.return_value = Invoices(
        [*records, _invoice(2026, 1), replace(renewal, id="second-bill")]
    )
    entry = _entry(hass)
    ids = _enable(hass, entry)
    coordinator = await _start(hass, entry, api)
    for _ in range(3):
        freezer.tick(timedelta(hours=1))
        await coordinator.async_refresh()
    requests = _requests(api)
    assert sorted(requests) == [
        ("test-site", key) for key in ("2023", "2024", "2025", "2026-01")
    ]
    weight = 100 * (28 / 365 * 2 + 29 / 366) / 3
    assert float(_state(hass, ids["weight"]).state) == pytest.approx(weight)
    assert await hass.config_entries.async_unload(entry.entry_id)
    site.deliveryStartDate = date(2026, 2, 1)
    await _start(hass, entry, api)
    assert _requests(api) == requests
    attributes = _state(hass, ids["current_month"]).attributes
    assert attributes["reference_years"] == [2023, 2024, 2025]
    assert attributes["year_count"] == 3
    assert attributes["monthly_weights"]["02"] == pytest.approx(weight)
    assert attributes["through"] == "2026-01-31"
    assert attributes["actual"] == pytest.approx(31)


async def test_three_years_three_requests_and_one_corrected_invoice(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Fill all closed years once and replace only a corrected January."""
    freezer.move_to(_START)
    api = _api()
    records = [_invoice(y, m) for y in range(2023, 2026) for m in range(1, 13)]
    api.invoices.return_value = Invoices(records)
    entry = _entry(hass)
    ids = _enable(hass, entry)
    coordinator = await _start(hass, entry, api)
    for _ in range(2):
        freezer.tick(timedelta(hours=1))
        await coordinator.async_refresh()
    assert _requests(api) == [("test-site", str(year)) for year in (2025, 2024, 2023)]
    before = _state(hass, ids["weight"])
    assert before.attributes["reference_years"] == [2023, 2024, 2025]
    assert float(before.state) == pytest.approx(100 * (28 / 365 * 2 + 29 / 366) / 3)
    records[0] = replace(records[0], TotalAmount=999)
    api.period_usage_and_costs.side_effect = None
    api.period_usage_and_costs.return_value = monthly_usage(date(2023, 1, 1), 2)
    freezer.tick(timedelta(hours=1))
    await coordinator.async_refresh()
    assert _requests(api)[-1] == ("test-site", "2023-01")
    assert len(_requests(api)) == 4
    after = _state(hass, ids["weight"])
    assert float(after.state) == pytest.approx(
        100 * (28 / 396 + 29 / 366 + 28 / 365) / 3
    )


async def test_single_gap_in_two_streams_needs_only_one_month(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """An incomplete year survives restart and both streams share the targeted call."""
    freezer.move_to(_START)
    api = _api(("ELECTRICITY", "GAS"))
    api.invoices.return_value = Invoices([_invoice(2025, i) for i in range(1, 13)])
    entry = _entry(hass)
    ids = _enable(hass, entry)
    gas = er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_usage_profile_gas_weight",
        config_entry=entry,
        suggested_object_id="gas_weight",
    )
    year = annual_usage(2025, daily=True)
    assert year.electricity
    rows = [item for item in year.electricity.items if item.date != "2025-07-14"]
    partial = replace(year.electricity, items=rows)

    def usage(site: str, period: str) -> PeriodUsageAndCosts | None:
        """Leave one day missing in July, then supply a complete July."""
        if period == "2025":
            return replace(year, electricity=partial, gas=partial)
        if period == "2025-07":
            full = monthly_usage(date(2025, 7, 1))
            return replace(full, gas=full.electricity)
        return None

    api.period_usage_and_costs.side_effect = usage
    await _start(hass, entry, api)
    assert _requests(api) == [("test-site", "2025")]
    assert _state(hass, ids["weight"]).state == STATE_UNAVAILABLE
    assert _state(hass, gas.entity_id).state == STATE_UNAVAILABLE
    assert await hass.config_entries.async_unload(entry.entry_id)
    freezer.tick(timedelta(hours=1))
    coordinator = await _start(hass, entry, api)
    for entity_id in (ids["weight"], gas.entity_id):
        assert float(_state(hass, entity_id).state) == pytest.approx(100 * 28 / 365)
    freezer.tick(timedelta(days=1))
    await coordinator.async_refresh()
    assert _requests(api) == [("test-site", "2025"), ("test-site", "2025-07")]


@pytest.mark.parametrize("failure", [TimeoutError, RequestException])
async def test_year_failure_waits_before_retrying_the_year(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    failure: type[Exception],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Do not fan out a failed annual request or leak the provider message."""
    freezer.move_to(_START)
    api = _api()
    api.invoices.return_value = Invoices([_invoice(2025, i) for i in range(1, 13)])
    entry = _entry(hass)
    ids = _enable(hass, entry)

    def usage(site: str, period: str) -> None:
        """Fail only annual history and allow normal daily usage to complete."""
        if len(period) == 4:
            raise failure("private-yearly-message")

    api.period_usage_and_costs.side_effect = usage
    coordinator = await _start(hass, entry, api)
    freezer.tick(timedelta(hours=1))
    await coordinator.async_refresh()
    assert _requests(api) == [("test-site", "2025")]
    assert "private-yearly-message" not in caplog.text
    assert _state(hass, ids["weight"]).state == STATE_UNAVAILABLE
    assert entry.runtime_data.statistics_coordinator.last_update_success
    freezer.tick(timedelta(days=1))
    api.period_usage_and_costs.side_effect = _api().period_usage_and_costs.side_effect
    await coordinator.async_refresh()
    assert _requests(api) == [("test-site", "2025")] * 2
    assert _state(hass, ids["weight"]).attributes["reference_years"] == [2025]


@pytest.mark.parametrize("selected", [False, True])
async def test_current_year_uses_only_closed_billed_months(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    selected: bool,
) -> None:
    """Ignore future and open months even if a response includes a whole year."""
    freezer.move_to("2026-03-15T10:00:00Z")
    api = _api()
    api.invoices.return_value = Invoices([_invoice(2026, i) for i in range(1, 13)])
    entry = _entry(hass)
    if selected:
        hass.config_entries.async_update_entry(
            entry, options={CONF_INSIGHT_PERIOD: "2026"}
        )
    ids = _enable(hass, entry)
    coordinator = await _start(hass, entry, api)
    assert _requests(api) == [("test-site", "2026")]
    assert _state(hass, ids["weight"]).state == STATE_UNAVAILABLE
    saved = await usage_history_store(hass, entry.entry_id).async_load()
    assert saved is not None
    assert isinstance(saved["months"], dict)
    assert set(saved["months"]) == {"2026-01-01", "2026-02-01"}
    # Isolate the history request from the regular selected-period refresh.
    with patch.object(asyncio.get_running_loop(), "time", freezegun_api.real_monotonic):
        freezer.move_to("2026-04-01T10:00:00Z")
        await coordinator.async_refresh()
    assert _requests(api) == [("test-site", "2026"), ("test-site", "2026-03")]


async def test_changed_invoice_during_annual_fetch_retries_only_that_month(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Keep eleven unaffected months when a bill changes before the year returns."""
    freezer.move_to(_START)
    api = _api()
    records = [_invoice(2025, i) for i in range(1, 13)]
    api.invoices.return_value = Invoices(records)
    entry = _entry(hass)
    ids = _enable(hass, entry)

    def usage(site: str, period: str) -> PeriodUsageAndCosts | None:
        """Correct March while the old annual response is in flight."""
        if period == "2025":
            records[2] = replace(records[2], TotalAmount=700)
            return annual_usage(2025)
        if period == "2025-03":
            return monthly_usage(date(2025, 3, 1), 2)
        return None

    api.period_usage_and_costs.side_effect = usage
    coordinator = await _start(hass, entry, api)
    saved = await usage_history_store(hass, entry.entry_id).async_load()
    assert saved is not None
    assert isinstance(saved["months"], dict)
    assert len(saved["months"]) == 11
    assert "2025-03-01" not in saved["months"]
    assert _state(hass, ids["weight"]).state == STATE_UNAVAILABLE
    freezer.tick(timedelta(hours=1))
    await coordinator.async_refresh()
    assert _requests(api) == [("test-site", "2025"), ("test-site", "2025-03")]
    assert float(_state(hass, ids["weight"]).state) == pytest.approx(100 * 28 / 396)


async def test_shared_annual_fetch_survives_one_cancelled_consumer(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Share one in-flight SDK call and release it after the last consumer exits."""
    freezer.move_to(_START)
    api = _api()
    entry = _entry(hass)
    await _setup(hass, entry, api)
    stats = entry.runtime_data.statistics_coordinator
    release = asyncio.Event()
    started = asyncio.Event()
    year = annual_usage(2025)

    async def hold(site: str, period: str) -> PeriodUsageAndCosts:
        """Wait for the other consumer to join with a bounded lifetime."""
        started.set()
        async with asyncio.timeout(5):
            await release.wait()
        return year

    api.period_usage_and_costs.side_effect = hold
    with patch.object(asyncio.get_running_loop(), "time", freezegun_api.real_monotonic):
        first = hass.async_create_task(
            stats.async_fetch_usage_year("2025"), eager_start=True
        )
        other = hass.async_create_task(
            stats._async_fetch_optional_insight_usage("2025"), eager_start=True
        )
        try:
            async with asyncio.timeout(3):
                await started.wait()
                first.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first
                release.set()
                result = await other
                assert isinstance(result, AnnualUsage)
                assert result.usage is year
        finally:
            release.set()
            for task in (first, other):
                task.cancel()
            await asyncio.gather(first, other, return_exceptions=True)
    assert _requests(api) == [("test-site", "2025")]
    assert (await stats.async_fetch_usage_year("2025")).usage is year
    assert _requests(api) == [("test-site", "2025")] * 2


async def test_newly_enabled_gas_reuses_calendar_year_batch(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Load gas in one request even when electricity is already fully cached."""
    freezer.move_to(_START)
    api = _api(("ELECTRICITY", "GAS"))
    api.invoices.return_value = Invoices([_invoice(2025, i) for i in range(1, 13)])
    entry = _entry(hass)
    ids = _enable(hass, entry)
    await _start(hass, entry, api)
    original = _state(hass, ids["weight"])
    registry = er.async_get(hass)
    gas = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_usage_profile_gas_weight"
    )
    assert gas is not None
    freezer.tick(timedelta(hours=1))

    def usage(site: str, period: str) -> PeriodUsageAndCosts | None:
        """Return only the newly requested gas stream in cubic metres."""
        if period != "2025":
            return None
        year = annual_usage(2025)
        source = year.electricity
        assert source is not None
        rows = [replace(item, unit="m3") for item in source.items]
        gas_data = replace(source, unit="m3", items=rows)
        return replace(year, gas=gas_data, electricity=None)

    api.period_usage_and_costs.side_effect = usage
    with patch("custom_components.frank_energie.FrankEnergie", return_value=api):
        registry.async_update_entity(gas, disabled_by=None)
        await hass.async_block_till_done()
        freezer.tick(timedelta(seconds=RELOAD_AFTER_UPDATE_DELAY + 1))
        async_fire_time_changed(hass, datetime.now(UTC))
        await hass.async_block_till_done(wait_background_tasks=True)
    assert _requests(api) == [("test-site", "2025")] * 2
    assert float(_state(hass, gas).state) == pytest.approx(100 * 28 / 365)
    restored = _state(hass, ids["weight"])
    assert restored.state == original.state
    assert restored.attributes["last_verified"] == original.attributes["last_verified"]


async def test_reloaded_entry_shares_history_store_until_removal(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Serialize writes across reloads while isolating unrelated entries."""
    freezer.move_to(_START)
    api = _api()
    entry = _entry(hass)
    _enable(hass, entry)
    original = await _start(hass, entry, api)
    store = usage_history_store(hass, entry.entry_id)
    assert original._store is store
    assert store is not usage_history_store(hass, "different-entry")
    assert await hass.config_entries.async_unload(entry.entry_id)
    replacement = await _start(hass, entry, api)
    assert replacement is not original
    assert replacement._store is store
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert await store.async_load() is None
    assert usage_history_store(hass, entry.entry_id) is not store


async def test_late_gas_repair_keeps_original_electricity_deadline(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """An unrelated gas repair at day 29.5 must not delay the day 30 recheck."""
    freezer.move_to(_START)
    api = _api(("ELECTRICITY", "GAS"))
    api.invoices.return_value = Invoices([_invoice(2025, 1)])
    entry = _entry(hass)
    _enable(hass, entry)
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_usage_profile_gas_weight",
        config_entry=entry,
        suggested_object_id="gas_weight",
    )
    coordinator = await _start(hass, entry, api)
    first = monthly_usage(date(2025, 1, 1))
    api.period_usage_and_costs.side_effect = None
    api.period_usage_and_costs.return_value = replace(
        first, gas=first.electricity, electricity=None
    )
    with patch.object(asyncio.get_running_loop(), "time", freezegun_api.real_monotonic):
        freezer.move_to(_START + timedelta(days=29, hours=12))
        await coordinator.async_refresh()
        assert _requests(api) == [("test-site", "2025-01")] * 2
        freezer.move_to(_START + timedelta(days=30))
        await coordinator.async_refresh()
        assert _requests(api) == [("test-site", "2025-01")] * 3
        freezer.tick(timedelta(hours=1))
        await coordinator.async_refresh()
        assert _requests(api) == [("test-site", "2025-01")] * 3
        freezer.move_to(_START + timedelta(days=31))
        await coordinator.async_refresh()
        assert _requests(api) == [("test-site", "2025-01")] * 4


async def test_late_history_join_drops_pre_correction_annual_month(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A late joiner must use the original invoice versions of an in-flight call."""
    freezer.move_to(_START)
    api = _api()
    records = [_invoice(2025, i) for i in range(1, 13)]
    entry = _entry(hass)
    _enable(hass, entry)
    # Start without a candidate, then make the full calendar year available.
    api.invoices.return_value = Invoices([])
    coordinator = await _start(hass, entry, api)
    source = entry.runtime_data.invoice_coordinator
    source.async_set_updated_data({**source.data, DATA_INVOICES: Invoices(records)})
    stats = entry.runtime_data.statistics_coordinator
    release = asyncio.Event()
    started = asyncio.Event()

    async def hold(site: str, period: str) -> PeriodUsageAndCosts:
        """Return the requested year only when the second consumer is waiting."""
        started.set()
        async with asyncio.timeout(5):
            await release.wait()
        return annual_usage(2025)

    api.period_usage_and_costs.side_effect = hold
    with patch.object(asyncio.get_running_loop(), "time", freezegun_api.real_monotonic):
        initial = hass.async_create_task(
            stats._async_fetch_optional_insight_usage("2025"), eager_start=True
        )
        tasks: list[asyncio.Task[Any]] = [initial]
        try:
            async with asyncio.timeout(3):
                await started.wait()
                records[2] = replace(records[2], TotalAmount=700)
                tasks.append(
                    hass.async_create_task(
                        coordinator.async_refresh(), eager_start=True
                    )
                )
                release.set()
                await asyncio.gather(*tasks)
        finally:
            release.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert _requests(api) == [("test-site", "2025")]
        saved = await usage_history_store(hass, entry.entry_id).async_load()
        assert saved is not None
        assert isinstance(saved["months"], dict)
        assert "2025-03-01" not in saved["months"]
        assert len(saved["months"]) == 11
        freezer.tick(timedelta(hours=1))
        api.period_usage_and_costs.side_effect = (
            _api().period_usage_and_costs.side_effect
        )
        await coordinator.async_refresh()
        assert _requests(api)[-1] == ("test-site", "2025-03")


@pytest.mark.usefixtures("recorder_db_url")
@pytest.mark.parametrize("failure", ["empty", "write", "partial"])
async def test_daily_failure_before_midnight_reserves_yesterday(
    async_setup_recorder_instance: Callable[[HomeAssistant], Awaitable[Recorder]],
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    failure: str,
) -> None:
    """Reserve yesterday when daily recording failed before a history cooldown."""
    recorder = await async_setup_recorder_instance(hass)
    now = datetime(2026, 7, 19, 21, 30, tzinfo=UTC)
    freezer.move_to(now)
    entry = _entry(hass)
    api = _api(("ELECTRICITY", "GAS") if failure == "partial" else ("ELECTRICITY",))
    await _setup(hass, entry, api)
    stats = entry.runtime_data.statistics_coordinator
    yesterday = now - timedelta(days=1, minutes=30)
    reading = _category(_reading(yesterday, 1, 0.1))
    api.period_usage_and_costs.side_effect = None
    api.period_usage_and_costs.return_value = (
        None
        if failure == "empty"
        else PeriodUsageAndCosts("daily", None, reading, None)
    )
    with (
        patch.object(recorder, "async_add_executor_job", side_effect=TimeoutError)
        if failure == "write"
        else nullcontext()
    ):
        await stats._async_fetch_and_record_usage(yesterday.date(), now)
    await stats.async_note_usage_cooldown(
        "test-site", RateLimitException("PeriodUsageAndCosts", retry_after=3600)
    )
    pending = await async_deferred_usage_days(hass, entry, "test-site")
    assert set(pending) == {yesterday.date(), now.date()}


@pytest.mark.usefixtures("recorder_db_url")
@pytest.mark.parametrize("missing", ["gas", "electricity"])
async def test_recover_partial_day_without_double_counting(
    async_setup_recorder_instance: Callable[[HomeAssistant], Awaitable[Recorder]],
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    missing: str,
) -> None:
    """Queue available readings immediately and retry until both streams arrive."""
    recorder = await async_setup_recorder_instance(hass)
    now = datetime(2026, 7, 21, 12, tzinfo=UTC)
    freezer.move_to(now)
    entry = _entry(hass)
    api = _api(("ELECTRICITY", "GAS"))
    await _setup(hass, entry, api)
    stats = entry.runtime_data.statistics_coordinator
    missed = now - timedelta(days=2)
    pending = {missed.date(): now}
    gas = _category(_reading(missed, 3, 0.3, unit="m3"))
    power = _category(_reading(missed, 2, 0.2))
    api.period_usage_and_costs.side_effect = [
        PeriodUsageAndCosts(
            "partial",
            None if missing == "gas" else gas,
            None if missing == "electricity" else power,
            None,
        ),
        PeriodUsageAndCosts("complete", gas, power, None),
    ]
    await stats._async_recover_deferred_usage(pending, "test-site", now.date(), now)
    assert pending == {missed.date(): now + timedelta(days=1)}
    metadata, _ = await _history(hass, recorder)
    assert len(metadata) == 2
    retry = now + timedelta(days=1)
    await stats._async_recover_deferred_usage(pending, "test-site", retry.date(), retry)
    assert not pending
    metadata, rows = await _history(hass, recorder)
    for name, value in (
        ("gas_usage", 3),
        ("electricity_usage", 2),
        ("gas_cost", 0.3),
        ("electricity_cost", 0.2),
    ):
        key = next(key for key in metadata if name in key)
        assert [row["sum"] for row in rows[key]] == pytest.approx([value])


async def test_retry_unsaved_dates_after_storage_recovers(hass: HomeAssistant) -> None:
    """Merge unread reservations and retry failed writes without further changes."""
    entry = _entry(hass)
    key = f"{DOMAIN}_usage_import_state"
    now = datetime(2026, 7, 21, 12, tzinfo=UTC)
    pending = await async_deferred_usage_days(hass, entry, "test-site")
    pending[date(2026, 7, 18)] = now
    await async_save_usage_days(hass, entry)
    hass.data.pop(key)
    with patch.object(Store, "async_load", side_effect=OSError):
        retained = await async_deferred_usage_days(hass, entry, "test-site")
        retained[date(2026, 7, 19)] = now
        await async_save_usage_days(hass, entry)
    with patch.object(Store, "async_save", side_effect=OSError):
        merged = await async_deferred_usage_days(hass, entry, "test-site")
        assert set(merged) == {date(2026, 7, 18), date(2026, 7, 19)}
    await async_deferred_usage_days(hass, entry, "test-site")
    hass.data.pop(key)
    assert await async_deferred_usage_days(hass, entry, "test-site") == merged


@pytest.mark.parametrize("delayed_load", [False, True])
async def test_retry_unconfirmed_recovery_write(
    hass: HomeAssistant, delayed_load: bool
) -> None:
    """Retry a write error swallowed by Core on either queue flush path."""
    entry = _entry(hass)
    key = f"{DOMAIN}_usage_import_state"
    first = date(2026, 7, 18)
    second = date(2026, 7, 19)
    deadline = datetime(2026, 7, 21, 12, tzinfo=UTC)
    pending = await async_deferred_usage_days(hass, entry, "test-site")
    pending[first] = deadline
    await async_save_usage_days(hass, entry)
    if delayed_load:
        hass.data.pop(key)
        with patch.object(Store, "async_load", side_effect=OSError):
            pending = await async_deferred_usage_days(hass, entry, "test-site")
            pending[second] = deadline
            await async_save_usage_days(hass, entry)
    else:
        pending[second] = deadline

    state = hass.data[key][entry.entry_id]
    with patch.object(Store, "_async_write_data", side_effect=WriteError("disk full")):
        if delayed_load:
            await async_deferred_usage_days(hass, entry, "test-site")
        else:
            await async_save_usage_days(hass, entry)
    assert state.dirty
    expected = {first: deadline, second: deadline}
    assert await async_deferred_usage_days(hass, entry, "test-site") == expected
    assert not state.dirty
    hass.data.pop(key)
    assert await async_deferred_usage_days(hass, entry, "test-site") == expected
