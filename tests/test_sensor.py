from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from freezegun.api import FrozenDateTimeFactory
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from homeassistant import config_entries
from homeassistant.components.sensor import SensorEntity
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.util import dt
from pytest_homeassistant.common import (
    async_fire_time_changed,
    MockConfigEntry,
)
from python_frank_energie.domain import (
    SmartBatteryImbalanceStrategy,
    SmartBatteryStatus,
    SmartBatteryTradingAlgorithm,
    SmartPvOperationalStatus,
    SmartPvSteeringStatus,
)
from python_frank_energie.exceptions import RequestException
from python_frank_energie.models import (
    Invoice,
    Invoices,
    MonthSummary,
    PriceData,
    SmartBatteries,
    SmartBattery,
    SmartBatterySummary,
)

from custom_components.frank_energie import const
from custom_components.frank_energie.device_inventory import (
    inventory_device_identifiers,
)
from tests.utils import ResponseMocks

if TYPE_CHECKING:
    from custom_components.frank_energie.sensor import FrankEnergieEntityDescription


_MONTH_SUMMARY_COST_KEYS = (
    "actual_costs_until_last_meter_reading_date",
    "expected_costs_until_last_meter_reading_date",
    "difference_costs_until_last_meter_reading_date",
    "difference_costs_per_day",
    "expected_costs_this_month",
    "expected_costs_per_day_this_month",
    "costs_per_day_till_now_this_month",
)


@pytest.mark.parametrize("completeness", (0, 0.5, 1))
def test_meter_reading_day_completeness_sensor_uses_raw_provider_value(
    completeness: int | float,
) -> None:
    """Preserve numeric source completeness, including zero, without percent conversion."""
    from homeassistant.const import EntityCategory

    from custom_components.frank_energie.sensor import SENSOR_TYPES

    summary = MonthSummary.from_dict(
        {
            "data": {
                "monthSummary": {
                    "_id": "synthetic-summary",
                    "actualCostsUntilLastMeterReadingDate": 50.79,
                    "expectedCostsUntilLastMeterReadingDate": 43.4,
                    "expectedCosts": 108.51,
                    "lastMeterReadingDate": "2026-11-12",
                    "meterReadingDayCompleteness": completeness,
                    "gasExcluded": False,
                    "__typename": "MonthSummaryPayload",
                }
            }
        }
    )
    assert summary is not None
    description = next(
        item for item in SENSOR_TYPES if item.key == "meter_reading_day_completeness"
    )
    data = {const.DATA_MONTH_SUMMARY: summary, const.DATA_INVOICES: None}

    assert description.service_name == const.SERVICE_NAME_COSTS
    assert description.entity_category == EntityCategory.DIAGNOSTIC
    assert description.state_class is None
    assert description.native_unit_of_measurement is None
    assert description.value_fn(data) == completeness
    assert type(description.value_fn(data)) is type(completeness)
    assert description.attr_fn(data)[const.ATTR_LAST_UPDATE] == "2026-11-12"


@pytest.mark.parametrize("completeness", (None, "missing"))
def test_meter_reading_day_completeness_sensor_handles_unavailable_values(
    completeness: float | str | None,
) -> None:
    """Return an unknown state for null, absent, or missing-summary values."""
    from types import SimpleNamespace

    from custom_components.frank_energie.sensor import SENSOR_TYPES

    description = next(
        item for item in SENSOR_TYPES if item.key == "meter_reading_day_completeness"
    )
    summary_fields = {"lastMeterReadingDate": "2026-11-12"}
    if completeness != "missing":
        summary_fields["meterReadingDayCompleteness"] = completeness

    summary = SimpleNamespace(**summary_fields)
    assert description.value_fn({const.DATA_MONTH_SUMMARY: summary}) is None
    assert description.value_fn({const.DATA_MONTH_SUMMARY: None}) is None
    assert description.value_fn({}) is None


@pytest.mark.parametrize("sensor_key", _MONTH_SUMMARY_COST_KEYS)
@pytest.mark.parametrize("completeness", (0.0, 0.5, 1.0))
def test_month_summary_cost_attributes_preserve_day_completeness(
    sensor_key: str, completeness: float
) -> None:
    """Expose the exact provider day-completeness value on monthly cost sensors."""
    from custom_components.frank_energie.sensor import SENSOR_TYPES

    summary = MonthSummary.from_dict(
        {
            "data": {
                "monthSummary": {
                    "_id": "synthetic-summary",
                    "actualCostsUntilLastMeterReadingDate": 50.79,
                    "expectedCostsUntilLastMeterReadingDate": 43.4,
                    "expectedCosts": 108.51,
                    "lastMeterReadingDate": "2026-11-12",
                    "meterReadingDayCompleteness": completeness,
                    "gasExcluded": False,
                    "__typename": "MonthSummaryPayload",
                }
            }
        }
    )
    assert summary is not None
    description = next(item for item in SENSOR_TYPES if item.key == sensor_key)
    data = {const.DATA_MONTH_SUMMARY: summary, const.DATA_INVOICES: None}

    attributes = description.attr_fn(data)

    assert attributes[const.ATTR_LAST_UPDATE] == "2026-11-12"
    assert attributes["meter_reading_day_completeness"] == completeness


@pytest.mark.parametrize("sensor_key", _MONTH_SUMMARY_COST_KEYS)
@pytest.mark.parametrize(
    "summary_fields",
    (
        {"lastMeterReadingDate": "2026-11-12", "meterReadingDayCompleteness": None},
        {"lastMeterReadingDate": "2026-11-12"},
    ),
    ids=("null-completeness", "missing-completeness"),
)
def test_month_summary_cost_attributes_when_completeness_unavailable(
    sensor_key: str, summary_fields: dict[str, object]
) -> None:
    """Keep a known reading date when a present summary has no day completeness."""
    from types import SimpleNamespace

    from custom_components.frank_energie.sensor import SENSOR_TYPES

    # The SDK rejects null/missing completeness; model a sparse response at
    # the sensor attribute boundary without changing the SDK's parser contract.
    summary = SimpleNamespace(**summary_fields)
    description = next(item for item in SENSOR_TYPES if item.key == sensor_key)
    data = {const.DATA_MONTH_SUMMARY: summary, const.DATA_INVOICES: None}

    attributes = description.attr_fn(data)

    assert attributes[const.ATTR_LAST_UPDATE] == "2026-11-12"
    assert "meter_reading_day_completeness" not in attributes


@pytest.mark.parametrize("sensor_key", _MONTH_SUMMARY_COST_KEYS)
def test_month_summary_cost_attributes_when_summary_missing(sensor_key: str) -> None:
    """Do not fabricate meter-reading attributes when the summary is absent."""
    from custom_components.frank_energie.sensor import SENSOR_TYPES

    description = next(item for item in SENSOR_TYPES if item.key == sensor_key)

    data = {const.DATA_MONTH_SUMMARY: None, const.DATA_INVOICES: None}
    assert description.attr_fn(data) == {}


def test_month_summary_cost_attributes_preserve_invoice_description() -> None:
    """Keep invoice descriptions after the monthly attribute refactoring."""
    from types import SimpleNamespace

    from custom_components.frank_energie.sensor import SENSOR_TYPES

    description = next(
        item for item in SENSOR_TYPES if item.key == "expected_costs_this_month"
    )
    invoices = SimpleNamespace(
        current_period_invoice=SimpleNamespace(PeriodDescription="November 2026")
    )

    attributes = description.attr_fn(
        {const.DATA_MONTH_SUMMARY: None, const.DATA_INVOICES: invoices}
    )

    assert attributes == {"Description": "November 2026"}


@pytest.fixture
async def frank_energie_config_entry(hass: HomeAssistant, enable_custom_integrations):
    config_entry = MockConfigEntry(
        domain=const.DOMAIN,
        data={},
        unique_id=const.UNIQUE_ID,
    )
    config_entry.add_to_hass(hass)

    return config_entry


def price_generator(base: float, var: float) -> list:
    """
    Return a list of 24 prices which has two peaks of price `base` and 3 bottoms of `base - 6 * var`.
    :param base:
    :param var:
    :return:
    """
    return [round(base - var * abs(6 - (i % 12)), 3) for i in range(24)]


async def enable_all_sensors(hass):
    """Enable all sensors of the integration."""
    er = entity_registry.async_get(hass)
    for entry in list(er.entities.values()):
        if entry.domain == "sensor" and entry.disabled_by is not None:
            er.async_update_entity(entry.entity_id, disabled_by=None)
    await hass.async_block_till_done()
    await trigger_update(hass)


async def trigger_update(hass, delta_seconds=config_entries.RELOAD_AFTER_UPDATE_DELAY):
    """Trigger a reload of the data"""
    async_fire_time_changed(
        hass,
        dt.utcnow() + timedelta(seconds=delta_seconds + 1),
    )
    await hass.async_block_till_done()


async def test_sensors(
    freezer,
    aioclient_responses: ResponseMocks,
    frank_energie_config_entry: MockConfigEntry,
    hass: HomeAssistant,
):
    import zoneinfo

    await hass.config.async_set_time_zone("Europe/Amsterdam")
    tz = zoneinfo.ZoneInfo("Europe/Amsterdam")
    now = datetime.now(tz).replace(hour=14, minute=15, second=0, microsecond=0)
    freezer.move_to(now)
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    aioclient_responses.add(
        start_of_day,
        [0.2] * 10 + [0.25, 0.3, 0.5, 0.4] + [0.15] * 10,
        [1.75] * 6 + [1.23] * 18,
    )
    aioclient_responses.add(
        start_of_day + timedelta(days=1),
        [0.3] * 12 + [0.15] * 12,
        [1.23] * 24,
    )
    aioclient_responses.cyclic()

    await hass.config_entries.async_setup(frank_energie_config_entry.entry_id)
    await hass.async_block_till_done()

    # Check the state of all sensors which are enabled by default
    assert (
        hass.states.get(
            "sensor.frank_energie_electricity_prices_current_electricity_price_all_in"
        ).state
        == "0.15"
    )
    assert (
        hass.states.get(
            "sensor.frank_energie_electricity_prices_current_electricity_market_price"
        ).state
        == "0.105"
    )
    assert (
        hass.states.get(
            "sensor.frank_energie_electricity_prices_current_electricity_price_including_tax"
        ).state
        == "0.1125"
    )
    assert (
        hass.states.get(
            "sensor.frank_energie_gas_prices_current_gas_price_all_in"
        ).state
        == "1.23"
    )
    assert (
        hass.states.get(
            "sensor.frank_energie_gas_prices_current_gas_market_price"
        ).state
        == "0.861"
    )
    assert (
        hass.states.get(
            "sensor.frank_energie_gas_prices_current_gas_price_including_tax"
        ).state
        == "0.9225"
    )
    assert (
        hass.states.get(
            "sensor.frank_energie_gas_prices_lowest_gas_price_today_all_in"
        ).state
        == "1.23"
    )
    assert (
        hass.states.get(
            "sensor.frank_energie_gas_prices_highest_gas_price_today_all_in"
        ).state
        == "1.75"
    )
    assert (
        hass.states.get(
            "sensor.frank_energie_electricity_prices_lowest_electricity_price_today_all_in"
        ).state
        == "0.15"
    )
    assert (
        hass.states.get(
            "sensor.frank_energie_electricity_prices_highest_electricity_price_today_all_in"
        ).state
        == "0.5"
    )
    assert (
        hass.states.get(
            "sensor.frank_energie_electricity_prices_average_electricity_price_today_all_in"
        ).state
        == "0.20625"
    )

    # Check the default values of these sensors which are enabled by default
    assert (
        hass.states.get(
            "sensor.frank_energie_electricity_prices_current_electricity_vat_price"
        ).state
        == "0.0075"
    )
    assert (
        hass.states.get(
            "sensor.frank_energie_electricity_prices_current_electricity_sourcing_markup"
        ).state
        == "0.015"
    )
    assert (
        hass.states.get(
            "sensor.frank_energie_electricity_prices_current_electricity_tax_only"
        ).state
        == "0.0225"
    )
    gas_registry = entity_registry.async_get(hass)
    gas_vat_entity_id = gas_registry.async_get_entity_id(
        "sensor", const.DOMAIN, f"{frank_energie_config_entry.unique_id}.gas_tax_vat"
    )
    gas_energy_tax_entity_id = gas_registry.async_get_entity_id(
        "sensor", const.DOMAIN, f"{frank_energie_config_entry.unique_id}.gas_tax_only"
    )
    assert gas_vat_entity_id is not None
    assert gas_energy_tax_entity_id is not None
    assert hass.states.get(gas_vat_entity_id).state == "0.0615"
    assert (
        hass.states.get(
            "sensor.frank_energie_gas_prices_current_gas_sourcing_price"
        ).state
        == "0.123"
    )
    assert hass.states.get(gas_energy_tax_entity_id).state == "0.1845"


@pytest.mark.parametrize(
    ("sensor_key", "price_component", "expected_value"),
    [
        ("elec_tax_only", "energy_tax_price", 0.7268),
        ("elec_tax_vat", "market_price_tax", 0.1895),
        ("gas_energy_tax", "energy_tax_price", 0.7268),
        ("gas_market_vat", "market_price_tax", 0.1895),
    ],
)
def test_current_tax_sensor_price_component_mapping(
    sensor_key: str, price_component: str, expected_value: float
) -> None:
    """Map energy tax and market-price VAT consistently for both fuels."""
    from types import SimpleNamespace

    from custom_components.frank_energie.sensor import SENSOR_TYPES

    current_hour = SimpleNamespace(
        energy_tax_price=0.7268,
        market_price_tax=0.1895,
    )
    data = {
        const.DATA_ELECTRICITY: SimpleNamespace(current_hour=current_hour),
        const.DATA_GAS: SimpleNamespace(current_hour=current_hour),
    }
    description = next(item for item in SENSOR_TYPES if item.key == sensor_key)

    assert getattr(current_hour, price_component) == expected_value
    assert description.value_fn(data) == pytest.approx(expected_value)


@pytest.mark.parametrize("sensor_key", ["gas_energy_tax", "gas_market_vat"])
@pytest.mark.parametrize("has_gas_prices", [False, True])
def test_gas_tax_sensor_missing_current_hour_is_unknown(
    sensor_key: str, has_gas_prices: bool
) -> None:
    """Return None when gas prices or the current gas period are absent."""
    from types import SimpleNamespace

    from custom_components.frank_energie.sensor import SENSOR_TYPES

    gas_prices = SimpleNamespace(current_hour=None) if has_gas_prices else None
    description = next(item for item in SENSOR_TYPES if item.key == sensor_key)

    assert description.value_fn({const.DATA_GAS: gas_prices}) is None


@pytest.mark.parametrize(
    ("sensor_key", "historical_key"),
    [
        ("gas_energy_tax", "gas_tax_only"),
        ("gas_market_vat", "gas_tax_vat"),
    ],
)
def test_gas_sensor_keys_keep_registry_unique_ids(
    sensor_key: str, historical_key: str
) -> None:
    """Preserve existing entity registry identities after renaming sensor keys."""
    from unittest.mock import MagicMock

    from custom_components.frank_energie.sensor import (
        FrankEnergieSensor,
        SENSOR_TYPES,
        _sensor_unique_id,
    )

    description = next(item for item in SENSOR_TYPES if item.key == sensor_key)
    entry = MagicMock()
    entry.entry_id = "existing_entry"
    entry.unique_id = "site_id"
    coordinator = MagicMock()
    coordinator.data = {}

    sensor = FrankEnergieSensor(coordinator, description, entry)

    assert description.translation_key == sensor_key
    assert sensor.unique_id == f"site_id.{historical_key}"
    assert _sensor_unique_id(entry, description) == sensor.unique_id


async def test_sensors_get_data_of_current_hour(
    freezer,
    aioclient_responses: ResponseMocks,
    frank_energie_config_entry: MockConfigEntry,
    hass: HomeAssistant,
):
    """Verify that current-hour price sensors follow an exact local-time change."""
    import zoneinfo

    await hass.config.async_set_time_zone("Europe/Amsterdam")
    tz = zoneinfo.ZoneInfo("Europe/Amsterdam")
    now = datetime.now(tz).replace(hour=5, minute=15, second=0, microsecond=0)
    freezer.move_to(now)
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    # Return the same two-day data on every request: concurrent refreshes may
    # complete in any order, so a sequential today/tomorrow cycle is unreliable.
    aioclient_responses.add(
        start_of_day,
        [0.3] * 12 + [0.15] * 12 + [0.25] * 12 + [0.1] * 12,
        [1.75] * 6 + [1.23] * 18 + [1.23] * 6 + [1.11] * 18,
    )
    aioclient_responses.cyclic()

    await hass.config_entries.async_setup(frank_energie_config_entry.entry_id)
    await hass.async_block_till_done()

    # Check the state at 5:15
    assert (
        hass.states.get(
            "sensor.frank_energie_electricity_prices_current_electricity_price_all_in"
        ).state
        == "0.3"
    )
    assert (
        hass.states.get(
            "sensor.frank_energie_gas_prices_current_gas_price_all_in"
        ).state
        == "1.75"
    )

    # Change time to 12:15
    now = datetime.now(tz).replace(hour=12, minute=15, second=0, microsecond=0)
    freezer.move_to(now)
    # The clock has already advanced; firing seven hours later can expire prices.
    async_fire_time_changed(hass, now.astimezone(UTC) + timedelta(seconds=1))
    await hass.async_block_till_done()

    assert (
        hass.states.get(
            "sensor.frank_energie_electricity_prices_current_electricity_price_all_in"
        ).state
        == "0.15"
    )
    assert (
        hass.states.get(
            "sensor.frank_energie_gas_prices_current_gas_price_all_in"
        ).state
        == "1.23"
    )


