"""Exercise optional history retrieval and profile sensors through Home Assistant."""

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, State
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.icon import async_get_icons
from python_frank_energie.exceptions import RateLimitException, RequestException
from python_frank_energie.models import Invoice, Invoices, PeriodUsageAndCosts
from pytest_homeassistant.common import MockConfigEntry

from custom_components.frank_energie import FrankEnergieEntryData
from custom_components.frank_energie.const import DATA_INVOICES, DATA_USAGE, DOMAIN
from custom_components.frank_energie.consumption_profile import AMSTERDAM
from custom_components.frank_energie.usage_history import (
    UsageHistoryCoordinator,
    usage_history_store,
)

from .test_consumption_profile import monthly_usage
from .test_contract_support import _api_for_contracts
from .test_usage_statistics import _entry, _setup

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
        """Return monthly readings independently of the selected Insight day."""
        if len(period) != 7:
            return None
        return monthly_usage(date.fromisoformat(f"{period}-01"))

    api.period_usage_and_costs.side_effect = usage
    return api


def _requests(api: AsyncMock) -> list[tuple[str, str]]:
    """Ignore regular daily usage traffic when checking the monthly call budget."""
    return [
        request.args
        for request in api.period_usage_and_costs.await_args_list
        if len(request.args[1]) == 7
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
    """Advance the clock by one normal interval for each remaining closed month."""
    for _ in range(12):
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
    assert _state(hass, entity_ids["weight"]).state == STATE_UNAVAILABLE
    await asyncio.gather(coordinator.async_refresh(), coordinator.async_refresh())
    assert _requests(api) == [("test-site", "2025-01")]
    await _fill(coordinator, freezer)
    assert _requests(api) == [
        ("test-site", f"2025-{month:02}") for month in range(1, 13)
    ] + [("test-site", "2026-01")]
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
    assert len(_requests(api)) == 13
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
    await _start(hass, entry, api)
    assert _state(hass, ids["weight"]).state == STATE_UNAVAILABLE
    assert _requests(api)[-1] == ("test-site", "2025-01")
    assert await hass.config_entries.async_unload(entry.entry_id)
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


async def test_history_cancellation_preserves_verified_cache(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Propagate task cancellation without saving an unfinished request."""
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
        assert (site, period) == ("test-site", "2025-02")
        started.set()
        async with asyncio.timeout(5):
            await asyncio.Event().wait()

    api.period_usage_and_costs.side_effect = hold_request
    async with asyncio.timeout(5):
        task = hass.async_create_task(coordinator.async_refresh())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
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
