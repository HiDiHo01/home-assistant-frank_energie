"""Exercise electricity-only, gas-only and dual-contract integration lifecycles."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from inspect import iscoroutinefunction
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch
from zoneinfo import ZoneInfo

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.update_coordinator import UpdateFailed
from python_frank_energie import FrankEnergie, models
from python_frank_energie.exceptions import RequestException
from python_frank_energie.models import (
    MarketPrices,
    MonthInsights,
    PriceData,
    SmartBatteries,
    SmartBattery,
    SmartBatterySessions,
    User,
    UserSites,
)
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.frank_energie.const import (
    CONF_INSIGHT_PERIOD,
    DATA_DELIVERY_SITE,
    DATA_ELECTRICITY,
    DATA_GAS,
    DATA_MONTH_INSIGHTS,
    DATA_MONTH_INSIGHTS_PERIOD,
    DOMAIN,
    SERVICE_NAME_GAS_PRICES,
    SERVICE_NAME_PRICES,
    TIMEZONE_AMSTERDAM,
)
from custom_components.frank_energie.battery_results import CONF_BATTERY_PERIOD
from custom_components.frank_energie.coordinator import (
    FrankEnergiePriceCoordinator,
    FrankEnergieSettingsCoordinator,
)
from custom_components.frank_energie.helpers import (
    async_sync_contract_entities,
    service_device_info,
)
from custom_components.frank_energie.sensor import SENSOR_TYPES, FrankEnergieSensor
from custom_components.frank_energie.smart_trading import TradingStatus

CONTRACT_CASES = [("ELECTRICITY",), ("GAS",), ("ELECTRICITY", "GAS")]
AMSTERDAM = ZoneInfo(TIMEZONE_AMSTERDAM)


def _market_prices(
    day: date, contracts: tuple[str, ...], resolution: int = 15
) -> MarketPrices:
    """Create real provider models with electricity and gas on independent grids."""
    start = datetime.combine(day, datetime.min.time(), AMSTERDAM).astimezone(UTC)
    end = datetime.combine(
        day + timedelta(days=1), datetime.min.time(), AMSTERDAM
    ).astimezone(UTC)

    def commodity(kind: str, minutes: int, total: float) -> PriceData:
        """Build a full local day only for a commodity present in this response."""
        interval = timedelta(minutes=minutes)
        count = int((end - start) / interval) if kind in contracts else 0
        return PriceData(
            [
                {
                    "from": (start + index * interval).isoformat(),
                    "till": (start + (index + 1) * interval).isoformat(),
                    "marketPrice": total,
                    "marketPriceTax": 0.0,
                    "sourcingMarkupPrice": 0.0,
                    "energyTaxPrice": 0.0,
                    "perUnit": "kwh" if kind == "ELECTRICITY" else "m3",
                }
                for index in range(count)
            ],
            energy_type=kind.lower(),
            resolution_minutes=minutes,
        )

    return MarketPrices(
        electricity=commodity("ELECTRICITY", resolution, 0.25),
        gas=commodity("GAS", 60, 1.2),
        energy_country="NL",
    )


def _trading_status(active: bool) -> TradingStatus:
    """Use the SDK model when installed and its typed fields on the older pin."""
    model = getattr(models, "UserSmartTradingStatus", SimpleNamespace)
    return model(
        is_activated=active,
        has_accepted_terms=active,
        is_app_onboarding_available=True,
        is_available_in_country=True,
        is_available_on_site=active,
        user_created_at=datetime(2026, 9, 2, 14, 5, 6, 123456, UTC) if active else None,
    )


def _api_for_contracts(contracts: tuple[str, ...], resolution: int) -> AsyncMock:
    """Mock external account endpoints while keeping HA and coordinators real."""
    api = AsyncMock(spec=FrankEnergie)
    for name in dir(FrankEnergie):
        if iscoroutinefunction(getattr(FrankEnergie, name, None)):
            setattr(api, name, AsyncMock(return_value=None))
    api.is_authenticated = True
    api.validate_authentication.return_value = True
    api.user.return_value = User.from_dict({"data": {"me": {"countryCode": "NL"}}})
    api.UserSites.return_value = UserSites.from_dict(
        {
            "data": {
                "userSites": [
                    {"reference": "other-site", "segments": ["ELECTRICITY", "GAS"]},
                    {"reference": "test-site", "segments": list(reversed(contracts))},
                ]
            }
        }
    )

    async def public_prices(start: date, **kwargs: object) -> MarketPrices:
        """Public prices include both commodities regardless of this site's contracts."""
        return _market_prices(start, ("ELECTRICITY", "GAS"), resolution)

    async def user_prices(
        site_reference: str, country: str, start: date, end: date
    ) -> MarketPrices:
        """Return only the selected site's commodities from the real fetch path."""
        return _market_prices(start, contracts, resolution)

    api.prices.side_effect = public_prices
    api.user_prices.side_effect = user_prices
    return api


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_monthly_costs_are_site_scoped(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Share one read across all Costs entities and isolate failures and rollover."""
    freezer.move_to("2026-12-31T22:58:00Z")
    registry = er.async_get(hass)
    gas_api = _api_for_contracts(("GAS",), 15)
    dual_api = _api_for_contracts(("ELECTRICITY", "GAS"), 15)

    async def setup(site: str, api: AsyncMock, fixed: float) -> MockConfigEntry:
        """Load a real entry without a Smart Feed-In enrollment or export estimate."""
        api.month_insights.return_value = MonthInsights.from_dict(
            {
                "data": {
                    "monthInsights": {
                        "_id": f"{site}|2026-12",
                        "expectedCostsFixed": fixed,
                        "expectedCostsFeedIn": -2.0,
                        "feedInDifference": {
                            "unit": "kWh",
                            "actualUsage": 0.0,
                            "expectedCosts": -1.0,
                        },
                    }
                }
            }
        )
        entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id=site,
            options={CONF_INSIGHT_PERIOD: "2026-12-29"},
            data={
                "site_reference": site,
                "access_token": "fixture",
                "token": "fixture-refresh",
            },
        )
        entry.add_to_hass(hass)
        with patch("custom_components.frank_energie.FrankEnergie", return_value=api):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done(wait_background_tasks=True)
        api.month_insights.assert_awaited_once_with(site, "2026-12")
        return entry

    def sensor_id(site: str, key: str) -> str:
        """Resolve an entity through its site-specific registry identity."""
        result = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{site}.month_insights_{key}"
        )
        assert result is not None
        return result

    gas = await setup("test-site", gas_api, 12.5)
    dual = await setup("other-site", dual_api, 9.0)
    try:
        gas_fixed = sensor_id("test-site", "fixed_expected_costs")
        fixed_id = sensor_id("other-site", "fixed_expected_costs")
        export = sensor_id("other-site", "feed_in_expected_costs")
        assert (
            registry.async_get_entity_id(
                "sensor", DOMAIN, "test-site.month_insights_feed_in_expected_costs"
            )
            is None
        )
        assert (
            registry.async_get(export).device_id
            == registry.async_get(fixed_id).device_id
        )
        assert float(hass.states.get(gas_fixed).state) == 12.5
        assert float(hass.states.get(fixed_id).state) == 9
        assert float(hass.states.get(export).state) == -2
        comparison = sensor_id("other-site", "feed_in_expected_costs_comparison")
        assert float(hass.states.get(comparison).state) == -1
        assert (
            float(
                hass.states.get(sensor_id("other-site", "feed_in_actual_usage")).state
            )
            == 0
        )
        assert (
            hass.states.get(sensor_id("other-site", "feed_in_actual_costs")).state
            == STATE_UNAVAILABLE
        )
        with patch(
            "custom_components.frank_energie.FrankEnergie", return_value=dual_api
        ):
            assert await hass.config_entries.async_reload(dual.entry_id)
            await hass.async_block_till_done(wait_background_tasks=True)
        assert sensor_id("other-site", "feed_in_expected_costs") == export
        assert dual_api.month_insights.await_count == 2
        previous = hass.states.get(export).attributes["source_updated_at"]
        dual_api.month_insights.side_effect = TimeoutError
        freezer.tick(timedelta(seconds=30))
        await dual.runtime_data.statistics_coordinator.async_refresh()
        retained = hass.states.get(export)
        assert retained.attributes["is_retained"] is True
        assert retained.attributes["source_updated_at"] == previous
        assert float(retained.state) == -2
        assert hass.states.get(gas_fixed).attributes["is_retained"] is False
        assert gas_api.month_insights.await_args_list == [call("test-site", "2026-12")]
        midnight = datetime(2026, 12, 31, 23, tzinfo=UTC)
        freezer.move_to(midnight)
        async_fire_time_changed(hass, midnight)
        await hass.async_block_till_done()
        assert hass.states.get(export).state == STATE_UNAVAILABLE
        assert hass.states.get(fixed_id).state == STATE_UNAVAILABLE
        assert hass.states.get(gas_fixed).state == STATE_UNAVAILABLE
        assert dual_api.month_insights.await_count == 3
        statistics = dual.runtime_data.statistics_coordinator
        assert statistics.data[DATA_MONTH_INSIGHTS] is None
        assert statistics.data[DATA_MONTH_INSIGHTS_PERIOD] is None
        assert statistics.insight_period == "2026-12-29"
        await statistics.async_refresh()
        dual_api.month_insights.assert_awaited_with("other-site", "2027-01")
        assert hass.states.get(export).state == STATE_UNAVAILABLE
        assert hass.states.get(fixed_id).state == STATE_UNAVAILABLE
        assert gas_api.month_insights.await_args_list == [call("test-site", "2026-12")]
        dual_api.month_insights.side_effect = None
        dual_api.month_insights.return_value = MonthInsights.from_dict(
            {
                "data": {
                    "monthInsights": {
                        "_id": "other-site|2027-01",
                        "expectedCostsFeedIn": -0.5,
                    }
                }
            }
        )
        await statistics.async_refresh()
        assert float(hass.states.get(export).state) == -0.5
        assert hass.states.get(export).attributes["period"] == "2027-01"
        assert hass.states.get(export).attributes["is_retained"] is False
        assert hass.states.get(fixed_id).state == STATE_UNAVAILABLE
    finally:
        assert await hass.config_entries.async_unload(dual.entry_id)
        assert await hass.config_entries.async_unload(gas.entry_id)
        await hass.async_block_till_done()


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_battery_period_date_controls_follow_the_site_through_reload(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Drive real date entities and distinguish the selected report from rolling sessions."""
    freezer.move_to("2027-01-02T09:00:00Z")
    api = _api_for_contracts(("ELECTRICITY",), 15)
    api.user.return_value = User.from_dict(
        {"data": {"me": {"countryCode": "NL", "smartTrading": {"isActivated": True}}}}
    )
    api.user_smart_trading = AsyncMock(return_value=_trading_status(True))
    ids = ("battery-a", "battery-b")
    finalized = {ids[1]}
    api.smart_batteries.return_value = SmartBatteries([])
    start, end = date(2026, 12, 31), date(2027, 1, 2)

    def sessions(battery_id: str, first: date, last: date) -> SmartBatterySessions:
        """Return the requested provider bounds and a completed row for yesterday if covered."""
        yesterday = date(2027, 1, 1)
        day = yesterday if first <= yesterday <= last else first
        return SmartBatterySessions.from_dict(
            {
                "data": {
                    "smartBatterySessions": {
                        "deviceId": battery_id,
                        "periodStartDate": first.isoformat(),
                        "periodEndDate": last.isoformat(),
                        "periodResult": 0.1814,
                        "periodBreakdownEpexCorrection": -0.0034,
                        "sessions": [
                            {
                                "date": day.isoformat(),
                                "status": "COMPLETE_FINAL"
                                if battery_id in finalized
                                else "COMPLETED",
                                "result": 0.1814,
                            }
                        ],
                    }
                }
            }
        )

    api.smart_battery_sessions.side_effect = sessions
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="test-site",
        data={
            "site_reference": "test-site",
            "access_token": "fixture",
            "token": "fixture-refresh",
        },
        options={"resolution": "PT15M"},
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)

    def entity_id(domain: str, unique_id: str) -> str:
        """Resolve registered entities independently of Home Assistant's UI language."""
        registered = registry.async_get_entity_id(domain, DOMAIN, unique_id)
        assert registered is not None
        return registered

    async def set_date(target: str, value: str) -> None:
        """Set a date via its public action and wait for queued battery requests."""
        await hass.services.async_call(
            "date", "set_value", {"entity_id": target, "date": value}, blocking=True
        )
        await hass.async_block_till_done(wait_background_tasks=True)

    with patch("custom_components.frank_energie.FrankEnergie", return_value=api):
        assert await hass.config_entries.async_setup(entry.entry_id)
        try:
            await hass.async_block_till_done(wait_background_tasks=True)
            start_key = f"{entry.entry_id}_battery_period_start_date"
            assert registry.async_get_entity_id("date", DOMAIN, start_key) is None
            api.smart_batteries.return_value = SmartBatteries(
                [SmartBattery(id=item) for item in ids]
            )
            await entry.runtime_data.battery_coordinator.async_refresh()
            await hass.async_block_till_done(wait_background_tasks=True)
            first = entity_id("date", start_key)
            last = entity_id("date", f"{entry.entry_id}_battery_period_end_date")
            length = entity_id("sensor", f"{entry.entry_id}_battery_period_length")
            assert (
                registry.async_get(first).device_id
                == registry.async_get(last).device_id
                == registry.async_get(length).device_id
            )
            assert hass.states.get(first).state == "2027-01-01"
            assert hass.states.get(last).state == end.isoformat()
            assert hass.states.get(length).state == "2"
            assert hass.states.get(length).attributes["unit_of_measurement"] == "d"
            api.smart_battery_sessions.reset_mock()
            await set_date(first, start.isoformat())
            assert hass.states.get(length).state == "3"
            assert api.smart_battery_sessions.await_args_list == [
                call(item, start, end) for item in ids
            ]
            with pytest.raises(ServiceValidationError) as error:
                await set_date(last, "2026-12-30")
            assert error.value.translation_key == "battery_results_reversed_dates"
            assert hass.states.get(last).state == end.isoformat()
            assert api.smart_battery_sessions.await_count == 2
            await set_date(last, start.isoformat())
            assert hass.states.get(length).state == "1"
            for item in ids:
                assert (
                    hass.states.get(
                        entity_id("sensor", f"{item}_period_start_date")
                    ).state
                    == start.isoformat()
                )
                assert (
                    hass.states.get(
                        entity_id("sensor", f"{item}_period_end_date")
                    ).state
                    == start.isoformat()
                )
                daily = hass.states.get(
                    entity_id("sensor", f"{item}_daily_trading_result")
                )
                assert daily.attributes["result_date"] == "2027-01-01"
                assert daily.attributes["session_status"] == (
                    "complete_final" if item in finalized else "completed"
                )
            assert entry.options["resolution"] == "PT15M"
            assert entry.options[CONF_BATTERY_PERIOD] == {
                "start_date": start.isoformat(),
                "end_date": start.isoformat(),
            }
            finalized.add(ids[0])
            api.smart_battery_sessions.reset_mock()
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done(wait_background_tasks=True)
            assert entity_id("date", start_key) == first
            assert (
                hass.states.get(first).state
                == hass.states.get(last).state
                == start.isoformat()
            )
            assert hass.states.get(length).state == "1"
            daily_id = entity_id("sensor", f"{ids[0]}_daily_trading_result")
            assert (
                hass.states.get(daily_id).attributes["session_status"]
                == "complete_final"
            )
            day = date(2027, 1, 1)
            assert all(
                api.smart_battery_sessions.await_args_list.count(call(item, day, day))
                == 1
                for item in ids
            )
            preset = entity_id("select", f"{entry.entry_id}_battery_period_preset")
            assert hass.states.get(preset).state == "custom"
            await _check_battery_presets(hass, api, preset, first, last, ids)
            await _check_battery_rediscovery(hass, api, entry, ids)
        finally:
            await hass.config_entries.async_unload(entry.entry_id)