async def test_sensors_no_data_for_tomorrow(
    freezer,
    aioclient_responses: ResponseMocks,
    frank_energie_config_entry: MockConfigEntry,
    hass: HomeAssistant,
):
    import zoneinfo

    await hass.config.async_set_time_zone("Europe/Amsterdam")
    tz = zoneinfo.ZoneInfo("Europe/Amsterdam")
    now = datetime.now(tz).replace(hour=20, minute=0, second=0, microsecond=0)
    freezer.move_to(now)
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)

    # First response is for today's data, 2nd for tomorrow's data
    aioclient_responses.add(start_of_day, [0.3] * 24, [1.75] * 6 + [1.23] * 18)
    aioclient_responses.add(start_of_day + timedelta(days=1), [], [])

    await hass.config_entries.async_setup(frank_energie_config_entry.entry_id)
    await hass.async_block_till_done()

    # Check the state at 5:15
    assert (
        hass.states.get(
            "sensor.frank_energie_electricity_prices_current_electricity_price_all_in"
        ).state
        == "0.3"
    )
    assert (
        hass.states.get(
            "sensor.frank_energie_gas_prices_current_gas_price_all_in"
        ).state
        == "1.23"
    )


async def test_sensors_hour_price_attr(
    freezer,
    aioclient_responses: ResponseMocks,
    frank_energie_config_entry: MockConfigEntry,
    hass: HomeAssistant,
):
    import zoneinfo

    await hass.config.async_set_time_zone("Europe/Amsterdam")
    tz = zoneinfo.ZoneInfo("Europe/Amsterdam")
    now = datetime.now(tz).replace(hour=20, minute=0, second=0, microsecond=0)
    freezer.move_to(now)
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)

    # First response is for today's data, 2nd for tomorrow's data
    aioclient_responses.add(
        start_of_day, price_generator(0.25, 0.05), gas_prices=[1.75] * 6 + [1.23] * 18
    )
    aioclient_responses.add(
        start_of_day + timedelta(days=1),
        price_generator(0.3, 0.02),
        gas_prices=[1.23] * 6 + [0.75] * 18,
    )

    await hass.config_entries.async_setup(frank_energie_config_entry.entry_id)
    await hass.async_block_till_done()

    # Check the all in electricity prices
    price_attr = [
        a["price"]
        for a in hass.states.get(
            "sensor.frank_energie_electricity_prices_current_electricity_price_all_in"
        ).attributes["prices"]
    ]
    assert price_attr == pytest.approx(
        price_generator(0.25, 0.05) + price_generator(0.3, 0.02)
    )

    # Check the all in electricity prices
    price_attr = [
        a["price"]
        for a in hass.states.get(
            "sensor.frank_energie_gas_prices_current_gas_price_all_in"
        ).attributes["prices"]
    ]
    assert price_attr == pytest.approx([1.75] * 6 + [1.23] * 24 + [0.75] * 18)

    # For the other sensors just check if the prices attribute is there
    assert (
        len(
            hass.states.get(
                "sensor.frank_energie_electricity_prices_current_electricity_market_price"
            ).attributes["prices"]
        )
        == 48
    )
    assert (
        len(
            hass.states.get(
                "sensor.frank_energie_electricity_prices_current_electricity_price_including_tax"
            ).attributes["prices"]
        )
        == 48
    )
    assert (
        len(
            hass.states.get(
                "sensor.frank_energie_gas_prices_current_gas_market_price"
            ).attributes["prices"]
        )
        == 48
    )
    assert (
        len(
            hass.states.get(
                "sensor.frank_energie_gas_prices_current_gas_price_including_tax"
            ).attributes["prices"]
        )
        == 48
    )


_HAS_QUARTER_HOUR_LIB_API = hasattr(PriceData, "previous_quarter_hour")

_QUARTER_HOUR_SENSOR_KEYS = (
    "previous_quarter_hour_electricity_price_all_in",
    "next_quarter_hour_electricity_price_all_in",
    "previous_quarter_hour_electricity_market_price",
    "next_quarter_hour_electricity_market_price",
)


async def test_sensors_quarter_hour_prices(
    freezer,
    aioclient_responses: ResponseMocks,
    frank_energie_config_entry: MockConfigEntry,
    hass: HomeAssistant,
):
    """previous/next quarter-hour price sensors track the adjacent PT15M intervals.

    They are only registered when the installed python-frank-energie exposes the
    quarter-hour helpers; on an older pinned version they must be absent rather
    than permanently unavailable.
    """
    import zoneinfo

    await hass.config.async_set_time_zone("Europe/Amsterdam")
    tz = zoneinfo.ZoneInfo("Europe/Amsterdam")
    now = datetime.now(tz).replace(hour=5, minute=7, second=0, microsecond=0)
    freezer.move_to(now)
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)

    # 96 quarter-hour prices, one distinct value per interval (index == 15-min slot).
    prices = [round(0.10 + i * 0.01, 2) for i in range(96)]
    quarter = timedelta(minutes=15)
    aioclient_responses.add(start_of_day, prices, [1.0] * 96, interval=quarter)
    aioclient_responses.add(
        start_of_day + timedelta(days=1), prices, [1.0] * 96, interval=quarter
    )
    aioclient_responses.cyclic()

    await hass.config_entries.async_setup(frank_energie_config_entry.entry_id)
    await hass.async_block_till_done()

    def state(key: str) -> State | None:
        return hass.states.get(f"sensor.frank_energie_electricity_prices_{key}")

    if not _HAS_QUARTER_HOUR_LIB_API:
        assert all(state(key) is None for key in _QUARTER_HOUR_SENSOR_KEYS)
        return

    # 05:07 -> slot 20 [05:00, 05:15) is current, 19 is previous, 21 is next.
    assert state("previous_quarter_hour_electricity_price_all_in").state == "0.29"
    assert state("next_quarter_hour_electricity_price_all_in").state == "0.31"
    assert state("previous_quarter_hour_electricity_market_price").state == "0.203"
    assert state("next_quarter_hour_electricity_market_price").state == "0.217"

    # Cross into the next interval: previous/next both shift by one slot.
    freezer.move_to(now.replace(minute=22))
    await trigger_update(hass, 7 * 3600)

    assert state("previous_quarter_hour_electricity_price_all_in").state == "0.3"
    assert state("next_quarter_hour_electricity_price_all_in").state == "0.32"


@pytest.mark.asyncio
async def test_frank_energie_sensor_native_value_with_datetime(hass: HomeAssistant):
    """FrankEnergieSensor should accept datetime from value_fn and expose it as native_value and timestamp state."""
    from datetime import datetime, timezone
    from unittest.mock import MagicMock
    from homeassistant.components.sensor import SensorDeviceClass

    from custom_components.frank_energie.sensor import (
        FrankEnergieEntityDescription,
        FrankEnergieSensor,
    )

    test_dt = datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    # value_fn ignores its input and returns a datetime
    description = FrankEnergieEntityDescription(
        key="test_datetime",
        name="Test datetime",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda _data: test_dt,
    )

    mock_coordinator = MagicMock()
    mock_coordinator.data = {"test": "data"}

    mock_entry = MagicMock()
    mock_entry.unique_id = "test_unique_id"
    mock_entry.entry_id = "test_entry_id"

    sensor = FrankEnergieSensor(
        coordinator=mock_coordinator, description=description, entry=mock_entry
    )
    sensor.hass = hass
    sensor.entity_id = "sensor.test_datetime"

    # Write state to Home Assistant
    sensor.async_write_ha_state()

    state = hass.states.get("sensor.test_datetime")
    assert state is not None
    assert state.state == "2024-01-01T12:00:00+00:00"

    native = sensor.native_value
    assert native == test_dt
    assert isinstance(native, datetime)


def test_frank_energie_sensor_native_value_handles_exceptions_and_returns_none():
    """FrankEnergieSensor.native_value should catch configured exceptions and return None."""
    from unittest.mock import MagicMock

    from custom_components.frank_energie.sensor import (
        FrankEnergieEntityDescription,
        FrankEnergieSensor,
    )

    # value_fn that raises one of the handled exceptions (ValueError here)
    def failing_value_fn(_data):
        raise ValueError("test failure")

    description = FrankEnergieEntityDescription(
        key="test_exception",
        name="Test exception",
        value_fn=failing_value_fn,
    )

    mock_coordinator = MagicMock()
    mock_coordinator.data = {"test": "data"}

    mock_entry = MagicMock()
    mock_entry.unique_id = "test_unique_id"
    mock_entry.entry_id = "test_entry_id"

    sensor = FrankEnergieSensor(
        coordinator=mock_coordinator, description=description, entry=mock_entry
    )

    # native_value should swallow the ValueError and return None instead of raising
    assert sensor.native_value is None


def test_frank_energie_sensor_dynamic_gas_unit():
    """Test that FrankEnergieSensor dynamically determines native_unit_of_measurement for gas sensors."""
    from unittest.mock import MagicMock
    from custom_components.frank_energie.sensor import (
        FrankEnergieEntityDescription,
        FrankEnergieSensor,
    )
    from custom_components.frank_energie.const import UNIT_GAS, UNIT_GAS_BE, DATA_GAS

    # Setup mock PriceData with per_unit KWH
    mock_gas_data = MagicMock()
    mock_gas_data.per_unit = "KWH"

    mock_coordinator = MagicMock()
    mock_coordinator.data = {DATA_GAS: mock_gas_data}

    mock_entry = MagicMock()
    mock_entry.unique_id = "test_unique_id"
    mock_entry.entry_id = "test_entry_id"

    # Description of a gas sensor
    description = FrankEnergieEntityDescription(
        key="gas_markup",
        name="Current gas price (All-in)",
        native_unit_of_measurement=UNIT_GAS,
        value_fn=lambda data: 1.23,
    )

    sensor = FrankEnergieSensor(
        coordinator=mock_coordinator, description=description, entry=mock_entry
    )

    # Unit should be dynamically resolved to UNIT_GAS_BE (EUR/kWh)
    assert sensor.native_unit_of_measurement == UNIT_GAS_BE

    # Test with M3 per_unit
    mock_gas_data.per_unit = "M3"
    assert sensor.native_unit_of_measurement == UNIT_GAS

    # Test with None or unknown per_unit (should fall back to UNIT_GAS)
    mock_gas_data.per_unit = None
    assert sensor.native_unit_of_measurement == UNIT_GAS

    mock_gas_data.per_unit = "UNKNOWN"
    assert sensor.native_unit_of_measurement == UNIT_GAS


def test_parse_contract_date():
    """Test the _parse_contract_date helper function."""
    from datetime import datetime, timezone
    from custom_components.frank_energie.sensor import _parse_contract_date
    from homeassistant.util import dt as dt_util

    # None cases
    assert _parse_contract_date(None) is None
    assert _parse_contract_date("") is None

    # Datetime inputs (both naive and timezone aware)
    tz_aware = datetime(2025, 10, 31, 23, 0, tzinfo=timezone.utc)
    expected = dt_util.as_local(tz_aware).strftime("%d-%m-%Y")
    assert _parse_contract_date(tz_aware) == expected

    # String inputs
    assert _parse_contract_date("2025-10-31T23:00:00.000Z") == expected
    assert _parse_contract_date("invalid-date") is None


def test_contract_sensors_with_connections():
    """Test that contractStartDate and contractStatus sensors support Connection objects."""
    from datetime import datetime, timezone
    from unittest.mock import MagicMock
    from custom_components.frank_energie.sensor import SENSOR_TYPES
    from python_frank_energie.models import (
        Connection,
        ConnectionExternalDetails,
        Contract,
    )
    from homeassistant.util import dt as dt_util

    # Test contractStartDate with Connection object
    contract_start_sensor = next(
        s for s in SENSOR_TYPES if s.key == "contractStartDate"
    )
    elec_status_sensor = next(s for s in SENSOR_TYPES if s.key == "EleccontractStatus")
    gas_status_sensor = next(s for s in SENSOR_TYPES if s.key == "GascontractStatus")

    # Mock python_frank_energie Connection object
    tz_aware = datetime(2025, 10, 31, 23, 0, tzinfo=timezone.utc)
    conn_obj = Connection(
        id="c1",
        segment="ELECTRICITY",
        contractStatus="SWITCHED",
        externalDetails=ConnectionExternalDetails(
            contract=Contract(
                startDate=tz_aware,
                endDate=None,
                contractType="dynamic",
                productName="test-product",
                tariffChartId=None,
            )
        ),
    )

    mock_user = MagicMock()
    mock_user.connections = [conn_obj]
    data = {"user": mock_user}

    # Evaluate contractStartDate value_fn
    expected_date = dt_util.as_local(tz_aware).strftime("%d-%m-%Y")
    assert contract_start_sensor.value_fn(data) == expected_date

    # Evaluate EleccontractStatus value_fn
    assert elec_status_sensor.value_fn(data) == "switched"

    # Evaluate GascontractStatus value_fn (should be None since segment is ELECTRICITY)
    assert gas_status_sensor.value_fn(data) is None

    # Test with GAS segment connection
    conn_obj_gas = Connection(
        id="c2",
        segment="GAS",
        contractStatus="IN_DELIVERY",
    )
    mock_user.connections = [conn_obj_gas]
    assert gas_status_sensor.value_fn(data) == "in_delivery"
    assert elec_status_sensor.value_fn(data) is None


def test_enode_charger_sensor_properties_and_value(
    mock_coordinator, mock_config_entry, create_mock_charger
):
    """Test properties and native value retrieval of EnodeChargerSensor."""
    from unittest.mock import MagicMock
    from custom_components.frank_energie.sensor import (
        EnodeChargerSensor,
        ENODE_CHARGER_SENSOR_TYPES,
    )
    from custom_components.frank_energie.const import DATA_ENODE_CHARGERS

    charger_id = "chg_123"
    mock_charger = create_mock_charger(
        charger_id=charger_id, brand="Wallbox", model="Copper"
    )
    mock_charger.can_smart_charge = True
    mock_charger.is_reachable = True
    mock_charger.charge_settings.capacity = 54
    mock_charger.charge_settings.is_smart_charging_enabled = True
    mock_charger.charge_settings.is_solar_charging_enabled = False
    mock_charger.charge_state.is_plugged_in = True
    mock_charger.charge_state.power_delivery_state = "PLUGGED_IN:CHARGING"
    mock_charger.charge_state.is_charging = True
    mock_charger.charge_state.charge_rate = 11.0

    mock_chargers = MagicMock()
    mock_chargers.chargers = [mock_charger]
    mock_coordinator.data = {DATA_ENODE_CHARGERS: mock_chargers}
    mock_coordinator.config_entry.entry_id = mock_config_entry.entry_id

    # Find the brand description
    brand_desc = next(d for d in ENODE_CHARGER_SENSOR_TYPES if d.key == "charger_brand")
    sensor = EnodeChargerSensor(
        coordinator=mock_coordinator, description=brand_desc, charger=mock_charger
    )

    assert sensor.unique_id == f"frank_energie_{charger_id}_charger_brand"
    assert sensor.device_info.identifiers == inventory_device_identifiers(
        mock_config_entry.entry_id, "charger", charger_id
    )
    assert sensor.device_info.manufacturer == "Wallbox"
    assert sensor.device_info.model == "Copper"
    assert sensor.device_info.name == "Wallbox Copper"
    assert "via_device_id" not in sensor.device_info.as_dict()
    assert sensor.native_value == "Wallbox"

    # Find and test the charge rate sensor
    rate_desc = next(d for d in ENODE_CHARGER_SENSOR_TYPES if d.key == "charge_rate")
    sensor_rate = EnodeChargerSensor(
        coordinator=mock_coordinator, description=rate_desc, charger=mock_charger
    )
    assert sensor_rate.native_value == pytest.approx(11.0)


async def _parent_and_child_devices_after_add(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    sensor: SensorEntity,
    service_name: str,
) -> tuple[DeviceEntry | None, DeviceEntry | None]:
    """Add ``sensor`` through a real entity platform and return the (parent,
    child) device-registry entries HA created from its ``device_info`` -- so
    HA's own ``async_get_or_create`` validation runs against what we build.
    """
    from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
    from homeassistant.helpers import device_registry as dr
    from pytest_homeassistant.common import MockEntityPlatform

    from custom_components.frank_energie.const import DOMAIN

    platform = MockEntityPlatform(hass, domain=SENSOR_DOMAIN, platform_name=DOMAIN)
    platform.config_entry = entry
    await platform.async_add_entities([sensor])

    dev_reg = dr.async_get(hass)
    parent = dev_reg.async_get_device_by_identifier(
        (DOMAIN, f"{entry.entry_id}_{service_name}"), config_entry_id=entry.entry_id
    )
    # The original provider ID remains a stable lookup key even after
    # hardware category identification is added to the registry.
    original_identifiers = {
        identifier
        for identifier in sensor.device_info.identifiers
        if not identifier[1].startswith("hardware_v1:")
    }
    assert len(original_identifiers) == 1
    child = dev_reg.async_get_device_by_identifier(
        next(iter(original_identifiers)),
        config_entry_id=entry.entry_id,
    )
    return parent, child


@pytest.mark.asyncio
async def test_enode_charger_device_nests_under_parent(
    hass: HomeAssistant, create_mock_charger: Callable[..., object]
) -> None:
    """An Enode charger's device links to the Chargers service device by id.

    ``DeviceInfo`` no longer accepts the deprecated ``via_device`` identifier
    tuple -- HA Core 2026.9 raises on it while entities are added and removes it
    in 2027.8 -- so the child must reference the parent's registry id instead.
    """
    from unittest.mock import MagicMock

    from custom_components.frank_energie.const import (
        DOMAIN,
        SERVICE_NAME_ENODE_CHARGERS,
    )
    from custom_components.frank_energie.helpers import register_service_device
    from custom_components.frank_energie.sensor import (
        ENODE_CHARGER_SENSOR_TYPES,
        EnodeChargerSensor,
    )

    entry = MockConfigEntry(domain=DOMAIN, unique_id="test")
    entry.add_to_hass(hass)
    coordinator = MagicMock()
    coordinator.config_entry = entry
    coordinator.data = {}
    coordinator.last_update_success = True

    via_device_id = register_service_device(hass, entry, SERVICE_NAME_ENODE_CHARGERS)
    charger = create_mock_charger(charger_id="chg_1", brand="Wallbox", model="Copper")
    description = next(
        d for d in ENODE_CHARGER_SENSOR_TYPES if d.key == "charger_brand"
    )
    sensor = EnodeChargerSensor(coordinator, description, charger, via_device_id)
    assert "via_device" not in sensor.device_info.as_dict()
    assert sensor.device_info.via_device_id == via_device_id

    parent, child = await _parent_and_child_devices_after_add(
        hass, entry, sensor, SERVICE_NAME_ENODE_CHARGERS
    )
    assert parent is not None
    assert parent.id == via_device_id
    assert child is not None
    assert child.via_device_id == via_device_id


@pytest.mark.asyncio
async def test_smart_battery_device_nests_under_parent(hass: HomeAssistant) -> None:
    """A smart battery's device links to the Batteries service device by id
    (the deprecated ``via_device`` tuple is rejected by HA Core)."""
    from unittest.mock import MagicMock

    from custom_components.frank_energie.const import DOMAIN, SERVICE_NAME_BATTERIES
    from custom_components.frank_energie.helpers import register_service_device
    from custom_components.frank_energie.sensor import (
        STATIC_BATTERY_SENSOR_TYPES,
        FrankEnergieSmartBatterySensor,
    )

    entry = MockConfigEntry(domain=DOMAIN, unique_id="test")
    entry.add_to_hass(hass)
    coordinator = MagicMock()
    coordinator.data = {}
    coordinator.last_update_success = True

    via_device_id = register_service_device(hass, entry, SERVICE_NAME_BATTERIES)
    sensor = FrankEnergieSmartBatterySensor(
        coordinator,
        STATIC_BATTERY_SENSOR_TYPES[0],
        entry,
        "bat_1",
        "Smart Battery bat_1",
        "Sessy",
        via_device_id,
    )
    assert "via_device" not in sensor.device_info.as_dict()
    assert sensor.device_info.via_device_id == via_device_id

    parent, child = await _parent_and_child_devices_after_add(
        hass, entry, sensor, SERVICE_NAME_BATTERIES
    )
    assert parent is not None
    assert parent.id == via_device_id
    assert child is not None
    assert child.via_device_id == via_device_id


@pytest.mark.asyncio
@pytest.mark.parametrize("num_vehicles", [1, 2])
async def test_async_setup_entry_with_vehicles_does_not_crash(
    hass: HomeAssistant, num_vehicles
):
    """Regression test for the vehicle sensor setup crash (see 7e97f7c).

    async_setup_entry used to log entity.name for each vehicle sensor right
    after creating it, but before async_add_entities had run - i.e. before
    the entity had a platform. Entity.name requires self.platform, so this
    raised AttributeError and aborted the *entire* sensor platform setup for
    anyone with Enode vehicles connected, taking every other queued entity
    (battery, PV, price, etc.) down with it. The fix logs entity.unique_id
    instead, which has no platform dependency.

    This calls the real async_setup_entry with 1+ vehicles present to prove
    setup completes and every vehicle/description pair is added.
    """
    from unittest.mock import MagicMock

    from custom_components.frank_energie.const import DATA_ENODE_VEHICLES
    from custom_components.frank_energie.sensor import (
        EnodeVehicleSensor,
        ENODE_VEHICLE_SENSOR_TYPES,
        async_setup_entry,
    )

    def make_coordinator():
        coordinator = MagicMock()
        coordinator.data = {}
        coordinator.api.is_authenticated = False
        return coordinator

    runtime_data = MagicMock()
    runtime_data.settings_coordinator = make_coordinator()
    runtime_data.price_coordinator = make_coordinator()
    runtime_data.battery_coordinator = make_coordinator()
    runtime_data.charger_coordinator = make_coordinator()
    runtime_data.pv_coordinator = make_coordinator()
    runtime_data.statistics_coordinator = make_coordinator()

    vehicle_coordinator = make_coordinator()
    vehicles_obj = MagicMock()
    vehicles_obj.vehicles = [
        {"id": f"veh_{i}", "information": {"brand": "Tesla", "model": "Model 3"}}
        for i in range(num_vehicles)
    ]
    vehicle_coordinator.data = {DATA_ENODE_VEHICLES: vehicles_obj}
    runtime_data.vehicle_coordinator = vehicle_coordinator

    config_entry = MagicMock()
    config_entry.entry_id = "test_entry_id"
    config_entry.unique_id = "test_unique_id"
    config_entry.runtime_data = runtime_data

    added_entities: list = []

    def async_add_entities(new_entities, update_before_add=False):
        added_entities.extend(new_entities)

    await async_setup_entry(hass, config_entry, async_add_entities)

    vehicle_entities = [e for e in added_entities if isinstance(e, EnodeVehicleSensor)]
    assert len(vehicle_entities) == num_vehicles * len(ENODE_VEHICLE_SENSOR_TYPES)
    assert {e.unique_id for e in vehicle_entities} == {
        f"frank_energie_veh_{i}_{description.key}"
        for i in range(num_vehicles)
        for description in ENODE_VEHICLE_SENSOR_TYPES
    }


@pytest.mark.asyncio
async def test_vehicle_charge_settings_id_disabled_by_default(
    hass: HomeAssistant,
) -> None:
    """Disable new charge-setting IDs without overriding existing user choices."""
    from unittest.mock import MagicMock

    from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
    from homeassistant.helpers.entity_registry import RegistryEntryDisabler
    from pytest_homeassistant.common import MockEntityPlatform

    from custom_components.frank_energie.const import DATA_ENODE_VEHICLES, DOMAIN
    from custom_components.frank_energie.sensor import (
        ENODE_VEHICLE_SENSOR_TYPES,
        EnodeVehicleSensor,
    )

    config_entry = MockConfigEntry(domain=DOMAIN, unique_id="charging_settings_default")
    config_entry.add_to_hass(hass)

    vehicles = [
        {
            "id": "new_vehicle",
            "information": {"brand": "Test", "model": "New"},
            "chargeSettings": {"id": "new_settings"},
            "chargeState": {"batteryLevel": 75},
        },
        {
            "id": "existing_vehicle",
            "information": {"brand": "Test", "model": "Existing"},
            "chargeSettings": {"id": "existing_settings"},
        },
    ]
    coordinator = MagicMock()
    coordinator.config_entry = config_entry
    coordinator.data = {
        DATA_ENODE_VEHICLES: MagicMock(vehicles=vehicles),
    }
    coordinator.last_update_success = True
    descriptions = {
        description.key: description for description in ENODE_VEHICLE_SENSOR_TYPES
    }
    assert descriptions["charge_settings_id"].entity_registry_enabled_default is False
    assert descriptions["battery_level"].entity_registry_enabled_default is True

    new_sensor = EnodeVehicleSensor(
        hass, coordinator, descriptions["charge_settings_id"], vehicles[0], 0
    )
    existing_sensor = EnodeVehicleSensor(
        hass, coordinator, descriptions["charge_settings_id"], vehicles[1], 1
    )
    battery_sensor = EnodeVehicleSensor(
        hass, coordinator, descriptions["battery_level"], vehicles[0], 0
    )
    assert new_sensor.entity_registry_enabled_default is False
    assert existing_sensor.entity_registry_enabled_default is False
    assert battery_sensor.entity_registry_enabled_default is True

    registry = entity_registry.async_get(hass)
    existing_entry = registry.async_get_or_create(
        SENSOR_DOMAIN,
        DOMAIN,
        existing_sensor.unique_id,
        config_entry=config_entry,
    )
    assert existing_entry.disabled_by is None

    platform = MockEntityPlatform(hass, domain=SENSOR_DOMAIN, platform_name=DOMAIN)
    platform.config_entry = config_entry
    await platform.async_add_entities([new_sensor, existing_sensor, battery_sensor])
    await hass.async_block_till_done()

    new_entity_id = registry.async_get_entity_id(
        SENSOR_DOMAIN, DOMAIN, new_sensor.unique_id
    )
    existing_entity_id = registry.async_get_entity_id(
        SENSOR_DOMAIN, DOMAIN, existing_sensor.unique_id
    )
    battery_entity_id = registry.async_get_entity_id(
        SENSOR_DOMAIN, DOMAIN, battery_sensor.unique_id
    )
    assert new_entity_id is not None
    assert existing_entity_id is not None
    assert battery_entity_id is not None

    new_entry = registry.async_get(new_entity_id)
    updated_existing_entry = registry.async_get(existing_entity_id)
    battery_entry = registry.async_get(battery_entity_id)
    assert new_entry is not None
    assert updated_existing_entry is not None
    assert battery_entry is not None
    assert new_entry.disabled_by is RegistryEntryDisabler.INTEGRATION
    assert updated_existing_entry.disabled_by is None
    assert battery_entry.disabled_by is None
    assert hass.states.get(new_entity_id) is None


def _make_tesla_model_3(last_seen: datetime) -> object:
    """Build a real EnodeVehicle (Tesla Model 3), as returned by python-frank-energie."""
    from python_frank_energie.models import (
        ChargeSettings,
        ChargeState,
        EnodeVehicle,
        PowerDeliveryState,
        VehicleInformation,
    )

    now = dt.utcnow()
    return EnodeVehicle(
        id="veh_123",
        can_smart_charge=True,
        charge_settings=ChargeSettings(
            calculated_deadline=now,
            capacity=75.0,
            deadline=None,
            hour_friday=7,
            hour_monday=7,
            hour_saturday=7,
            hour_sunday=7,
            hour_thursday=7,
            hour_tuesday=7,
            hour_wednesday=7,
            id="cs-1",
            is_smart_charging_enabled=True,
            is_solar_charging_enabled=False,
            max_charge_limit=100,
            min_charge_limit=20,
        ),
        charge_state=ChargeState(
            battery_capacity=75.0,
            battery_level=80,
            charge_limit=100,
            charge_rate=11.0,
            charge_time_remaining=0,
            is_charging=False,
            is_fully_charged=True,
            is_plugged_in=True,
            last_updated=now,
            power_delivery_state=PowerDeliveryState.PLUGGED_IN_FINISHED,
            range=300,
        ),
        information=VehicleInformation(
            brand="Tesla", model="Model 3", vin="VIN123", year=2022
        ),
        interventions=[],
        is_reachable=True,
        last_seen=last_seen,
    )


@pytest.mark.parametrize("battery_capacity", [86.5, 0.0, None])
def test_enode_vehicle_battery_capacity_from_parsed_model(
    hass: HomeAssistant,
    battery_capacity: float | None,
) -> None:
    """Expose the reported capacity for a parsed vehicle even when unplugged."""
    from unittest.mock import MagicMock

    from homeassistant.const import UnitOfEnergy
    from python_frank_energie.models import EnodeVehicle, EnodeVehicles

    from custom_components.frank_energie.const import DATA_ENODE_VEHICLES
    from custom_components.frank_energie.sensor import (
        ENODE_VEHICLE_SENSOR_TYPES,
        EnodeVehicleSensor,
    )

    vehicle = _make_tesla_model_3(last_seen=datetime.now(UTC))
    assert isinstance(vehicle, EnodeVehicle)
    vehicle.charge_state.battery_capacity = battery_capacity
    vehicle.charge_state.battery_level = 94
    vehicle.charge_state.is_plugged_in = False

    coordinator = MagicMock()
    coordinator.config_entry.entry_id = "test_entry_id"
    coordinator.data = {DATA_ENODE_VEHICLES: EnodeVehicles(vehicles=[vehicle])}
    coordinator.last_update_success = True

    capacity_description = next(
        description
        for description in ENODE_VEHICLE_SENSOR_TYPES
        if description.key == "battery_capacity"
    )
    sensor = EnodeVehicleSensor(
        hass=hass,
        coordinator=coordinator,
        description=capacity_description,
        vehicle_data=vehicle,
        vehicle_index=0,
    )

    assert sensor.native_value == battery_capacity
    assert sensor.available is (battery_capacity is not None)
    assert sensor.unique_id == "frank_energie_veh_123_battery_capacity"
    assert (
        capacity_description.native_unit_of_measurement == UnitOfEnergy.KILO_WATT_HOUR
    )

    battery_level_description = next(
        description
        for description in ENODE_VEHICLE_SENSOR_TYPES
        if description.key == "battery_level"
    )
    assert battery_level_description.value_fn(vehicle) == 94

    charge_limit_description = next(
        description
        for description in ENODE_VEHICLE_SENSOR_TYPES
        if description.key == "charge_limit"
    )
    charge_limit_sensor = EnodeVehicleSensor(
        hass=hass,
        coordinator=coordinator,
        description=charge_limit_description,
        vehicle_data=vehicle,
        vehicle_index=0,
    )
    assert charge_limit_sensor.native_value == 100
    assert charge_limit_sensor.available is True
    assert charge_limit_sensor.unique_id == "frank_energie_veh_123_charge_limit"
    assert sensor.device_info.identifiers == inventory_device_identifiers(
        "test_entry_id", "vehicle", "veh_123"
    )
    assert sensor.device_info.name == "Tesla Model 3"


@pytest.mark.parametrize(
    ("charge_state", "expected_capacity"),
    [
        ({"batteryCapacity": 86.5}, 86.5),
        ({"batteryCapacity": None}, None),
        ({}, None),
        (None, None),
    ],
)
def test_enode_vehicle_battery_capacity_handles_nullable_raw_data(
    charge_state: dict[str, float | None] | None,
    expected_capacity: float | None,
) -> None:
    """Preserve dictionary compatibility and handle missing API charge values."""
    from custom_components.frank_energie.sensor import ENODE_VEHICLE_SENSOR_TYPES

    description = next(
        item for item in ENODE_VEHICLE_SENSOR_TYPES if item.key == "battery_capacity"
    )

    assert description.value_fn({"chargeState": charge_state}) == expected_capacity
    assert description.value_fn({}) is None


@pytest.mark.parametrize(
    "deadline",
    [None, datetime(2026, 11, 12, 8, 0, tzinfo=UTC)],
)
def test_enode_vehicle_deadline_is_available_when_unset_or_set(
    hass: HomeAssistant,
    deadline: datetime | None,
) -> None:
    """Keep a valid vehicle available when its optional deadline is unset."""
    from unittest.mock import MagicMock

    from python_frank_energie.models import EnodeVehicles

    from custom_components.frank_energie.const import DATA_ENODE_VEHICLES
    from custom_components.frank_energie.sensor import (
        ENODE_VEHICLE_SENSOR_TYPES,
        EnodeVehicleSensor,
    )

    vehicle = _make_tesla_model_3(last_seen=datetime(2026, 11, 11, 8, 0, tzinfo=UTC))
    calculated_deadline = datetime(2026, 11, 12, 6, 0, tzinfo=UTC)
    vehicle.charge_settings.deadline = deadline
    vehicle.charge_settings.calculated_deadline = calculated_deadline

    coordinator = MagicMock()
    coordinator.data = {DATA_ENODE_VEHICLES: EnodeVehicles(vehicles=[vehicle])}
    coordinator.last_update_success = True

    descriptions = {
        description.key: description for description in ENODE_VEHICLE_SENSOR_TYPES
    }
    deadline_sensor = EnodeVehicleSensor(
        hass, coordinator, descriptions["deadline"], vehicle, 0
    )
    calculated_sensor = EnodeVehicleSensor(
        hass, coordinator, descriptions["calculated_deadline"], vehicle, 0
    )

    assert deadline_sensor.native_value == deadline
    assert deadline_sensor.available is True
    assert deadline_sensor.unique_id == "frank_energie_veh_123_deadline"
    assert calculated_sensor.native_value == calculated_deadline
    assert calculated_sensor.available is True
    assert calculated_sensor.unique_id == "frank_energie_veh_123_calculated_deadline"