async def _check_battery_presets(
    hass: HomeAssistant,
    api: AsyncMock,
    preset: str,
    first: str,
    last: str,
    ids: tuple[str, ...],
) -> None:
    """Apply both bounds in one real HA select action and preserve the daily cache."""
    for option, start, end in (
        ("previous_month", date(2026, 12, 1), date(2026, 12, 31)),
        ("yesterday", date(2027, 1, 1), date(2027, 1, 1)),
        ("month_to_date", date(2027, 1, 1), date(2027, 1, 2)),
        ("custom", date(2027, 1, 1), date(2027, 1, 2)),
    ):
        api.smart_battery_sessions.reset_mock()
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": preset, "option": option},
            blocking=True,
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        assert hass.states.get(preset).state == option
        assert (hass.states.get(first).state, hass.states.get(last).state) == (
            start.isoformat(),
            end.isoformat(),
        )
        expected = (
            []
            if option in ("yesterday", "custom")
            else [call(item, start, end) for item in ids]
        )
        assert api.smart_battery_sessions.await_args_list == expected


async def _check_battery_rediscovery(
    hass: HomeAssistant, api: AsyncMock, entry: MockConfigEntry, ids: tuple[str, ...]
) -> None:
    """Keep devices through a temporary gap and register a physically removed battery on return."""
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    battery_id = ids[0]
    unique_id = f"{entry.entry_id}_{battery_id}_yesterday_total"
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
    previous = registry.async_get(entity_id)

    async def inventory(current: tuple[str, ...]) -> None:
        """Publish a verified hardware inventory through the real integration coordinator."""
        api.smart_batteries.return_value = SmartBatteries(
            [SmartBattery(id=item) for item in current]
        )
        await entry.runtime_data.battery_coordinator.async_refresh()
        await hass.async_block_till_done(wait_background_tasks=True)

    await inventory(())
    await inventory(ids)
    assert registry.async_get(entity_id).id == previous.id
    await inventory(())
    devices.async_remove_device(previous.device_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert registry.async_get_entity_id("sensor", DOMAIN, unique_id) is None
    await inventory(ids)
    restored = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
    assert restored is not None
    assert hass.states.get(restored).attributes["session_status"] == "complete_final"
    assert (
        len(
            [
                item
                for item in er.async_entries_for_config_entry(registry, entry.entry_id)
                if item.unique_id == unique_id
            ]
        )
        == 1
    )


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("contracts", CONTRACT_CASES)
@pytest.mark.parametrize("resolution", [15, 60])
async def test_contract_setup_reload_and_rollover(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    contracts: tuple[str, ...],
    resolution: int,
) -> None:
    """Load actual HA platforms, reuse disk cache and keep prices valid at midnight."""
    await hass.config.async_set_time_zone(TIMEZONE_AMSTERDAM)
    freezer.move_to(datetime(2026, 7, 20, 14, 15, tzinfo=AMSTERDAM))
    api = _api_for_contracts(contracts, resolution)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Contract test site",
        data={
            "site_reference": "test-site",
            "access_token": "test-token",
            "token": "test-refresh",
        },
        options={"resolution": f"PT{resolution}M"},
        unique_id="test-site",
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    registered_segments = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.unique_id}.segments",
        config_entry=entry,
        suggested_object_id="frank_energie_gebruiker_segmenten",
    )
    with patch("custom_components.frank_energie.FrankEnergie", return_value=api):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        def assert_prices() -> None:
            """Check native prices and contract-bound entities through HA's registry."""
            segments_id = registry.async_get_entity_id(
                "sensor", DOMAIN, f"{entry.unique_id}.segments"
            )
            assert segments_id == registered_segments.entity_id
            segments_state = hass.states.get(registered_segments.entity_id)
            assert segments_state is not None
            assert segments_state.state == ", ".join(sorted(contracts))
            for kind, key, expected in [
                ("ELECTRICITY", "elec_markup", 0.25),
                ("GAS", "gas_markup", 1.2),
            ]:
                entity_id = registry.async_get_entity_id(
                    "sensor", DOMAIN, f"{entry.unique_id}.{key}"
                )
                if kind in contracts:
                    assert entity_id is not None
                    state = hass.states.get(entity_id)
                    assert state is not None
                    assert float(state.state) == pytest.approx(expected)
                else:
                    assert entity_id is None
            assert bool(
                registry.async_get_entity_id(
                    "binary_sensor",
                    DOMAIN,
                    f"{entry.unique_id}_electricity_price_lowest_today",
                )
            ) is ("ELECTRICITY" in contracts)
            assert bool(
                registry.async_get_entity_id(
                    "select", DOMAIN, f"{entry.entry_id}_resolution"
                )
            ) is ("ELECTRICITY" in contracts)
            electricity_device = devices.async_get_device_by_identifier(
                (DOMAIN, entry.entry_id), entry.entry_id
            )
            gas_device = devices.async_get_device_by_identifier(
                (DOMAIN, f"{entry.entry_id}_{SERVICE_NAME_GAS_PRICES}"), entry.entry_id
            )
            assert (electricity_device is not None) is ("ELECTRICITY" in contracts)
            assert (gas_device is not None) is ("GAS" in contracts)
            price_device = electricity_device or gas_device
            assert price_device is not None
            expected_buttons = {f"{entry.entry_id}_refresh_prices": price_device.id}
            if electricity_device is not None and gas_device is not None:
                expected_buttons[f"{entry.entry_id}_refresh_gas_prices"] = gas_device.id
            buttons = [
                item
                for item in er.async_entries_for_config_entry(registry, entry.entry_id)
                if item.domain == "button" and item.platform == DOMAIN
            ]
            assert {
                item.unique_id: item.device_id for item in buttons
            } == expected_buttons
            assert all(item.translation_key == "refresh_prices" for item in buttons)
            assert all(hass.states.get(item.entity_id) is not None for item in buttons)

        assert_prices()
        prices = entry.runtime_data.price_coordinator
        assert prices.last_fetch_tomorrow is not None
        assert prices._is_cache_fresh(datetime.now(UTC))
        calls_before_reload = api.user_prices.await_count
        registry_before_reload = {
            item.entity_id: item.disabled_by
            for item in er.async_entries_for_config_entry(registry, entry.entry_id)
        }

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert api.user_prices.await_count == calls_before_reload
        assert {
            item.entity_id: item.disabled_by
            for item in er.async_entries_for_config_entry(registry, entry.entry_id)
        } == registry_before_reload
        assert_prices()

        midnight = datetime(2026, 7, 21, tzinfo=AMSTERDAM)
        freezer.move_to(midnight)
        async_fire_time_changed(hass, midnight)
        await hass.async_block_till_done()
        assert_prices()

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_existing_refresh_button_moves_to_gas_device(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Keep the registered button ID when its parent changes to Gas Prices."""
    freezer.move_to("2026-07-20T12:15:00Z")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "site_reference": "test-site",
            "access_token": "test-token",
            "token": "test-refresh",
        },
        unique_id="test-site",
    )
    entry.add_to_hass(hass)
    devices = dr.async_get(hass)
    previous_device = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        **service_device_info(entry.entry_id, SERVICE_NAME_PRICES).as_dict(),
    )
    registry = er.async_get(hass)
    previous_button = registry.async_get_or_create(
        "button",
        DOMAIN,
        f"{entry.entry_id}_refresh_prices",
        config_entry=entry,
        device_id=previous_device.id,
        suggested_object_id="frank_energie_electricity_prices_refresh_prices",
    )
    api = _api_for_contracts(("GAS",), 60)
    with patch("custom_components.frank_energie.FrankEnergie", return_value=api):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        gas_device = devices.async_get_device_by_identifier(
            (DOMAIN, f"{entry.entry_id}_{SERVICE_NAME_GAS_PRICES}"), entry.entry_id
        )
        assert gas_device is not None
        button = registry.async_get(previous_button.entity_id)
        assert button is not None
        assert button.device_id == gas_device.id
        assert hass.states.get(previous_button.entity_id) is not None

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("single_contract", ["ELECTRICITY", "GAS"])
async def test_extra_price_button_follows_dual_contract(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, single_contract: str
) -> None:
    """Refresh from either device and restore the extra button after a contract change."""
    freezer.move_to("2026-07-20T12:15:00Z")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "site_reference": "test-site",
            "access_token": "test-token",
            "token": "test-refresh",
        },
        unique_id="test-site",
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    legacy_button = registry.async_get_or_create(
        "button",
        DOMAIN,
        f"{entry.entry_id}_refresh_prices",
        config_entry=entry,
        suggested_object_id="existing_price_refresh",
    )
    dual_api = _api_for_contracts(("ELECTRICITY", "GAS"), 60)
    single_api = _api_for_contracts((single_contract,), 60)
    with patch(
        "custom_components.frank_energie.FrankEnergie",
        side_effect=[dual_api, single_api, dual_api],
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        gas_button_id = registry.async_get_entity_id(
            "button", DOMAIN, f"{entry.entry_id}_refresh_gas_prices"
        )
        assert gas_button_id is not None
        with patch.object(
            entry.runtime_data.coordinator,
            "async_request_refresh",
            new_callable=AsyncMock,
        ) as refresh:
            for entity_id in (legacy_button.entity_id, gas_button_id):
                await hass.services.async_call(
                    "button", "press", {"entity_id": entity_id}, blocking=True
                )
            assert refresh.await_count == 2

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        disabled_button = registry.async_get(gas_button_id)
        assert disabled_button is not None
        assert disabled_button.disabled_by == er.RegistryEntryDisabler.INTEGRATION
        disabled_state = hass.states.get(gas_button_id)
        assert disabled_state is None or disabled_state.state == STATE_UNAVAILABLE
        assert hass.states.get(legacy_button.entity_id) is not None

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        restored_button = registry.async_get(gas_button_id)
        assert restored_button is not None
        assert restored_button.disabled_by is None
        restored_state = hass.states.get(gas_button_id)
        assert restored_state is not None
        assert restored_state.state != STATE_UNAVAILABLE
        assert hass.states.get(legacy_button.entity_id) is not None

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_segments_recover_when_selected_site_is_returned(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Keep the sensor unavailable until the API includes the configured site."""
    freezer.move_to("2026-07-20T08:15:00Z")
    api = _api_for_contracts(("GAS",), 60)
    sites = api.UserSites.return_value
    api.UserSites.return_value = replace(sites, deliverySites=sites.deliverySites[:1])
    entry = MockConfigEntry(domain=DOMAIN, data={"site_reference": "test-site"})
    entry.add_to_hass(hass)
    settings = FrankEnergieSettingsCoordinator(hass, entry, api)
    description = next(item for item in SENSOR_TYPES if item.key == "segments")
    sensor = FrankEnergieSensor(settings, description, entry)

    await settings.async_refresh()
    assert sensor.native_value is None
    assert not sensor.available

    api.UserSites.return_value = sites
    await settings.async_refresh()
    assert sensor.native_value == "GAS"
    assert sensor.available


def _coordinator(
    hass: HomeAssistant, contracts: tuple[str, ...], resolution: int = 15
) -> FrankEnergiePriceCoordinator:
    """Create real scoped coordinators for focused cache and outage regressions."""
    api = _api_for_contracts(contracts, resolution)
    entry = MockConfigEntry(
        domain=DOMAIN, data={}, options={"resolution": f"PT{resolution}M"}
    )
    entry.add_to_hass(hass)
    settings = FrankEnergieSettingsCoordinator(hass, entry, api)
    settings.data[DATA_DELIVERY_SITE] = api.UserSites.return_value.deliverySites[1]
    prices = FrankEnergiePriceCoordinator(hass, entry, api, settings)
    prices.store.async_save = AsyncMock()
    return prices


@pytest.mark.parametrize("contracts", CONTRACT_CASES)
async def test_required_contract_cache_survives_fetch_exception(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, contracts: tuple[str, ...]
) -> None:
    """A live-fetch exception must not require an uncontracted commodity in cache."""
    freezer.move_to("2026-07-20T08:15:00Z")
    prices = _coordinator(hass, contracts)
    prices._static_prices_today = _market_prices(date(2026, 7, 20), contracts)
    prices._fetch_prices_with_fallback = AsyncMock(
        side_effect=RequestException("temporary outage")
    )
    result = await prices._async_update_data()
    for kind, key in [("ELECTRICITY", DATA_ELECTRICITY), ("GAS", DATA_GAS)]:
        if kind in contracts:
            assert result[key].current is not None
    assert prices.last_fetch_today is None


@pytest.mark.parametrize("missing", ["ELECTRICITY", "GAS"])
async def test_dual_contract_outage_rejects_missing_required_cache(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, missing: str
) -> None:
    """Partial dual-contract cache must not become a successful fallback."""
    freezer.move_to("2026-07-20T08:15:00Z")
    prices = _coordinator(hass, ("ELECTRICITY", "GAS"))
    prices._static_prices_today = _market_prices(
        date(2026, 7, 20),
        tuple(kind for kind in ("ELECTRICITY", "GAS") if kind != missing),
    )
    prices._fetch_prices_with_fallback = AsyncMock(
        side_effect=RequestException("temporary outage")
    )
    with pytest.raises(UpdateFailed):
        await prices._async_update_data()


@pytest.mark.parametrize("first", ["ELECTRICITY", "GAS"])
@pytest.mark.parametrize("second_is_complete", [False, True])
async def test_dual_contract_partial_tomorrow_keeps_retrying(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    first: str,
    second_is_complete: bool,
) -> None:
    """Keep the published commodity and retry until both required series arrive."""
    freezer.move_to("2026-07-20T12:15:00Z")
    prices = _coordinator(hass, ("ELECTRICITY", "GAS"))
    today = date(2026, 7, 20)
    tomorrow = today + timedelta(days=1)
    partial = _market_prices(tomorrow, (first,))
    complete = _market_prices(
        tomorrow,
        ("ELECTRICITY", "GAS")
        if second_is_complete
        else tuple(kind for kind in ("ELECTRICITY", "GAS") if kind != first),
    )
    prices._fetch_tomorrow_data = AsyncMock(side_effect=[partial, None, complete])
    now = datetime.now(UTC)
    first_result = await prices._refresh_tomorrow_cache(today, tomorrow, now)
    assert first_result is not None
    assert prices.last_fetch_tomorrow is None
    prices._adjust_update_interval(now)
    assert prices.update_interval == timedelta(minutes=5)

    assert await prices._refresh_tomorrow_cache(today, tomorrow, now) is first_result
    result = await prices._refresh_tomorrow_cache(today, tomorrow, now)
    assert result.electricity.all
    assert result.gas.all
    assert prices.last_fetch_tomorrow == now
    await prices._refresh_tomorrow_cache(today, tomorrow, now)
    assert prices._fetch_tomorrow_data.await_count == 3


@pytest.mark.parametrize("contracts", CONTRACT_CASES)
@pytest.mark.parametrize("resolution", [15, 60])
async def test_cache_resolution_applies_only_to_electricity(
    hass: HomeAssistant, contracts: tuple[str, ...], resolution: int
) -> None:
    """Hourly gas must not be invalidated by the electricity resolution option."""
    prices = _coordinator(hass, contracts, resolution)
    prices._static_prices_today = _market_prices(
        date(2026, 7, 20), contracts, resolution
    )
    assert prices._is_cache_resolution_valid()


@pytest.mark.parametrize("published", ["ELECTRICITY", "GAS"])
@pytest.mark.parametrize("source", ["live", "cache"])
async def test_tomorrow_keeps_valid_commodity_when_other_is_stale(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    published: str,
    source: str,
) -> None:
    """Discard an echoed commodity independently in both live and stored prices."""
    freezer.move_to("2026-07-20T12:15:00Z")
    prices = _coordinator(hass, ("ELECTRICITY", "GAS"))
    today = date(2026, 7, 20)
    tomorrow = today + timedelta(days=1)
    remaining = "GAS" if published == "ELECTRICITY" else "ELECTRICITY"
    valid = _market_prices(tomorrow, (published,))
    stale = _market_prices(today, (remaining,))
    mixed = replace(valid, **{remaining.lower(): getattr(stale, remaining.lower())})
    now = datetime.now(UTC)
    if source == "cache":
        prices.cached_prices_tomorrow = mixed
        prices.last_fetch_tomorrow = now
    prices._fetch_tomorrow_data = AsyncMock(
        side_effect=[
            mixed if source == "live" else None,
            _market_prices(tomorrow, (remaining,)),
        ]
    )

    result = await prices._refresh_tomorrow_cache(today, tomorrow, now)
    assert result is not None
    assert (
        getattr(result, published.lower()).all == getattr(valid, published.lower()).all
    )
    other = getattr(result, remaining.lower())
    assert other is None or not other.all
    assert prices.last_fetch_tomorrow is None
    prices._adjust_update_interval(now)
    assert prices.update_interval == timedelta(minutes=5)

    result = await prices._refresh_tomorrow_cache(today, tomorrow, now)
    assert result.electricity.all
    assert result.gas.all
    assert prices.last_fetch_tomorrow == now
    assert prices._fetch_tomorrow_data.await_count == 2


@pytest.mark.parametrize("supported", [False, True])
@pytest.mark.parametrize("entity_domain", ["sensor", "binary_sensor", "select"])
@pytest.mark.parametrize("default_enabled", [False, True])
@pytest.mark.parametrize(
    "disabled",
    [None, er.RegistryEntryDisabler.USER, er.RegistryEntryDisabler.INTEGRATION],
)
async def test_contract_registry_sync_preserves_user_choices(
    hass: HomeAssistant,
    supported: bool,
    disabled: er.RegistryEntryDisabler | None,
    entity_domain: str,
    default_enabled: bool,
) -> None:
    """Only integration-owned disables may follow a site's changing contracts."""
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registered = registry.async_get_or_create(
        entity_domain,
        DOMAIN,
        "contract-price",
        config_entry=entry,
        disabled_by=disabled,
    )
    other_entry = MockConfigEntry(domain=DOMAIN, data={})
    other_entry.add_to_hass(hass)
    other = registry.async_get_or_create(
        entity_domain, DOMAIN, "other-contract-price", config_entry=other_entry
    )
    async_sync_contract_entities(
        hass,
        entry,
        entity_domain,
        {"contract-price": supported, "other-contract-price": False},
        enabled_by_default={"contract-price"} if default_enabled else set(),
    )
    expected = disabled
    if (
        supported
        and disabled == er.RegistryEntryDisabler.INTEGRATION
        and default_enabled
    ):
        expected = None
    elif not supported and disabled is None:
        expected = er.RegistryEntryDisabler.INTEGRATION
    assert registry.async_get(registered.entity_id).disabled_by == expected
    assert registry.async_get(other.entity_id).disabled_by is None


async def test_gas_only_skips_electricity_resolution_api(hass: HomeAssistant) -> None:
    """A gas connection must never be used for electricity resolution operations."""
    prices = _coordinator(hass, ("GAS",), resolution=15)
    prices._connection_id = "gas-connection"
    assert prices.resolution == "PT60M"
    assert await prices._fetch_contract_price_resolution_state("gas-connection") is None
    await prices.async_set_resolution("PT15M")
    prices.api.contract_price_resolution_state.assert_not_awaited()
    prices.api.contract_price_resolution_request_change.assert_not_awaited()


async def test_daily_gas_cache_ignores_electricity_resolution(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A single daily gas interval must remain reusable with the default option."""
    freezer.move_to("2026-07-20T08:00:00Z")
    prices = _coordinator(hass, ("GAS",), resolution=15)
    cached = _market_prices(date(2026, 7, 20), ("GAS",))
    cached.gas = replace(
        cached.gas,
        prices=[
            {**cached.gas.prices[0], "till": cached.gas.all[-1].date_till.isoformat()}
        ],
    )
    assert cached.gas.resolution_minutes == 1440
    prices._static_prices_today = cached
    prices.last_fetch_today = datetime.now(UTC)
    assert prices._is_cache_fresh(datetime.now(UTC))