@pytest.mark.asyncio
async def test_authenticated_vehicle_deadline_exposes_unknown_in_home_assistant(
    hass: HomeAssistant,
) -> None:
    """Register authenticated vehicle sensors and verify their Home Assistant states."""
    from unittest.mock import MagicMock

    from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
    from homeassistant.const import STATE_UNKNOWN
    from pytest_homeassistant.common import MockEntityPlatform
    from python_frank_energie.models import EnodeVehicles

    from custom_components.frank_energie.const import DATA_ENODE_VEHICLES, DOMAIN
    from custom_components.frank_energie.sensor import (
        EnodeVehicleSensor,
        async_setup_entry,
    )

    config_entry = MockConfigEntry(domain=DOMAIN, unique_id="deadline_state_test")
    config_entry.add_to_hass(hass)

    runtime_data = MagicMock()
    coordinator_names = (
        "settings_coordinator",
        "price_coordinator",
        "battery_coordinator",
        "charger_coordinator",
        "pv_coordinator",
        "statistics_coordinator",
    )
    for coordinator_name in coordinator_names:
        coordinator = MagicMock()
        coordinator.data = {}
        coordinator.api.is_authenticated = False
        setattr(runtime_data, coordinator_name, coordinator)

    vehicle = _make_tesla_model_3(last_seen=datetime(2026, 11, 11, 8, 0, tzinfo=UTC))
    calculated_deadline = datetime(2026, 11, 12, 6, 0, tzinfo=UTC)
    vehicle.charge_settings.calculated_deadline = calculated_deadline
    vehicle_coordinator = MagicMock()
    vehicle_coordinator.config_entry = config_entry
    vehicle_coordinator.api.is_authenticated = True
    vehicle_coordinator.last_update_success = True
    vehicle_coordinator.data = {DATA_ENODE_VEHICLES: EnodeVehicles(vehicles=[vehicle])}
    runtime_data.vehicle_coordinator = vehicle_coordinator
    config_entry.runtime_data = runtime_data

    added_entities: list[SensorEntity] = []

    def _async_add_entities(
        entities: list[SensorEntity], update_before_add: bool = False
    ) -> None:
        """Collect entities using Home Assistant's platform callback signature."""
        added_entities.extend(entities)

    await async_setup_entry(hass, config_entry, _async_add_entities)
    deadline_sensor = next(
        entity
        for entity in added_entities
        if isinstance(entity, EnodeVehicleSensor)
        and entity.entity_description.key == "deadline"
    )
    calculated_sensor = next(
        entity
        for entity in added_entities
        if isinstance(entity, EnodeVehicleSensor)
        and entity.entity_description.key == "calculated_deadline"
    )

    platform = MockEntityPlatform(hass, domain=SENSOR_DOMAIN, platform_name=DOMAIN)
    platform.config_entry = config_entry
    await platform.async_add_entities([deadline_sensor, calculated_sensor])
    await hass.async_block_till_done()

    registry = entity_registry.async_get(hass)
    deadline_entity_id = registry.async_get_entity_id(
        SENSOR_DOMAIN, DOMAIN, deadline_sensor.unique_id
    )
    calculated_entity_id = registry.async_get_entity_id(
        SENSOR_DOMAIN, DOMAIN, calculated_sensor.unique_id
    )
    assert deadline_entity_id is not None
    assert calculated_entity_id is not None

    deadline_state = hass.states.get(deadline_entity_id)
    calculated_state = hass.states.get(calculated_entity_id)
    assert deadline_state is not None
    assert deadline_state.state == STATE_UNKNOWN
    assert calculated_state is not None
    assert datetime.fromisoformat(calculated_state.state) == calculated_deadline


@pytest.mark.parametrize(
    ("inventory_state", "last_update_success"),
    [
        ("missing", True),
        ("empty", True),
        ("different_vehicle", True),
        ("present", False),
    ],
)
def test_enode_vehicle_deadline_unavailable_without_current_vehicle_data(
    hass: HomeAssistant,
    inventory_state: str,
    last_update_success: bool,
) -> None:
    """Do not mask missing inventory or failed coordinator updates."""
    from unittest.mock import MagicMock

    from python_frank_energie.models import EnodeVehicles

    from custom_components.frank_energie.const import DATA_ENODE_VEHICLES
    from custom_components.frank_energie.sensor import (
        ENODE_VEHICLE_SENSOR_TYPES,
        EnodeVehicleSensor,
    )

    vehicle = _make_tesla_model_3(last_seen=datetime(2026, 11, 11, 8, 0, tzinfo=UTC))
    coordinator = MagicMock()
    coordinator.last_update_success = last_update_success
    if inventory_state == "missing":
        coordinator.data = {}
    elif inventory_state == "empty":
        coordinator.data = {DATA_ENODE_VEHICLES: EnodeVehicles(vehicles=[])}
    else:
        inventory_vehicle = _make_tesla_model_3(
            last_seen=datetime(2026, 11, 11, 8, 0, tzinfo=UTC)
        )
        if inventory_state == "different_vehicle":
            inventory_vehicle.id = "different_vehicle"
        coordinator.data = {
            DATA_ENODE_VEHICLES: EnodeVehicles(vehicles=[inventory_vehicle])
        }

    description = next(
        item for item in ENODE_VEHICLE_SENSOR_TYPES if item.key == "deadline"
    )
    sensor = EnodeVehicleSensor(hass, coordinator, description, vehicle, 0)

    assert sensor.available is False


def test_enode_vehicle_deadline_is_independent_for_multiple_vehicles(
    hass: HomeAssistant,
) -> None:
    """Do not use another vehicle's explicit departure deadline."""
    from unittest.mock import MagicMock

    from python_frank_energie.models import EnodeVehicles

    from custom_components.frank_energie.const import DATA_ENODE_VEHICLES
    from custom_components.frank_energie.sensor import (
        ENODE_VEHICLE_SENSOR_TYPES,
        EnodeVehicleSensor,
    )

    last_seen = datetime(2026, 11, 11, 8, 0, tzinfo=UTC)
    first_vehicle = _make_tesla_model_3(last_seen=last_seen)
    second_vehicle = _make_tesla_model_3(last_seen=last_seen)
    second_vehicle.id = "veh_456"
    second_vehicle.charge_settings.deadline = datetime(2026, 11, 12, 9, 0, tzinfo=UTC)

    coordinator = MagicMock()
    coordinator.data = {
        DATA_ENODE_VEHICLES: EnodeVehicles(vehicles=[first_vehicle, second_vehicle])
    }
    coordinator.last_update_success = True

    description = next(
        item for item in ENODE_VEHICLE_SENSOR_TYPES if item.key == "deadline"
    )
    first_sensor = EnodeVehicleSensor(hass, coordinator, description, first_vehicle, 0)
    second_sensor = EnodeVehicleSensor(
        hass, coordinator, description, second_vehicle, 1
    )

    assert first_sensor.native_value is None
    assert first_sensor.available is True
    assert second_sensor.native_value == second_vehicle.charge_settings.deadline
    assert second_sensor.available is True
    assert first_sensor.unique_id == "frank_energie_veh_123_deadline"
    assert second_sensor.unique_id == "frank_energie_veh_456_deadline"


@pytest.mark.parametrize("valid_record_first", [False, True])
@pytest.mark.parametrize(
    "incomplete_record",
    [
        pytest.param({"id": "veh_123"}, id="missing-charge-settings"),
        pytest.param(
            {"id": "veh_123", "chargeSettings": {}}, id="empty-charge-settings"
        ),
    ],
)
def test_enode_vehicle_deadline_uses_first_matching_record(
    hass: HomeAssistant,
    valid_record_first: bool,
    incomplete_record: dict[str, object],
) -> None:
    """Use the same first vehicle record for value and availability checks."""
    from unittest.mock import MagicMock

    from custom_components.frank_energie.const import DATA_ENODE_VEHICLES
    from custom_components.frank_energie.sensor import (
        ENODE_VEHICLE_SENSOR_TYPES,
        EnodeVehicleSensor,
    )

    vehicle = _make_tesla_model_3(last_seen=datetime(2026, 11, 11, 8, 0, tzinfo=UTC))
    records = (
        [vehicle, incomplete_record]
        if valid_record_first
        else [incomplete_record, vehicle]
    )
    inventory = MagicMock()
    inventory.vehicles = records
    coordinator = MagicMock()
    coordinator.data = {DATA_ENODE_VEHICLES: inventory}
    coordinator.last_update_success = True

    description = next(
        item for item in ENODE_VEHICLE_SENSOR_TYPES if item.key == "deadline"
    )
    sensor = EnodeVehicleSensor(hass, coordinator, description, vehicle, 0)

    assert sensor.native_value is None
    assert sensor.available is valid_record_first
    assert sensor.unique_id == "frank_energie_veh_123_deadline"


def test_enode_vehicle_available_does_not_crash_without_available_fn(
    hass: HomeAssistant,
) -> None:
    """Test that EnodeVehicleSensor.available handles descriptions with no available_fn."""
    from unittest.mock import MagicMock

    from custom_components.frank_energie.const import DATA_ENODE_VEHICLES
    from custom_components.frank_energie.sensor import (
        ENODE_VEHICLE_SENSOR_TYPES,
        EnodeVehicleSensor,
    )

    vehicle = _make_tesla_model_3(last_seen=dt.utcnow())
    vehicles_obj = MagicMock()
    vehicles_obj.vehicles = [vehicle]

    coordinator = MagicMock()
    coordinator.data = {DATA_ENODE_VEHICLES: vehicles_obj}

    for description in ENODE_VEHICLE_SENSOR_TYPES:
        sensor = EnodeVehicleSensor(
            hass=hass,
            coordinator=coordinator,
            description=description,
            vehicle_data=vehicle,
            vehicle_index=0,
        )
        assert sensor.available in (True, False)

    battery_level_desc = next(
        d for d in ENODE_VEHICLE_SENSOR_TYPES if d.key == "battery_level"
    )
    assert battery_level_desc.available_fn is None
    battery_level_sensor = EnodeVehicleSensor(
        hass=hass,
        coordinator=coordinator,
        description=battery_level_desc,
        vehicle_data=vehicle,
        vehicle_index=0,
    )
    assert battery_level_sensor.available is True


def test_enode_vehicle_last_seen_handles_already_parsed_datetime(
    hass: HomeAssistant,
) -> None:
    """Test that the last_seen sensor returns the datetime unchanged when EnodeVehicle.last_seen is already parsed."""
    from unittest.mock import MagicMock

    from custom_components.frank_energie.const import DATA_ENODE_VEHICLES
    from custom_components.frank_energie.sensor import (
        ENODE_VEHICLE_SENSOR_TYPES,
        EnodeVehicleSensor,
    )

    last_seen = dt.utcnow()
    vehicle = _make_tesla_model_3(last_seen=last_seen)
    vehicles_obj = MagicMock()
    vehicles_obj.vehicles = [vehicle]

    coordinator = MagicMock()
    coordinator.data = {DATA_ENODE_VEHICLES: vehicles_obj}

    last_seen_description = next(
        d for d in ENODE_VEHICLE_SENSOR_TYPES if d.key == "last_seen"
    )
    sensor = EnodeVehicleSensor(
        hass=hass,
        coordinator=coordinator,
        description=last_seen_description,
        vehicle_data=vehicle,
        vehicle_index=0,
    )

    assert sensor.native_value == last_seen


def test_calculate_market_percent_tax() -> None:
    """Test the _calculate_market_percent_tax helper function under various pricing scenarios."""
    from unittest.mock import MagicMock
    from custom_components.frank_energie.sensor import _calculate_market_percent_tax

    # Case 1: None/empty inputs
    assert _calculate_market_percent_tax(None) is None

    # Case 2: Current hour is present and non-zero
    current_hour = MagicMock()
    current_hour.market_price = 0.10
    current_hour.market_price_tax = 0.021

    price_data = MagicMock()
    price_data.current_hour = current_hour
    price_data.all = [current_hour]

    assert _calculate_market_percent_tax(price_data) == pytest.approx(21.0)

    # Case 3: Current hour has price 0, but other hours are non-zero
    zero_hour = MagicMock()
    zero_hour.market_price = 0.0
    zero_hour.market_price_tax = 0.0

    other_hour = MagicMock()
    other_hour.market_price = 0.20
    other_hour.market_price_tax = 0.042

    price_data_fallback = MagicMock()
    price_data_fallback.current_hour = zero_hour
    price_data_fallback.all = [zero_hour, other_hour]

    assert _calculate_market_percent_tax(price_data_fallback) == pytest.approx(21.0)

    # Case 4: Negative prices (should calculate correctly)
    negative_hour = MagicMock()
    negative_hour.market_price = -0.05
    negative_hour.market_price_tax = -0.0105

    price_data_neg = MagicMock()
    price_data_neg.current_hour = negative_hour
    price_data_neg.all = [negative_hour]

    assert _calculate_market_percent_tax(price_data_neg) == pytest.approx(21.0)

    # Case 5: All hours are zero
    price_data_all_zero = MagicMock()
    price_data_all_zero.current_hour = zero_hour
    price_data_all_zero.all = [zero_hour, zero_hour]

    assert _calculate_market_percent_tax(price_data_all_zero) == pytest.approx(0.0)


@pytest.mark.parametrize(
    ("rows", "amount", "expected_status", "expected"),
    [
        ([], 0.0, "missing", None),
        ([("2026-12-30", 5.0, "complete_final")], 5.0, "unavailable", None),
        ([("2026-12-31", 1.0, "complete_final")], None, "complete_final", None),
        ([("2026-12-31", 0.0, "pending")], 0.0, "pending", None),
        ([("2026-12-31", 0.0, "complete_final")], 0.0, "complete_final", 0.0),
        ([("2026-12-31", 4.0, "completed")], 4.0, "completed", None),
        (
            [("2026-12-31", 1.5, "complete_final"), ("2026-12-31", None, "completed")],
            1.5,
            "completed",
            None,
        ),
        (
            [
                ("2026-12-31", 1.5, "complete_final"),
                ("2026-12-31", 2.5, "complete_final"),
            ],
            3.9999,
            "complete_final",
            3.9999,
        ),
    ],
)
def test_yesterday_battery_result(
    rows: list[tuple[str, float | None, str]],
    amount: float | None,
    expected_status: str,
    expected: float | None,
) -> None:
    """Use the unrounded one-day result only when all matching rows are final."""
    from types import SimpleNamespace
    from custom_components.frank_energie.battery_daily import DailyResult

    data = SimpleNamespace(
        device_id="battery",
        period_start_date="2026-12-31",
        period_end_date="2026-12-31",
        period_result=amount,
        sessions=[
            SimpleNamespace(date=day, result=result, status=status)
            for day, result, status in rows
        ],
    )
    snapshot = DailyResult.from_report(date(2026, 12, 31), "battery", data)
    assert snapshot.status == expected_status
    value = snapshot.amounts["result"] if snapshot.amounts is not None else None
    if expected is None:
        assert value is None
    else:
        assert value == pytest.approx(expected)


def _pv_sensor_description(key: str) -> object:
    """Return the PV_SENSORS entity description with the given key."""
    from custom_components.frank_energie.sensor import PV_SENSORS

    return next(d for d in PV_SENSORS if d.key == key)


def _assert_enum_options_cover_domain_and_translations(
    description: object, enum_cls: type
) -> None:
    """Assert an ENUM sensor's ``options`` cover every value of ``enum_cls``
    and have a matching shipped strings.json translation.

    Shared by the PV and battery-strategy regression guards below: both bugs
    were the same shape - python-frank-energie added
    an enum member, but a sensor's ``options`` list (and/or the translation
    files) lagged behind, which trips Home Assistant's SensorEntity ENUM
    validation ("not in the list of options provided") and leaves the sensor
    unavailable. ``options`` is allowed to run *ahead* of the currently pinned
    library (forward-compat for an unreleased value), but must never lag it,
    and every option must be translated.
    """
    import json
    from pathlib import Path

    strings = json.loads(
        Path(__file__)
        .parents[1]
        .joinpath("custom_components/frank_energie/strings.json")
        .read_text(encoding="utf-8")
    )
    state_strings = strings["entity"]["sensor"][description.translation_key]["state"]

    options = set(description.options or ())
    enum_values = {member.value.lower() for member in enum_cls}
    translated = set(state_strings)

    assert enum_values <= options, f"options missing {enum_values - options}"
    assert options == translated, (
        f"options vs strings.json state mismatch {options ^ translated}"
    )


@pytest.mark.parametrize(
    ("sensor_key", "enum_cls"),
    [
        ("operational_status", SmartPvOperationalStatus),
        ("steering_status", SmartPvSteeringStatus),
    ],
)
def test_pv_enum_sensor_options_cover_domain_and_translations(
    sensor_key: str, enum_cls: type[SmartPvOperationalStatus | SmartPvSteeringStatus]
) -> None:
    """PV ENUM sensor options must cover every python-frank-energie status value
    and have a matching shipped strings.json translation."""
    _assert_enum_options_cover_domain_and_translations(
        _pv_sensor_description(sensor_key), enum_cls
    )


async def _register_sensor_and_get_state(
    hass: HomeAssistant, build_sensor: Callable[[MockConfigEntry], SensorEntity]
) -> str | None:
    """Register a sensor entity (built by ``build_sensor``) on a real entity
    platform and return the state Home Assistant computed for it - running
    the real SensorEntity validation (including ENUM ``options`` validation)
    rather than a hand-rolled stand-in for it."""
    from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
    from pytest_homeassistant.common import MockEntityPlatform

    from custom_components.frank_energie.const import DOMAIN

    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    platform = MockEntityPlatform(hass, domain=SENSOR_DOMAIN, platform_name=DOMAIN)
    platform.config_entry = entry

    sensor = build_sensor(entry)
    await platform.async_add_entities([sensor])

    state = hass.states.get(sensor.entity_id)
    return state.state if state else None


async def _pv_steering_status_state(
    hass: HomeAssistant, coordinator_data: dict[str, object]
) -> str | None:
    """Register the PV steering_status sensor on a real entity platform and
    return the state Home Assistant computed for it (running the real
    SensorEntity ENUM ``options`` validation)."""
    from unittest.mock import MagicMock

    from custom_components.frank_energie.sensor import FrankEnergiePvSensor

    coordinator = MagicMock()
    coordinator.data = coordinator_data
    coordinator.last_update_success = True
    coordinator.get_pv_system_metadata.return_value = {
        "brand": "SolarEdge",
        "model": "SE3000",
        "display_name": "Roof",
        "serial_number": "SN1",
    }

    return await _register_sensor_and_get_state(
        hass,
        lambda _entry: FrankEnergiePvSensor(
            coordinator, "pv_1", _pv_sensor_description("steering_status")
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", list(SmartPvSteeringStatus))
async def test_pv_steering_status_summary_path_passes_ha_enum_validation(
    hass: HomeAssistant, status: SmartPvSteeringStatus
) -> None:
    """Every real SmartPvSteeringStatus from the summary endpoint yields a state
    Home Assistant's ENUM ``options`` validation accepts (issue #277)."""
    from python_frank_energie.domain import SmartPvOperationalStatus
    from python_frank_energie.models import SmartPvSystemSummary

    from custom_components.frank_energie.const import DATA_PV_SUMMARY

    summary = SmartPvSystemSummary(
        operational_status=SmartPvOperationalStatus.OPERATIONAL,
        operational_status_timestamp=None,
        steering_status=status,
        total_bonus=None,
        total_result=None,
    )
    state = await _pv_steering_status_state(hass, {DATA_PV_SUMMARY: {"pv_1": summary}})
    assert state == status.value.lower()


@pytest.mark.asyncio
async def test_pv_steering_status_inactive_passes_ha_enum_validation(
    hass: HomeAssistant,
) -> None:
    """``INACTIVE`` (issue #277) must be an accepted sensor option even when the
    pinned python-frank-energie release does not know it yet - fed as a raw
    string so the check is independent of the installed library version."""
    from types import SimpleNamespace

    from custom_components.frank_energie.const import DATA_PV_SUMMARY

    state = await _pv_steering_status_state(
        hass, {DATA_PV_SUMMARY: {"pv_1": SimpleNamespace(steering_status="INACTIVE")}}
    )
    assert state == "inactive"


@pytest.mark.asyncio
async def test_pv_steering_status_systems_fallback_passes_ha_enum_validation(
    hass: HomeAssistant,
) -> None:
    """When the summary endpoint has no entry for a system, native_value falls
    back to the systems list; that value must also pass HA's ENUM validation
    (regression: the fallback returned the raw enum whose str() is ``ACTIVE``,
    never present in the lowercase ``options``)."""
    from unittest.mock import MagicMock

    from custom_components.frank_energie.const import DATA_PV_SYSTEMS

    pv_system = MagicMock()
    pv_system.id = "pv_1"
    pv_system.steering_status = SmartPvSteeringStatus.ACTIVE
    systems_obj = MagicMock()
    systems_obj.systems = [pv_system]

    state = await _pv_steering_status_state(hass, {DATA_PV_SYSTEMS: systems_obj})
    assert state == "active"


def test_removed_battery_session_device_id_stays_available_as_attribute() -> None:
    """Remove the Device ID entity without losing session identification data."""
    from types import SimpleNamespace

    from custom_components.frank_energie.sensor import (
        BATTERY_SESSION_SENSOR_DESCRIPTIONS,
    )

    descriptions = {
        description.key: description
        for description in BATTERY_SESSION_SENSOR_DESCRIPTIONS
    }
    assert "device_id" not in descriptions
    assert "period_total_result" in descriptions
    assert "period_start_date" in descriptions

    session_data = SimpleNamespace(
        device_id="battery_example",
        sessions=[],
        period_start_date=None,
        period_end_date=None,
        period_trade_index=None,
        period_trading_result=None,
        period_total_result=None,
        period_imbalance_result=None,
        period_epex_result=None,
        period_frank_slim=None,
    )
    attributes = descriptions["period_total_result"].attr_fn(session_data)
    assert attributes["device_id"] == "battery_example"


def test_legacy_battery_device_id_cleanup_is_entry_scoped(
    hass: HomeAssistant,
) -> None:
    """Remove only legacy device ID entities from the configured batteries."""
    from custom_components.frank_energie.sensor import (
        _async_remove_legacy_battery_device_id_entities,
    )

    config_entry = MockConfigEntry(
        domain=const.DOMAIN, unique_id="battery_device_id_cleanup"
    )
    config_entry.add_to_hass(hass)
    other_entry = MockConfigEntry(
        domain=const.DOMAIN, unique_id="other_battery_device_id_cleanup"
    )
    other_entry.add_to_hass(hass)

    registry = entity_registry.async_get(hass)
    deprecated = registry.async_get_or_create(
        "sensor",
        const.DOMAIN,
        "battery_one_device_id",
        config_entry=config_entry,
    )
    retained_session = registry.async_get_or_create(
        "sensor",
        const.DOMAIN,
        "battery_one_period_total_result",
        config_entry=config_entry,
    )
    retained_unlisted = registry.async_get_or_create(
        "sensor",
        const.DOMAIN,
        "battery_extra_device_id",
        config_entry=config_entry,
    )
    retained_other_entry = registry.async_get_or_create(
        "sensor",
        const.DOMAIN,
        "battery_two_device_id",
        config_entry=other_entry,
    )

    _async_remove_legacy_battery_device_id_entities(
        hass, config_entry, {"battery_one", "battery_two"}
    )

    assert registry.async_get(deprecated.entity_id) is None
    assert registry.async_get(retained_session.entity_id) is not None
    assert registry.async_get(retained_unlisted.entity_id) is not None
    assert registry.async_get(retained_other_entry.entity_id) is not None

    # Repeat startup cleanup to verify the removal is idempotent.
    _async_remove_legacy_battery_device_id_entities(
        hass, config_entry, {"battery_one", "battery_two"}
    )


def test_smart_battery_id_is_diagnostic_and_disabled_by_default() -> None:
    """Classify battery IDs as diagnostic without altering other battery sensors."""
    from types import SimpleNamespace

    from homeassistant.helpers.entity import EntityCategory

    from custom_components.frank_energie.sensor import (
        _build_single_smart_battery_descriptions,
    )

    battery = SimpleNamespace(
        id="battery_1",
        brand="Test",
        capacity=10.0,
        external_reference=None,
        max_charge_power=5.0,
        max_discharge_power=5.0,
        provider="Test",
        created_at=None,
        updated_at=None,
        settings=None,
        summary=None,
    )
    descriptions = {
        description.translation_key: description
        for description in _build_single_smart_battery_descriptions(battery)
    }

    battery_id_description = descriptions["battery_id"]
    assert battery_id_description.key == "smart_battery_id"
    assert battery_id_description.entity_category is EntityCategory.DIAGNOSTIC
    assert battery_id_description.entity_registry_enabled_default is False
    assert battery_id_description.icon == "mdi:fingerprint"
    assert descriptions["battery_brand"].entity_category is None


@pytest.mark.parametrize(
    ("capacity", "charge_level", "status", "expected"),
    [
        (10.0, 50.0, "status_idle", 5.0),
        (9.3, 72.6, "status_charging", 6.789),
        (10.0, 0.0, "status_idle", 0.0),
        (10.0, 100.0, "status_idle", 10.0),
        (None, 50.0, "status_idle", None),
        (10.0, None, "status_idle", None),
        (10.0, 50.0, "status_unreliable_data", None),
        (10.0, 50.0, "STATUS_UNRELIABLE_DATA", None),
        (10.0, -1.0, "status_idle", None),
        (10.0, 101.0, "status_idle", None),
        (-2.0, 50.0, "status_idle", None),
        (float("nan"), 50.0, "status_idle", None),
        (10.0, float("nan"), "status_idle", None),
        (float("inf"), 50.0, "status_idle", None),
        (True, 50.0, "status_idle", None),
    ],
)
def test_smart_battery_current_capacity_sensor(
    capacity: float | bool | None,
    charge_level: float | None,
    status: str,
    expected: float | None,
) -> None:
    """Use the reported battery capacity and the displayed percentage in kWh."""
    from types import SimpleNamespace

    from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
    from homeassistant.const import UnitOfEnergy

    from custom_components.frank_energie.const import DATA_BATTERIES
    from custom_components.frank_energie.sensor import (
        _build_single_smart_battery_descriptions,
    )

    battery = SimpleNamespace(
        id="battery_1",
        brand="Test",
        capacity=capacity,
        external_reference=None,
        max_charge_power=5.0,
        max_discharge_power=5.0,
        provider="Test",
        created_at=None,
        updated_at=None,
        settings=None,
        summary=SimpleNamespace(
            last_known_state_of_charge=charge_level,
            last_known_status=status,
        ),
    )
    descriptions = {
        description.translation_key: description
        for description in _build_single_smart_battery_descriptions(battery)
    }
    current = descriptions["battery_current_capacity"]

    assert current.key == "smart_battery_current_capacity"
    assert current.native_unit_of_measurement == UnitOfEnergy.KILO_WATT_HOUR
    assert current.device_class is SensorDeviceClass.ENERGY_STORAGE
    assert current.state_class is SensorStateClass.MEASUREMENT
    assert current.entity_category is None
    assert current.icon == "mdi:battery"
    assert current.entity_registry_enabled_default is True
    data = {DATA_BATTERIES: SimpleNamespace(batteries=[battery])}
    actual = current.value_fn(data)
    if expected is None:
        assert actual is None
    else:
        assert actual == pytest.approx(expected)


def test_smart_battery_current_capacity_uses_its_own_battery() -> None:
    """Calculate each device from its own charge level and total capacity."""
    from types import SimpleNamespace

    from custom_components.frank_energie.const import DATA_BATTERIES
    from custom_components.frank_energie.sensor import (
        _build_single_smart_battery_descriptions,
    )

    def make_battery(
        battery_id: str, capacity: float, charge_level: float
    ) -> SimpleNamespace:
        """Create a distinct Smart Battery record for index-isolation checks."""
        return SimpleNamespace(
            id=battery_id,
            brand="Test",
            capacity=capacity,
            external_reference=None,
            max_charge_power=5.0,
            max_discharge_power=5.0,
            provider="Test",
            created_at=None,
            updated_at=None,
            settings=None,
            summary=SimpleNamespace(
                last_known_state_of_charge=charge_level,
                last_known_status="status_idle",
            ),
        )

    batteries = [
        make_battery("battery_first", 10.0, 20.0),
        make_battery("battery_second", 8.0, 75.0),
    ]
    data = {DATA_BATTERIES: SimpleNamespace(batteries=batteries)}

    for index, expected in enumerate((2.0, 6.0)):
        description = next(
            item
            for item in _build_single_smart_battery_descriptions(batteries[index])
            if item.translation_key == "battery_current_capacity"
        )
        assert description.key == "smart_battery_current_capacity"
        assert description.value_fn(data) == pytest.approx(expected)
        reordered = {
            DATA_BATTERIES: SimpleNamespace(batteries=list(reversed(batteries)))
        }
        assert description.value_fn(reordered) == pytest.approx(expected)
        removed = {DATA_BATTERIES: SimpleNamespace(batteries=[batteries[1 - index]])}
        assert description.value_fn(removed) is None


@pytest.mark.parametrize(
    ("battery_values", "expected"),
    [
        ([(10.0, 50.0, "status_idle")], 5.0),
        (
            [(10.0, 50.0, "status_idle"), (8.0, 75.0, "status_charging")],
            11.0,
        ),
        ([(9.3, 72.6, "status_idle"), (5.0, 20.0, "status_idle")], 7.789),
        ([(10.0, 0.0, "status_idle"), (8.0, 0.0, "status_idle")], 0.0),
        ([(10.0, 100.0, "status_idle"), (8.0, 100.0, "status_idle")], 18.0),
        ([], None),
        ([(10.0, 50.0, "status_idle"), (8.0, None, "status_idle")], None),
        ([(10.0, 50.0, "status_idle"), (None, 75.0, "status_idle")], None),
        (
            [(10.0, 50.0, "status_idle"), (8.0, 75.0, "status_unreliable_data")],
            None,
        ),
        ([(10.0, 50.0, "status_idle"), (8.0, -1.0, "status_idle")], None),
        ([(10.0, 50.0, "status_idle"), (8.0, float("nan"), "status_idle")], None),
    ],
)
def test_batteries_service_current_capacity(
    battery_values: list[tuple[float | None, float | None, str]],
    expected: float | None,
) -> None:
    """Sum individual battery stored energy, never reporting a partial total."""
    from types import SimpleNamespace

    from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
    from homeassistant.const import UnitOfEnergy

    from custom_components.frank_energie.const import (
        DATA_BATTERIES,
        SERVICE_NAME_BATTERIES,
    )
    from custom_components.frank_energie.sensor import (
        _build_aggregated_smart_batteries_descriptions,
        _build_single_smart_battery_descriptions,
    )

    batteries = [
        SimpleNamespace(
            id=f"battery_{index}",
            brand="Test",
            capacity=capacity,
            external_reference=None,
            max_charge_power=5.0,
            max_discharge_power=5.0,
            provider="Test",
            created_at=None,
            updated_at=None,
            settings=None,
            summary=SimpleNamespace(
                last_known_state_of_charge=charge_level,
                last_known_status=status,
            ),
        )
        for index, (capacity, charge_level, status) in enumerate(battery_values)
    ]
    data = {DATA_BATTERIES: SimpleNamespace(batteries=batteries)}
    description = next(
        item
        for item in _build_aggregated_smart_batteries_descriptions()
        if item.key == "total_current_capacity"
    )
    assert description.translation_key == "total_current_capacity"
    assert description.service_name == SERVICE_NAME_BATTERIES
    assert description.device_class is SensorDeviceClass.ENERGY_STORAGE
    assert description.state_class is SensorStateClass.MEASUREMENT
    assert description.native_unit_of_measurement == UnitOfEnergy.KILO_WATT_HOUR
    assert description.suggested_display_precision == 2
    assert description.entity_category is None
    assert description.icon == "mdi:battery"
    assert description.entity_registry_enabled_default is True

    actual = description.value_fn(data)
    if expected is None:
        assert actual is None
    else:
        assert actual == pytest.approx(expected)
        individual_total = sum(
            next(
                item
                for item in _build_single_smart_battery_descriptions(battery)
                if item.translation_key == "battery_current_capacity"
            ).value_fn(data)
            for battery in batteries
        )
        assert actual == pytest.approx(individual_total)


def test_batteries_service_current_capacity_without_inventory() -> None:
    """A missing battery resource must not report a fabricated zero total."""
    from custom_components.frank_energie.sensor import (
        _build_aggregated_smart_batteries_descriptions,
    )

    current = next(
        item
        for item in _build_aggregated_smart_batteries_descriptions()
        if item.key == "total_current_capacity"
    )
    assert current.value_fn({}) is None


def _battery_strategy_sensor_description() -> object:
    """Return the smart_battery imbalance_trading_strategy entity description
    built by ``_build_single_smart_battery_descriptions``."""
    from types import SimpleNamespace

    from python_frank_energie.models import SmartBatterySettings

    from custom_components.frank_energie.sensor import (
        _build_single_smart_battery_descriptions,
    )

    battery = SimpleNamespace(
        id="battery_1",
        brand="AlphaESS",
        capacity=9.3,
        external_reference="ext-1",
        max_charge_power=5.0,
        max_discharge_power=5.0,
        provider="AlphaESS",
        created_at=None,
        updated_at=None,
        settings=SmartBatterySettings(),
        summary=None,
    )
    descriptions = _build_single_smart_battery_descriptions(battery)
    return next(
        d for d in descriptions if d.key == "smart_battery_imbalance_trading_strategy"
    )


def test_battery_strategy_sensor_options_cover_domain_and_translations() -> None:
    """Battery imbalance-trading-strategy ENUM sensor options must cover every
    python-frank-energie SmartBatteryImbalanceStrategy value and have a
    matching shipped strings.json translation.

    Regression guard: the API started returning the 'standard' strategy
    value, but the sensor's ``options`` list - hardcoded separately
    from (and out of sync with) BATTERY_STRATEGY_OPTIONS, which the select
    entity already used - was missing it. That trips Home Assistant's
    SensorEntity ENUM validation ("not in the list of options provided") and,
    because the resulting exception breaks the coordinator listener update,
    leaves every entity sharing that coordinator unavailable.
    """
    _assert_enum_options_cover_domain_and_translations(
        _battery_strategy_sensor_description(), SmartBatteryImbalanceStrategy
    )


async def _battery_strategy_sensor_state(
    hass: HomeAssistant,
    strategy: SmartBatteryImbalanceStrategy,
    *,
    trading_algorithm: SmartBatteryTradingAlgorithm | None = None,
) -> str | None:
    """Register the smart_battery imbalance_trading_strategy sensor on a real
    entity platform and return the state Home Assistant computed for it
    (running the real SensorEntity ENUM ``options`` validation)."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from python_frank_energie.models import SmartBatterySettings

    from custom_components.frank_energie.const import DATA_BATTERIES
    from custom_components.frank_energie.sensor import FrankEnergieSmartBatterySensor

    battery = SimpleNamespace(
        id="battery_1",
        settings=SmartBatterySettings(
            imbalance_trading_strategy=strategy,
            trading_algorithm=trading_algorithm,
        ),
    )
    coordinator = MagicMock()
    coordinator.data = {DATA_BATTERIES: SimpleNamespace(batteries=[battery])}
    coordinator.last_update_success = True

    return await _register_sensor_and_get_state(
        hass,
        lambda entry: FrankEnergieSmartBatterySensor(
            coordinator,
            _battery_strategy_sensor_description(),
            entry,
            battery_id="battery_1",
            battery_name="Battery 1",
            battery_brand="AlphaESS",
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", list(SmartBatteryImbalanceStrategy))
async def test_battery_strategy_sensor_passes_ha_enum_validation(
    hass: HomeAssistant, strategy: SmartBatteryImbalanceStrategy
) -> None:
    """Every real SmartBatteryImbalanceStrategy value - including 'standard' -
    yields a state Home Assistant's ENUM ``options``
    validation accepts."""
    state = await _battery_strategy_sensor_state(hass, strategy)
    assert state == strategy.value.lower()


@pytest.mark.asyncio
async def test_t3_algorithm_preserves_battery_strategy_enum_sensor(
    hass: HomeAssistant,
) -> None:
    """A T3 trading algorithm must not change Home Assistant strategy states."""
    state = await _battery_strategy_sensor_state(
        hass,
        SmartBatteryImbalanceStrategy.STANDARD,
        trading_algorithm=SmartBatteryTradingAlgorithm.T3,
    )

    assert state == "standard"
    assert "t3" not in _battery_strategy_sensor_description().options


def test_parse_contract_product_name() -> None:
    """Test parsing of Frank Energie contract product code components."""
    from custom_components.frank_energie.sensor import _parse_contract_product_name

    code = "b2c-e-dyn-qh-2024-jan-unknownpart"
    result = _parse_contract_product_name(code)
    assert result == {
        "b2c": "Particulier klantcontract (Business-to-Consumer)",
        "e": "Elektriciteit",
        "dyn": "Dynamisch energiecontract",
        "qh": "Kwartier-gebaseerde prijsvorming (Quarter-Hourly)",
        "2024": "Contractjaar 2024",
        "jan": "Startmaand: januari",
        "unknownpart": "Onbekend onderdeel",
    }

    # Verify uppercase month handling
    assert _parse_contract_product_name("DEC") == {"DEC": "Startmaand: december"}


@pytest.mark.parametrize("amount", (0.0, 24.5, -8.25))
def test_month_summary_zero_costs_from_real_sdk_parser(amount: float) -> None:
    """Keep zero and signed amounts across all existing monthly cost sensors."""
    from custom_components.frank_energie.sensor import SENSOR_TYPES

    summary = MonthSummary.from_dict(
        {
            "data": {
                "monthSummary": {
                    "_id": "synthetic-monthly-summary",
                    "actualCostsUntilLastMeterReadingDate": amount,
                    "expectedCostsUntilLastMeterReadingDate": amount,
                    "expectedCosts": amount,
                    "lastMeterReadingDate": "2026-11-12",
                    "meterReadingDayCompleteness": 0.5,
                    "gasExcluded": False,
                    "__typename": "MonthSummaryPayload",
                }
            }
        }
    )
    assert summary is not None
    data = {const.DATA_MONTH_SUMMARY: summary, const.DATA_INVOICES: None}
    descriptions = {desc.key: desc for desc in SENSOR_TYPES}

    for key in _MONTH_SUMMARY_COST_KEYS:
        assert descriptions[key].value_fn(data) is not None, key
    for key in (
        "actual_costs_until_last_meter_reading_date",
        "expected_costs_until_last_meter_reading_date",
        "expected_costs_this_month",
    ):
        assert descriptions[key].value_fn(data) == pytest.approx(amount)
    assert descriptions["difference_costs_until_last_meter_reading_date"].value_fn(
        data
    ) == pytest.approx(0.0)
    if amount == 0.0:
        for key in _MONTH_SUMMARY_COST_KEYS:
            assert descriptions[key].value_fn(data) == 0.0, key


def test_month_summary_null_forecast_remains_unknown_after_sdk_parsing() -> None:
    """A nullable forecast must not become a numeric zero in the integration."""
    from custom_components.frank_energie.sensor import SENSOR_TYPES

    summary = MonthSummary.from_dict(
        {
            "data": {
                "monthSummary": {
                    "_id": "synthetic-null-forecast",
                    "actualCostsUntilLastMeterReadingDate": 0.0,
                    "expectedCostsUntilLastMeterReadingDate": 0.0,
                    "expectedCosts": None,
                    "lastMeterReadingDate": "2026-11-12",
                    "meterReadingDayCompleteness": 1,
                    "gasExcluded": False,
                    "__typename": "MonthSummaryPayload",
                }
            }
        }
    )
    assert summary is not None
    descriptions = {desc.key: desc for desc in SENSOR_TYPES}
    data = {const.DATA_MONTH_SUMMARY: summary}
    assert descriptions["expected_costs_this_month"].value_fn(data) is None
    assert descriptions["expected_costs_per_day_this_month"].value_fn(data) is None
    assert (
        descriptions["actual_costs_until_last_meter_reading_date"].value_fn(data) == 0.0
    )


@pytest.mark.parametrize(
    "invalid_field",
    (
        "actualCostsUntilLastMeterReadingDate",
        "expectedCostsUntilLastMeterReadingDate",
    ),
)
def test_month_summary_sdk_rejects_missing_required_cost(
    invalid_field: str,
) -> None:
    """Check the real SDK parser does not coerce a required null amount to zero."""
    payload = {
        "_id": "synthetic-invalid-summary",
        "actualCostsUntilLastMeterReadingDate": 0.0,
        "expectedCostsUntilLastMeterReadingDate": 0.0,
        "expectedCosts": 0.0,
        "lastMeterReadingDate": "2026-11-12",
        "meterReadingDayCompleteness": 1,
        "gasExcluded": False,
        "__typename": "MonthSummaryPayload",
    }
    payload[invalid_field] = None

    with pytest.raises(RequestException):
        MonthSummary.from_dict({"data": {"monthSummary": payload}})


@pytest.mark.parametrize("invalid_amount", (None, "invalid", True, float("nan")))
def test_month_summary_invalid_values_do_not_become_zero(
    invalid_amount: object,
) -> None:
    """Treat absent, malformed, boolean and non-finite monetary values as unknown."""
    from types import SimpleNamespace

    from custom_components.frank_energie.sensor import SENSOR_TYPES

    descriptions = {desc.key: desc for desc in SENSOR_TYPES}
    summary = SimpleNamespace(
        actualCostsUntilLastMeterReadingDate=invalid_amount,
        expectedCostsUntilLastMeterReadingDate=invalid_amount,
        expectedCosts=invalid_amount,
        expectedCostsPerDay=invalid_amount,
        costs_per_day_till_now=invalid_amount,
        differenceUntilLastMeterReadingDate=invalid_amount,
        differenceUntilLastMeterReadingDateAvg=invalid_amount,
    )
    data = {const.DATA_MONTH_SUMMARY: summary}

    for key in _MONTH_SUMMARY_COST_KEYS:
        assert descriptions[key].value_fn(data) is None, key


@pytest.mark.parametrize("amount", (0.0, 15.25, -9.5))
def test_invoice_amounts_from_real_sdk_parser(amount: float) -> None:
    """Accept signed or zero invoice amounts while preserving period attributes."""
    from custom_components.frank_energie.sensor import SENSOR_TYPES

    current_year = dt.now().year
    invoice = Invoice.from_dict(
        {
            "id": "synthetic-invoice",
            "startDate": f"{current_year}-11-01T00:00:00+00:00",
            "periodDescription": f"November {current_year}",
            "totalAmount": amount,
        }
    )
    previous_invoice = Invoice.from_dict(
        {
            "id": "synthetic-previous-invoice",
            "startDate": f"{current_year - 1}-11-01T00:00:00+00:00",
            "periodDescription": f"November {current_year - 1}",
            "totalAmount": amount,
        }
    )
    assert invoice is not None
    assert previous_invoice is not None
    invoices = Invoices(
        previous_period_invoice=previous_invoice,
        current_period_invoice=invoice,
        upcoming_period_invoice=invoice,
        all_periods_invoices=[invoice, previous_invoice],
        total_costs_this_year=amount,
        total_costs_previous_year=amount,
    )
    descriptions = {desc.key: desc for desc in SENSOR_TYPES}
    data = {const.DATA_INVOICES: invoices, const.DATA_USER: None}
    for key in (
        "invoice_previous_period",
        "invoice_current_period",
        "invoice_upcoming_period",
        "costs_this_year",
        "costs_previous_year",
    ):
        assert descriptions[key].value_fn(data) == pytest.approx(amount), key
    assert descriptions["total_costs"].value_fn(data) == pytest.approx(2 * amount)
    assert descriptions["invoice_upcoming_period"].attr_fn(data)["Description"] == (
        f"November {current_year}"
    )


@pytest.mark.parametrize("invalid_amount", (None, "not-a-number"))
def test_sdk_invoice_parser_rejects_unverified_amount(
    invalid_amount: object,
) -> None:
    """Null and malformed upstream invoice amounts are not validated zeros."""
    with pytest.raises(RequestException):
        Invoice.from_dict(
            {
                "id": "synthetic-invalid-invoice",
                "startDate": "2026-11-01T00:00:00+00:00",
                "periodDescription": "November 2026",
                "totalAmount": invalid_amount,
            }
        )


def test_missing_invoices_and_invalid_period_amounts_remain_unknown() -> None:
    """An empty invoice collection or invalid invoice amount is not zero."""
    from types import SimpleNamespace

    from custom_components.frank_energie.sensor import SENSOR_TYPES

    descriptions = {desc.key: desc for desc in SENSOR_TYPES}
    data = {const.DATA_INVOICES: Invoices()}
    for key in (
        "invoice_previous_period",
        "invoice_current_period",
        "invoice_upcoming_period",
        "costs_this_year",
        "costs_previous_year",
        "total_costs",
    ):
        assert descriptions[key].value_fn(data) is None, key

    data[const.DATA_INVOICES] = SimpleNamespace(
        current_period_invoice=SimpleNamespace(TotalAmount=None)
    )
    assert descriptions["invoice_current_period"].value_fn(data) is None

    # A reported SDK aggregate defaults to zero if a year has no invoices;
    # the sensor must not mistake that default for a verified zero invoice.
    prior_year = dt.now().year - 2
    historical = Invoice.from_dict(
        {
            "id": "synthetic-historical-invoice",
            "startDate": f"{prior_year}-11-01T00:00:00+00:00",
            "periodDescription": f"November {prior_year}",
            "totalAmount": 5.0,
        }
    )
    assert historical is not None
    data[const.DATA_INVOICES] = Invoices(all_periods_invoices=[historical])
    assert descriptions["costs_this_year"].value_fn(data) is None
    assert descriptions["costs_previous_year"].value_fn(data) is None


@pytest.mark.parametrize("completeness", (0.0, 0.5, 1.0, None))
def test_month_summary_source_metadata_distinguishes_reading_and_fetch(
    completeness: float | None,
) -> None:
    """An older meter cutoff is valid, and fetch time must be independent."""
    from types import SimpleNamespace

    from custom_components.frank_energie.sensor import SENSOR_TYPES

    fetched_at = datetime(2026, 11, 13, 12, 2, 23, tzinfo=UTC)
    summary = SimpleNamespace(
        lastMeterReadingDate="2026-11-12",
        meterReadingDayCompleteness=completeness,
        expectedCosts=0.0,
    )
    description = next(
        desc for desc in SENSOR_TYPES if desc.key == "expected_costs_this_month"
    )
    data = {
        const.DATA_MONTH_SUMMARY: summary,
        const.DATA_MONTH_SUMMARY_FETCHED_AT: fetched_at,
        const.DATA_INVOICES: None,
    }
    assert description.value_fn(data) == 0.0
    attrs = description.attr_fn(data)
    assert attrs[const.ATTR_LAST_UPDATE] == "2026-11-12"
    assert attrs["last_meter_reading_date"] == "2026-11-12"
    assert attrs["source_updated_at"] == "2026-11-13T12:02:23+00:00"
    assert "period" not in attrs
    if completeness is None:
        assert "meter_reading_day_completeness" not in attrs
    else:
        assert attrs["meter_reading_day_completeness"] == completeness

    data[const.DATA_MONTH_SUMMARY_FETCHED_AT] = None
    assert "source_updated_at" not in description.attr_fn(data)


# --- Smart battery activity, connection and congestion sensors ----------------
#
# ``SmartBatterySummary.activity_status`` and friends exist only in newer
# python-frank-energie releases, so ``_build_single_smart_battery_descriptions``
# creates each sensor only when the installed client has its attribute. The
# builder below takes the supported fields as a parameter, so the value, enum
# validation and default-state tests run on every client version; only the gate
# test depends on the installed client, and it branches on the same check.

_BATTERY_SENSOR_CASES = [
    ("battery_activity_status", "activity_status", "CHARGING", "charging"),
    ("battery_activity_status", "activity_status", "DISCHARGING", "discharging"),
    ("battery_activity_status", "activity_status", "STANDBY", "standby"),
    ("battery_activity_status", "activity_status", "UNKNOWN", "unknown"),
    ("battery_activity_status", "activity_status", None, None),
    # A value the integration does not list becomes "unknown", never an
    # invalid enum state.
    ("battery_activity_status", "activity_status", "HIBERNATING", "unknown"),
    ("battery_connection_status", "connection_status", "CONNECTED", "connected"),
    (
        "battery_connection_status",
        "connection_status",
        "NO_RECENT_DATA",
        "no_recent_data",
    ),
    ("battery_connection_status", "connection_status", "OFFLINE", "offline"),
    ("battery_connection_status", "connection_status", "offline", "offline"),
    ("battery_connection_status", "connection_status", "UNKNOWN", "unknown"),
    ("battery_connection_status", "connection_status", None, None),
    ("battery_connection_status", "connection_status", "DISCONNECTED", "unknown"),
    (
        "battery_grid_congestion_status",
        "grid_congestion_status",
        "NOT_ENROLLED",
        "not_enrolled",
    ),
    (
        "battery_grid_congestion_status",
        "grid_congestion_status",
        "ENROLLED",
        "enrolled",
    ),
    ("battery_grid_congestion_status", "grid_congestion_status", "ACTIVE", "active"),
    ("battery_grid_congestion_status", "grid_congestion_status", "UNKNOWN", "unknown"),
    ("battery_grid_congestion_status", "grid_congestion_status", None, None),
]


def _battery_with_summary(**summary_fields: object) -> SimpleNamespace:
    """Build a battery whose summary carries ``summary_fields`` on top of defaults.

    Pass the summary attributes under test (for example ``activity_status``);
    leave one out to model a client or API that does not send it.
    """
    return SimpleNamespace(
        id="battery_1",
        brand="Test",
        capacity=10.0,
        external_reference=None,
        max_charge_power=5.0,
        max_discharge_power=5.0,
        provider="Test",
        created_at=None,
        updated_at=None,
        settings=None,
        summary=SimpleNamespace(
            last_known_state_of_charge=50,
            last_known_status="IDLE_SMART_HOME",
            last_update=None,
            total_result=0.0,
            **summary_fields,
        ),
    )


def _battery_status_descriptions() -> "dict[str, FrankEnergieEntityDescription]":
    """Build the three sensors, bypassing the client-version gate."""
    from custom_components.frank_energie import sensor

    return {
        description.translation_key: description
        for description in sensor._build_smart_battery_status_descriptions(
            "smart_battery",
            "battery_1",
            supported=frozenset(sensor._SMART_BATTERY_SUMMARY_ENUM_ATTRIBUTES),
        )
    }


def _battery_status_key(attribute: str) -> str:
    """Return the translation key the integration uses for a summary attribute."""
    from custom_components.frank_energie import sensor

    (description,) = sensor._build_smart_battery_status_descriptions(
        "smart_battery", "battery_1", supported=frozenset({attribute})
    )
    return description.translation_key


@pytest.mark.parametrize(
    ("translation_key", "attribute", "raw", "expected"), _BATTERY_SENSOR_CASES
)
def test_smart_battery_status_sensor_values(
    translation_key: str, attribute: str, raw: str | None, expected: str | None
) -> None:
    """The sensors lowercase the library value, keep an explicit UNKNOWN, report
    None when the API sent nothing, and map unlisted values to "unknown"."""
    from homeassistant.components.sensor import SensorDeviceClass

    battery = _battery_with_summary(**{attribute: raw})
    description = _battery_status_descriptions()[translation_key]

    assert description.device_class is SensorDeviceClass.ENUM
    assert "unknown" in description.options
    data = {const.DATA_BATTERIES: SimpleNamespace(batteries=[battery])}
    assert description.value_fn(data) == expected
    assert expected is None or expected in description.options


def test_smart_battery_status_sensors_tolerate_old_summary() -> None:
    """A summary without the new attributes yields None, not an AttributeError."""
    battery = _battery_with_summary()
    data = {const.DATA_BATTERIES: SimpleNamespace(batteries=[battery])}

    for translation_key, description in _battery_status_descriptions().items():
        assert description.value_fn(data) is None, translation_key


@pytest.mark.parametrize(
    "client_fields",
    [
        frozenset(),
        frozenset({"activity_status"}),
        frozenset({"activity_status", "connection_status"}),
        frozenset({"activity_status", "connection_status", "grid_congestion_status"}),
    ],
    ids=["old-client", "activity-only", "activity-and-connection", "full-client"],
)
def test_smart_battery_status_sensors_follow_client_support(
    monkeypatch: pytest.MonkeyPatch, client_fields: frozenset[str]
) -> None:
    """A sensor exists only when the client has its summary attribute.

    The supported fields are simulated, so the production gate is exercised on
    every installed client and not only on the one CI happens to install.
    """
    from custom_components.frank_energie import sensor

    monkeypatch.setattr(sensor, "_LIB_SUPPORTED_BATTERY_SUMMARY_FIELDS", client_fields)
    all_keys = {
        _battery_status_key(attribute)
        for attribute in sensor._SMART_BATTERY_SUMMARY_ENUM_ATTRIBUTES
    }

    created = {
        description.translation_key
        for description in sensor._build_single_smart_battery_descriptions(
            _battery_with_summary()
        )
        if description.translation_key in all_keys
    }

    # Absent, not permanently unavailable, for every missing attribute.
    assert created == {_battery_status_key(attribute) for attribute in client_fields}


def test_smart_battery_status_gate_matches_installed_client() -> None:
    """The real gate lists exactly the summary attributes the installed client has."""
    from python_frank_energie.models import SmartBatterySummary

    from custom_components.frank_energie import sensor

    assert sensor._LIB_SUPPORTED_BATTERY_SUMMARY_FIELDS == {
        attribute
        for attribute in sensor._SMART_BATTERY_SUMMARY_ENUM_ATTRIBUTES
        if hasattr(SmartBatterySummary, attribute)
    }


def test_smart_battery_grid_congestion_sensor_is_disabled_by_default() -> None:
    """Most batteries are not enrolled, so only the congestion sensor ships off."""
    descriptions = _battery_status_descriptions()

    assert (
        descriptions["battery_grid_congestion_status"].entity_registry_enabled_default
        is False
    )
    for key in ("battery_activity_status", "battery_connection_status"):
        assert descriptions[key].entity_registry_enabled_default is True


@pytest.mark.parametrize(
    ("translation_key", "attribute", "raw", "expected"), _BATTERY_SENSOR_CASES
)
async def test_smart_battery_status_sensors_pass_ha_enum_validation(
    hass: HomeAssistant,
    enable_custom_integrations,
    translation_key: str,
    attribute: str,
    raw: str | None,
    expected: str | None,
) -> None:
    """Adding the sensor to a real entity platform validates its state against
    ``options``: every value the library can produce is a valid enum state, and
    a missing value makes the entity unavailable rather than unknown."""
    from unittest.mock import MagicMock

    from pytest_homeassistant.common import MockEntityPlatform

    from custom_components.frank_energie.sensor import FrankEnergieSensor

    battery = _battery_with_summary(**{attribute: raw})
    # The congestion sensor ships disabled; a disabled entity has no state.
    description = replace(
        _battery_status_descriptions()[translation_key],
        entity_registry_enabled_default=True,
    )

    coordinator = MagicMock()
    coordinator.data = {const.DATA_BATTERIES: SimpleNamespace(batteries=[battery])}
    entry = MagicMock()
    entry.unique_id = "test_unique_id"
    entry.entry_id = "test_entry_id"

    sensor = FrankEnergieSensor(
        coordinator=coordinator, description=description, entry=entry
    )
    platform = MockEntityPlatform(hass, domain="sensor", platform_name=const.DOMAIN)
    await platform.async_add_entities([sensor])

    state = hass.states.get(sensor.entity_id)
    assert state is not None
    assert state.state == (expected if expected is not None else "unavailable")


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_smart_battery_connection_status_transitions(hass: HomeAssistant) -> None:
    """Preserve registered battery states, availability and identity across transitions."""
    from unittest.mock import MagicMock

    from pytest_homeassistant.common import MockEntityPlatform

    from custom_components.frank_energie.sensor import FrankEnergieSmartBatterySensor

    battery = _battery_with_summary(
        activity_status="STANDBY",
        connection_status="CONNECTED",
        grid_congestion_status="ENROLLED",
    )
    descriptions = _battery_status_descriptions()
    descriptions["battery_grid_congestion_status"] = replace(
        descriptions["battery_grid_congestion_status"],
        entity_registry_enabled_default=True,
    )
    entry = MockConfigEntry(domain=const.DOMAIN, unique_id="test_unique_id")
    entry.add_to_hass(hass)
    coordinator = MagicMock()
    coordinator.config_entry = entry
    coordinator.last_update_success = True
    coordinator.data = {const.DATA_BATTERIES: SimpleNamespace(batteries=[battery])}

    entities = {
        key: FrankEnergieSmartBatterySensor(
            coordinator=coordinator,
            description=description,
            entry=entry,
            battery_id=battery.id,
            battery_name="Test battery",
            battery_brand=battery.brand,
        )
        for key, description in descriptions.items()
    }
    platform = MockEntityPlatform(hass, domain="sensor", platform_name=const.DOMAIN)
    platform.config_entry = entry
    await platform.async_add_entities(list(entities.values()))
    identities = {
        key: (entity.entity_id, entity.unique_id) for key, entity in entities.items()
    }
    assert len({entity.entity_id for entity in entities.values()}) == 3

    for raw_status, expected in (
        ("CONNECTED", "connected"),
        ("OFFLINE", "offline"),
        ("NO_RECENT_DATA", "no_recent_data"),
        ("UNKNOWN", "unknown"),
        (None, "unavailable"),
        ("CONNECTED", "connected"),
    ):
        battery.summary.connection_status = raw_status
        expected_states = {
            "battery_connection_status": expected,
            "battery_activity_status": "standby",
            "battery_grid_congestion_status": "enrolled",
        }
        for key, entity in entities.items():
            entity.async_write_ha_state()
            state = hass.states.get(entity.entity_id)
            assert state is not None
            assert state.state == expected_states[key]
            assert entity.available is (expected_states[key] != "unavailable")
            expected_entity_id, expected_unique_id = identities[key]
            assert entity.entity_id == expected_entity_id
            assert entity.unique_id == expected_unique_id


def test_smart_battery_offline_from_installed_sdk() -> None:
    """Verify SDK model parsing and native connection state once released."""
    from python_frank_energie import domain

    connection_enum = getattr(domain, "SmartBatteryConnectionStatus", None)
    if connection_enum is None:
        pytest.skip("the installed client has no SmartBatteryConnectionStatus yet")

    battery = _battery_with_summary()
    battery.summary = SmartBatterySummary.from_dict(
        {
            "lastKnownStateOfCharge": 50,
            "lastKnownStatus": "IDLE_SMART_HOME",
            "lastUpdate": "2026-11-24T12:00:00Z",
            "totalResult": 0.0,
            "activityStatus": "STANDBY",
            "status": "OFFLINE",
            "gridCongestionStatus": "ENROLLED",
        }
    )
    assert battery.summary.connection_status is connection_enum.OFFLINE
    data = {const.DATA_BATTERIES: SimpleNamespace(batteries=[battery])}
    descriptions = _battery_status_descriptions()
    assert descriptions["battery_connection_status"].value_fn(data) == "offline"
    assert descriptions["battery_activity_status"].value_fn(data) == "standby"
    assert descriptions["battery_grid_congestion_status"].value_fn(data) == "enrolled"
    assert battery.summary.last_known_status is SmartBatteryStatus.IDLE_SMART_HOME


_LIBRARY_STATUS_ENUM_OPTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("SmartBatteryActivityStatus", const.SMART_BATTERY_ACTIVITY_STATUSES),
    ("SmartBatteryConnectionStatus", const.SMART_BATTERY_CONNECTION_STATUSES),
    ("SmartBatteryGridCongestionStatus", const.SMART_BATTERY_GRID_CONGESTION_STATUSES),
)


@pytest.mark.parametrize(
    ("enum_name", "options"),
    [
        pytest.param(name, options, id=name)
        for name, options in _LIBRARY_STATUS_ENUM_OPTIONS
    ],
)
def test_every_library_status_member_is_a_listed_sensor_option(
    enum_name: str, options: tuple[str, ...]
) -> None:
    """Require exact sensor option parity with the installed SDK enum."""
    from python_frank_energie import domain

    enum_cls = getattr(domain, enum_name, None)
    if enum_cls is None:
        pytest.skip(f"the installed client has no {enum_name} yet")

    assert {member.value.lower() for member in enum_cls} == set(options)


def test_smart_battery_status_sensor_translations_ship() -> None:
    """Live and historical battery states use the same labels in every locale."""
    import json

    base = Path(const.__file__).parent
    for path in [
        base / "strings.json",
        *sorted((base / "translations").glob("*.json")),
    ]:
        sensors = json.loads(path.read_text(encoding="utf-8"))["entity"]["sensor"]
        for key, options in (
            ("battery_activity_status", const.SMART_BATTERY_ACTIVITY_STATUSES),
            ("battery_connection_status", const.SMART_BATTERY_CONNECTION_STATUSES),
            (
                "battery_grid_congestion_status",
                const.SMART_BATTERY_GRID_CONGESTION_STATUSES,
            ),
        ):
            assert sensors[key]["name"], (path.name, key)
            assert set(sensors[key]["state"]) == set(options), (path.name, key)

        steering = sensors["battery_status"]
        expected_name = "Statut" if path.stem in {"fr", "fr-BE"} else "Status"
        assert steering["name"] == expected_name, path.name
        attributes = steering["state_attributes"]
        assert attributes["last_reported_status"]["name"]
        assert attributes["last_reported_status_seen_at"]["name"]
        assert attributes["last_reported_status"]["state"] == {
            code: label
            for code, label in steering["state"].items()
            if code != "unknown"
        }


def test_battery_descriptions_recover_without_rebuilding() -> None:
    """Register supported sensors without settings or summary and read fresh values."""
    from custom_components.frank_energie import sensor

    battery = _battery_with_summary()
    battery.summary = None
    descriptions = {
        item.translation_key: item
        for item in sensor._build_single_smart_battery_descriptions(battery)
    }
    data = {const.DATA_BATTERIES: SimpleNamespace(batteries=[battery])}
    assert descriptions["battery_status"].value_fn(data) is None
    assert descriptions["battery_mode"].value_fn(data) is None
    assert descriptions["battery_capacity"].value_fn(data) == 10.0

    recovered = _battery_with_summary()
    recovered.capacity = 12.0
    recovered.summary.last_known_status = None
    data[const.DATA_BATTERIES].batteries = [recovered]
    assert descriptions["battery_status"].value_fn(data) == "unknown"
    assert descriptions["battery_current_capacity"].value_fn(data) == 6.0
    assert descriptions["battery_capacity"].value_fn(data) == 12.0

    data[const.DATA_BATTERIES].batteries = [recovered, recovered]
    assert descriptions["battery_capacity"].value_fn(data) is None
    data[const.DATA_BATTERIES].batteries = []
    assert all(item.value_fn(data) is None for item in descriptions.values())


@pytest.mark.parametrize("legacy_index", [0, 2, 9])
async def test_battery_sensor_identity_migrates_in_place(
    hass: HomeAssistant, legacy_index: int
) -> None:
    """Preserve entity ID, name and disabled state across repeated migration."""
    from homeassistant.helpers import device_registry as dr

    from custom_components.frank_energie.device_inventory import (
        async_migrate_battery_sensor_identity,
        battery_sensor_unique_id,
    )

    entry = MockConfigEntry(domain=const.DOMAIN, unique_id="site-a")
    entry.add_to_hass(hass)
    other_entry = MockConfigEntry(domain=const.DOMAIN, unique_id="site-b")
    other_entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers=inventory_device_identifiers(
            entry.entry_id, "battery", "battery_1"
        ),
    )
    registry = entity_registry.async_get(hass)
    legacy = registry.async_get_or_create(
        "sensor",
        const.DOMAIN,
        f"old-site.battery_1_smart_battery_{legacy_index}_status",
        config_entry=entry,
        device_id=device.id,
        disabled_by=entity_registry.RegistryEntryDisabler.USER,
    )
    registry.async_update_entity(legacy.entity_id, name="Custom battery status")
    key = "smart_battery_status"
    target = battery_sensor_unique_id(entry, "battery_1", key)
    assert target != battery_sensor_unique_id(other_entry, "battery_1", key)
    assert target != battery_sensor_unique_id(entry, "battery_2", key)
    for _ in range(2):
        assert async_migrate_battery_sensor_identity(hass, entry, "battery_1", key)
        updated = registry.async_get(legacy.entity_id)
        assert updated.unique_id == target
        assert updated.name == "Custom battery status"
        assert updated.disabled_by is entity_registry.RegistryEntryDisabler.USER


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("typed", [False, True])
async def test_battery_sensor_migration_distinguishes_suffix_ids(
    hass: HomeAssistant, reverse: bool, typed: bool
) -> None:
    """Migrate suffix-related legacy IDs independently in either order."""
    from homeassistant.helpers import device_registry as dr

    from custom_components.frank_energie.device_inventory import (
        async_migrate_battery_sensor_identity,
        battery_sensor_unique_id,
    )

    entry = MockConfigEntry(domain=const.DOMAIN, unique_id="site-a")
    entry.add_to_hass(hass)
    registry = entity_registry.async_get(hass)
    ids = ["battery_1", "rack.battery_1"]
    records = {}
    for index, battery_id in enumerate(ids):
        identifiers = (
            inventory_device_identifiers(entry.entry_id, "battery", battery_id)
            if typed
            else {(const.DOMAIN, battery_id)}
        )
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers=identifiers
        )
        records[battery_id] = registry.async_get_or_create(
            "sensor",
            const.DOMAIN,
            f"old-site.{battery_id}_smart_battery_{index}_status",
            config_entry=entry,
            device_id=device.id,
            disabled_by=entity_registry.RegistryEntryDisabler.USER,
        )
    if reverse:
        ids.reverse()
    for battery_id in ids:
        key = "smart_battery_status"
        assert async_migrate_battery_sensor_identity(hass, entry, battery_id, key)
        updated = registry.async_get(records[battery_id].entity_id)
        assert updated.unique_id == battery_sensor_unique_id(entry, battery_id, key)
        assert updated.disabled_by is entity_registry.RegistryEntryDisabler.USER


async def test_battery_migration_refuses_unresolved_suffix_match(
    hass: HomeAssistant,
) -> None:
    """Do not ignore a matching legacy record without an attached device."""
    from custom_components.frank_energie.device_inventory import (
        async_migrate_battery_sensor_identity,
    )

    entry = MockConfigEntry(domain=const.DOMAIN, unique_id="site-a")
    entry.add_to_hass(hass)
    registry = entity_registry.async_get(hass)
    legacy = registry.async_get_or_create(
        "sensor",
        const.DOMAIN,
        "old-site.rack.battery_1_smart_battery_0_status",
        config_entry=entry,
    )
    assert not async_migrate_battery_sensor_identity(
        hass, entry, "battery_1", "smart_battery_status"
    )
    assert registry.async_get(legacy.entity_id).unique_id == legacy.unique_id


async def test_battery_sensor_identity_preserves_ambiguous_registry_entries(
    hass: HomeAssistant,
) -> None:
    """Never pick one historical entity when multiple legacy indices exist."""
    from homeassistant.helpers import device_registry as dr

    from custom_components.frank_energie.device_inventory import (
        async_migrate_battery_sensor_identity,
        battery_sensor_unique_id,
    )

    entry = MockConfigEntry(domain=const.DOMAIN, unique_id="site-a")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers=inventory_device_identifiers(
            entry.entry_id, "battery", "battery_1"
        ),
    )
    registry = entity_registry.async_get(hass)
    legacy = [
        registry.async_get_or_create(
            "sensor",
            const.DOMAIN,
            f"site-a.battery_1_smart_battery_{index}_status",
            config_entry=entry,
            device_id=device.id,
        )
        for index in (0, 1)
    ]
    key = "smart_battery_status"
    assert not async_migrate_battery_sensor_identity(hass, entry, "battery_1", key)
    assert (
        registry.async_get_entity_id(
            "sensor", const.DOMAIN, battery_sensor_unique_id(entry, "battery_1", key)
        )
        is None
    )
    assert all(
        registry.async_get(item.entity_id).unique_id == item.unique_id
        for item in legacy
    )


async def test_battery_sensor_discovery_handles_inventory_changes(
    hass: HomeAssistant,
) -> None:
    """Discover new batteries without polling or duplicating registered sensors."""
    from unittest.mock import MagicMock

    from pytest_homeassistant.common import MockEntityPlatform

    from custom_components.frank_energie.sensor import (
        _async_setup_smart_battery_sensors,
    )

    entry = MockConfigEntry(domain=const.DOMAIN, unique_id="site-a")
    entry.add_to_hass(hass)
    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.api.is_authenticated = True
    coordinator.data = {const.DATA_BATTERIES: SimpleNamespace(batteries=[])}
    entry.runtime_data = SimpleNamespace(battery_coordinator=coordinator)
    added: list[SensorEntity] = []
    _async_setup_smart_battery_sensors(hass, entry, added.extend)
    discover = coordinator.async_add_listener.call_args.args[0]
    assert not added

    first = _battery_with_summary()
    first.summary = None
    second = _battery_with_summary()
    second.id = "battery_2"
    coordinator.data[const.DATA_BATTERIES].batteries = [first, second]
    discover()
    assert added
    initial_count = len(added)
    assert len({entity.unique_id for entity in added}) == initial_count
    platform = MockEntityPlatform(hass, domain="sensor", platform_name=const.DOMAIN)
    platform.config_entry = entry
    await platform.async_add_entities(added.copy())
    await hass.async_block_till_done()

    coordinator.data[const.DATA_BATTERIES].batteries = [second, first]
    discover()
    coordinator.data[const.DATA_BATTERIES].batteries = [second]
    discover()
    coordinator.data[const.DATA_BATTERIES].batteries = [first, second]
    discover()
    assert len(added) == initial_count

    third = _battery_with_summary()
    third.id = "battery_3"
    coordinator.data[const.DATA_BATTERIES].batteries = [first, third, second]
    discover()
    assert len(added) == initial_count * 3 // 2
    assert len({entity.unique_id for entity in added}) == len(added)
    coordinator.async_request_refresh.assert_not_called()


async def test_battery_sensor_discovery_skips_only_ambiguous_ids(
    hass: HomeAssistant,
) -> None:
    """Discover valid batteries even if a different ID occurs twice."""
    from unittest.mock import MagicMock

    from python_frank_energie.models import SmartBatteries, SmartBattery

    from custom_components.frank_energie.sensor import (
        _async_setup_smart_battery_sensors,
    )

    entry = MockConfigEntry(domain=const.DOMAIN, unique_id="site-a")
    entry.add_to_hass(hass)
    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.api.is_authenticated = True
    first = SmartBattery.from_dict({"id": "battery_1", "brand": "Test"})
    second = SmartBattery.from_dict({"id": "battery_2", "brand": "Test"})
    coordinator.data = {
        const.DATA_BATTERIES: SmartBatteries(batteries=[first, first, second])
    }
    entry.runtime_data = SimpleNamespace(battery_coordinator=coordinator)
    added: list[SensorEntity] = []
    _async_setup_smart_battery_sensors(hass, entry, added.extend)
    discover = coordinator.async_add_listener.call_args.args[0]
    assert added
    assert all(
        (const.DOMAIN, "battery_2") in entity.device_info.identifiers
        for entity in added
    )
    count = len(added)
    coordinator.data[const.DATA_BATTERIES].batteries = [second, first]
    discover()
    assert len(added) == count * 2
    assert len({entity.unique_id for entity in added}) == len(added)
    coordinator.async_request_refresh.assert_not_called()


async def test_battery_registered_sensors_recover_parsed_settings_and_summary(
    hass: HomeAssistant, enable_custom_integrations: None
) -> None:
    """Recover registered status and mode entities without replacing their IDs."""
    from unittest.mock import MagicMock

    from pytest_homeassistant.common import MockEntityPlatform
    from python_frank_energie.models import (
        SmartBatteries,
        SmartBattery,
        SmartBatterySummary,
    )

    from custom_components.frank_energie.sensor import (
        _async_setup_smart_battery_sensors,
    )

    entry = MockConfigEntry(domain=const.DOMAIN, unique_id="site-a")
    entry.add_to_hass(hass)
    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.api.is_authenticated = True
    battery = SmartBattery.from_dict({"id": "battery_1", "brand": "Test"})
    coordinator.data = {const.DATA_BATTERIES: SmartBatteries(batteries=[battery])}
    entry.runtime_data = SimpleNamespace(battery_coordinator=coordinator)
    added: list[SensorEntity] = []
    _async_setup_smart_battery_sensors(hass, entry, added.extend)
    entities = {
        entity.entity_description.translation_key: entity
        for entity in added
        if entity.entity_description.translation_key
        in {"battery_status", "battery_mode"}
    }
    assert set(entities) == {"battery_status", "battery_mode"}
    platform = MockEntityPlatform(hass, domain="sensor", platform_name=const.DOMAIN)
    platform.config_entry = entry
    await platform.async_add_entities(list(entities.values()))
    entity_ids = {key: entity.entity_id for key, entity in entities.items()}
    for entity in entities.values():
        assert not entity.available
        assert hass.states.get(entity.entity_id).state == "unavailable"

    recovered = SmartBattery.from_dict(
        {"id": "battery_1", "brand": "Test", "settings": {"batteryMode": "TRADING"}}
    )
    recovered.summary = SmartBatterySummary.from_dict(
        {
            "lastKnownStateOfCharge": 50,
            "lastKnownStatus": "IDLE_SMART_HOME",
            "lastUpdate": "2026-11-24T12:00:00Z",
            "totalResult": 0.0,
        }
    )
    coordinator.data[const.DATA_BATTERIES].batteries = [recovered]
    for entity in entities.values():
        entity.async_write_ha_state()
        assert entity.available
    assert hass.states.get(entity_ids["battery_status"]).state == "idle_smart_home"
    assert hass.states.get(entity_ids["battery_mode"]).state == "trading"
    assert {key: entity.entity_id for key, entity in entities.items()} == entity_ids


def test_parsed_battery_summary_keeps_unknown_steering_status() -> None:
    """Use the installed SDK's real null-to-UNKNOWN parser contract."""
    from python_frank_energie.models import SmartBattery, SmartBatterySummary

    from custom_components.frank_energie.sensor import (
        _build_single_smart_battery_descriptions,
    )

    battery = SmartBattery(id="battery_1", capacity=10.0)
    description = next(
        item
        for item in _build_single_smart_battery_descriptions(battery)
        if item.translation_key == "battery_status"
    )
    data = {const.DATA_BATTERIES: SimpleNamespace(batteries=[battery])}
    assert description.value_fn(data) is None
    battery.summary = SmartBatterySummary.from_dict(
        {
            "lastKnownStateOfCharge": 50,
            "lastKnownStatus": None,
            "lastUpdate": "2026-11-24T12:00:00Z",
            "totalResult": 0.0,
        }
    )
    assert description.value_fn(data) == "unknown"


async def test_battery_sensor_migration_refuses_foreign_target(
    hass: HomeAssistant,
) -> None:
    """A canonical ID occupied by another entry must not overwrite either entry."""
    from homeassistant.helpers import device_registry as dr

    from custom_components.frank_energie.device_inventory import (
        async_migrate_battery_sensor_identity,
        battery_sensor_unique_id,
    )

    entry = MockConfigEntry(domain=const.DOMAIN, unique_id="site-a")
    entry.add_to_hass(hass)
    other = MockConfigEntry(domain=const.DOMAIN, unique_id="site-b")
    other.add_to_hass(hass)
    registry = entity_registry.async_get(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers=inventory_device_identifiers(
            entry.entry_id, "battery", "battery_1"
        ),
    )
    legacy = registry.async_get_or_create(
        "sensor",
        const.DOMAIN,
        "site-a.battery_1_smart_battery_0_status",
        config_entry=entry,
        device_id=device.id,
    )
    key = "smart_battery_status"
    foreign = registry.async_get_or_create(
        "sensor",
        const.DOMAIN,
        battery_sensor_unique_id(entry, "battery_1", key),
        config_entry=other,
    )
    assert not async_migrate_battery_sensor_identity(hass, entry, "battery_1", key)
    assert registry.async_get(legacy.entity_id).unique_id == legacy.unique_id
    assert registry.async_get(foreign.entity_id).config_entry_id == other.entry_id


# --- Battery status: historical attributes ------------------------------------

_STATUS_SEEN_AT = datetime(2026, 11, 24, 11, 44, tzinfo=UTC)


def _status_battery(
    battery_id: str,
    plan: str | None,
    updated_at: datetime = _STATUS_SEEN_AT,
) -> SmartBattery:
    """Parse a provider steering summary, including its null-to-UNKNOWN mapping."""
    battery = SmartBattery.from_dict(
        {"id": battery_id, "brand": "Test", "externalReference": "shared-reference"}
    )
    battery.summary = SmartBatterySummary.from_dict(
        {"lastKnownStatus": plan, "lastUpdate": updated_at.isoformat()}
    )
    return battery


@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        (None, "unknown"),
        ("IDLE_SMART_HOME", "idle_smart_home"),
        ("STATUS_UNRELIABLE_DATA", "status_unreliable_data"),
    ],
)
def test_current_steering_state_gates_residual_history(
    plan: str | None, expected: str
) -> None:
    """Only a live unknown plan can display this battery's historical attributes."""
    from custom_components.frank_energie.coordinator import ReportedBatteryStatus
    from custom_components.frank_energie.sensor import (
        _build_single_smart_battery_descriptions,
    )

    battery = _status_battery("bat_1", plan)
    description = next(
        item
        for item in _build_single_smart_battery_descriptions(battery)
        if item.translation_key == "battery_status"
    )
    data = {const.DATA_BATTERIES: SmartBatteries([battery])}
    assert description.value_fn(data) == expected
    assert description.attr_fn(data) == {}
    data[const.DATA_BATTERY_STATUS_HISTORY] = {
        battery.id: ReportedBatteryStatus(
            SmartBatteryStatus.DISCHARGE_SMART_HOME, _STATUS_SEEN_AT
        )
    }
    expected_attributes = (
        {
            "last_reported_status": "discharge_smart_home",
            "last_reported_status_seen_at": _STATUS_SEEN_AT.isoformat(),
        }
        if plan is None
        else {}
    )
    assert description.attr_fn(data) == expected_attributes
    battery.summary = None
    assert description.value_fn(data) is None
    assert description.attr_fn(data) == {}


def _seed_customized_battery_status(
    hass: HomeAssistant, entry: MockConfigEntry, battery_id: str
) -> tuple[str, str]:
    """Create user-customized registry records for the existing status sensor."""
    from homeassistant.helpers import device_registry as dr

    from custom_components.frank_energie.device_inventory import (
        battery_sensor_unique_id,
    )

    devices = dr.async_get(hass)
    device = devices.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers=inventory_device_identifiers(entry.entry_id, "battery", battery_id),
    )
    devices.async_update_device(device.id, name_by_user="Garage battery")
    registry = entity_registry.async_get(hass)
    record = registry.async_get_or_create(
        "sensor",
        const.DOMAIN,
        battery_sensor_unique_id(entry, battery_id, "smart_battery_status"),
        config_entry=entry,
        device_id=device.id,
    )
    updated = registry.async_update_entity(
        record.entity_id,
        new_entity_id="sensor.garage_battery_custom_status",
        name="Garage steering plan",
    )
    return updated.entity_id, device.id


async def test_registered_steering_sensors_keep_history_by_id_across_polls(
    hass: HomeAssistant,
    enable_custom_integrations: None,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Keep status history and user registry names independent of inventory order."""
    from unittest.mock import AsyncMock, MagicMock

    from homeassistant.helpers import device_registry as dr
    from pytest_homeassistant.common import MockEntityPlatform
    from python_frank_energie import FrankEnergie

    from custom_components.frank_energie.coordinator import (
        FrankEnergieBatteryCoordinator,
    )
    from custom_components.frank_energie.device_inventory import (
        battery_sensor_unique_id,
    )
    from custom_components.frank_energie.sensor import (
        _async_setup_smart_battery_sensors,
    )

    freezer.move_to(_STATUS_SEEN_AT)
    entry = MockConfigEntry(
        domain=const.DOMAIN, unique_id="site-a", data={"site_reference": "site-a"}
    )
    entry.add_to_hass(hass)
    api = AsyncMock(spec=FrankEnergie)
    # Model the account-only SDK even when tests run with the new client.
    api.user_smart_trading = None
    api.is_authenticated = True
    api.smart_battery_details.return_value = None
    api.smart_battery_sessions.return_value = None
    api.smart_battery_settings.return_value = None
    settings = MagicMock()
    settings.data = {
        const.DATA_USER: SimpleNamespace(smartTrading={"isActivated": True})
    }
    coordinator = FrankEnergieBatteryCoordinator(hass, entry, api, settings)
    entry.runtime_data = SimpleNamespace(battery_coordinator=coordinator)
    later = _STATUS_SEEN_AT + timedelta(minutes=5)
    first = _status_battery("bat_1", "DISCHARGE_SMART_HOME")
    second = _status_battery("bat_2", "CHARGE_SMART_HOME")
    custom_id, first_device_id = _seed_customized_battery_status(hass, entry, first.id)
    reordered = SmartBatteries(
        [
            _status_battery(second.id, "STATUS_UNRELIABLE_DATA", later),
            _status_battery(first.id, None, later),
        ]
    )
    reordered.batteries[1].external_reference = "changed-reference"
    api.smart_batteries.side_effect = [
        SmartBatteries([first, second]),
        reordered,
        SmartBatteries([SmartBattery(id=first.id), second]),
        None,
        reordered,
        SmartBatteries([second]),
        reordered,
    ]
    await coordinator.async_refresh()
    api.smart_batteries.assert_awaited_once_with()
    added: list[SensorEntity] = []
    _async_setup_smart_battery_sensors(hass, entry, added.extend)
    platform = MockEntityPlatform(hass, domain="sensor", platform_name=const.DOMAIN)
    platform.config_entry = entry
    await platform.async_add_entities(
        [
            entity
            for entity in added
            if entity.entity_description.translation_key == "battery_status"
        ]
    )
    registry = entity_registry.async_get(hass)

    def registered_id(battery_id: str) -> str:
        """Look up the registered status entity using its provider ID and config entry."""
        unique_id = battery_sensor_unique_id(entry, battery_id, "smart_battery_status")
        entity_id = registry.async_get_entity_id("sensor", const.DOMAIN, unique_id)
        assert entity_id is not None
        return entity_id

    first_id, second_id = registered_id(first.id), registered_id(second.id)
    assert first_id == custom_id
    assert registry.async_get(first_id).device_id == first_device_id
    second_device_id = registry.async_get(second_id).device_id
    assert second_device_id is not None
    assert second_device_id != first_device_id
    assert hass.states.get(first_id).state == "discharge_smart_home"
    assert hass.states.get(second_id).state == "charge_smart_home"
    freezer.move_to(later)
    await coordinator.async_refresh()
    unknown = hass.states.get(first_id)
    assert unknown.state == "unknown"
    assert unknown.attributes["last_reported_status"] == "discharge_smart_home"
    assert (
        unknown.attributes["last_reported_status_seen_at"]
        == _STATUS_SEEN_AT.isoformat()
    )
    unreliable = hass.states.get(second_id)
    assert unreliable.state == "status_unreliable_data"
    assert "last_reported_status" not in unreliable.attributes

    for _ in range(2):  # Missing summary, then failed inventory fetch.
        await coordinator.async_refresh()
        unavailable = hass.states.get(first_id)
        assert unavailable.state == "unavailable"
        assert "last_reported_status" not in unavailable.attributes
    await coordinator.async_refresh()
    assert registered_id(first.id) == first_id
    assert registered_id(second.id) == second_id
    restored = hass.states.get(first_id)
    assert restored.state == "unknown"
    assert (
        restored.attributes["last_reported_status_seen_at"]
        == _STATUS_SEEN_AT.isoformat()
    )

    await (
        coordinator.async_refresh()
    )  # A verified inventory contains only the second battery.
    assert hass.states.get(first_id).state == "unavailable"
    await coordinator.async_refresh()
    assert registered_id(first.id) == first_id
    rediscovered = hass.states.get(first_id)
    assert rediscovered.state == "unknown"
    assert "last_reported_status" not in rediscovered.attributes
    record = registry.async_get(first_id)
    assert record.device_id == first_device_id
    assert record.name == "Garage steering plan"
    assert registry.async_get(second_id).device_id == second_device_id
    device = dr.async_get(hass).async_get(first_device_id)
    assert device is not None
    assert device.name_by_user == "Garage battery"
