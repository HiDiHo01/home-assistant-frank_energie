from collections.abc import Generator
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from freezegun.api import FrozenDateTimeFactory
from datetime import UTC, datetime, date, timedelta
from homeassistant.core import HomeAssistant
from python_frank_energie.models import (
    MarketPrices,
    PriceData,
    Price,
    ContractPriceResolutionState,
)
from custom_components.frank_energie.coordinator import (
    FrankEnergiePriceCoordinator,
    FrankEnergieSettingsCoordinator,
    _price_to_dict,
    _market_prices_to_dict,
    _dict_to_market_prices,
    _resolution_state_to_dict,
    _dict_to_resolution_state,
)


@pytest.fixture(name="mock_store")
def _mock_store() -> Generator[MagicMock]:
    """Mock the Store helper."""
    with patch("custom_components.frank_energie.helpers.Store") as mock_store_class:
        store_instance = mock_store_class.return_value
        store_instance.async_load = AsyncMock(return_value=None)
        store_instance.async_save = AsyncMock()
        yield store_instance


@pytest.mark.asyncio
async def test_price_serialization():
    """Test Price serialization and deserialization helpers."""
    # Create mock Price data
    raw_price = {
        "from": "2026-06-26T07:30:00+00:00",
        "till": "2026-06-26T07:45:00+00:00",
        "marketPrice": 0.15,
        "marketPriceTax": 0.03,
        "sourcingMarkupPrice": 0.01,
        "energyTaxPrice": 0.12,
        "perUnit": "kwh",
    }

    price = Price(raw_price, energy_type="electricity")
    serialized = _price_to_dict(price)

    assert serialized["from"] == "2026-06-26T07:30:00+00:00"
    assert serialized["marketPrice"] == pytest.approx(0.15)
    assert serialized["energyTaxPrice"] == pytest.approx(0.12)

    # Test MarketPrices serialization and deserialization
    electricity = PriceData([raw_price], energy_type="electricity")
    gas = PriceData([], energy_type="gas")
    market_prices = MarketPrices(electricity=electricity, gas=gas, energy_country="NL")

    serialized_mp = _market_prices_to_dict(market_prices)
    deserialized_mp = _dict_to_market_prices(serialized_mp)

    assert len(deserialized_mp.electricity.all) == 1
    assert deserialized_mp.electricity.all[0].market_price == pytest.approx(0.15)
    assert deserialized_mp.energy_country == "NL"


@pytest.mark.asyncio
async def test_market_prices_resolution_minutes_round_trip():
    """resolution_minutes must survive the disk-cache serialize/deserialize round trip.

    Regression test: `_market_prices_to_dict`/`_dict_to_market_prices` previously
    dropped `resolution_minutes` entirely, so restoring a cached PT15M contract's
    prices silently fell back to the PriceData dataclass default of 60. This made
    `_is_cache_resolution_valid()` always see a (bogus) resolution mismatch after
    every HA restart for PT15M users, forcing a full live re-fetch every time and
    defeating the disk-cache optimization.
    """
    raw_price = {
        "from": "2026-06-26T07:30:00+00:00",
        "till": "2026-06-26T07:45:00+00:00",
        "marketPrice": 0.15,
        "marketPriceTax": 0.03,
        "sourcingMarkupPrice": 0.01,
        "energyTaxPrice": 0.12,
        "perUnit": "kwh",
    }

    electricity = PriceData(
        [raw_price], energy_type="electricity", resolution_minutes=15
    )
    gas = PriceData([], energy_type="gas", resolution_minutes=60)
    market_prices = MarketPrices(electricity=electricity, gas=gas, energy_country="NL")

    serialized_mp = _market_prices_to_dict(market_prices)
    deserialized_mp = _dict_to_market_prices(serialized_mp)

    assert deserialized_mp.electricity.resolution_minutes == 15
    assert deserialized_mp.gas.resolution_minutes == 60


@pytest.mark.asyncio
async def test_resolution_state_serialization():
    """Test ContractPriceResolutionState serialization and deserialization."""
    raw_state = {
        "activeOption": "PT15M",
        "availableOptions": ["PT15M", "PT1H"],
        "changeRequestEffectiveDate": "2026-07-01",
        "isChangeRequestPossible": True,
        "upcomingChange": None,
        "upcomingChangeEffectiveDate": None,
    }
    state = ContractPriceResolutionState.from_dict(raw_state)
    serialized = _resolution_state_to_dict(state)
    deserialized = _dict_to_resolution_state(serialized)

    # Serialized dict should contain ISO strings / None for date-like fields
    assert serialized["changeRequestEffectiveDate"] == "2026-07-01"
    assert "upcomingChange" in serialized
    assert serialized["upcomingChange"] is None
    assert "upcomingChangeEffectiveDate" in serialized
    assert serialized["upcomingChangeEffectiveDate"] is None

    # Deserialized object should preserve values and types
    assert deserialized.active_option == "PT15M"
    assert deserialized.is_change_request_possible is True
    assert deserialized.change_request_effective_date == date(2026, 7, 1)
    assert deserialized.upcoming_change is None
    assert deserialized.upcoming_change_effective_date is None


@pytest.mark.asyncio
async def test_resolution_state_serialization_from_date_types():
    """ContractPriceResolutionState serializes date/datetime fields to ISO strings and round-trips None."""
    change_request_date = date(2026, 7, 1)
    upcoming_change_dt = datetime(2026, 7, 1, 12, 0, 0, tzinfo=UTC)

    state = ContractPriceResolutionState(
        active_option="PT15M",
        available_options=["PT15M", "PT1H"],
        change_request_effective_date=change_request_date,
        is_change_request_possible=True,
        upcoming_change=upcoming_change_dt,
        upcoming_change_effective_date=None,
    )

    serialized = _resolution_state_to_dict(state)

    # Date / datetime instances should be converted to ISO 8601 strings
    assert serialized["changeRequestEffectiveDate"] == "2026-07-01"
    assert serialized["upcomingChange"] == upcoming_change_dt.isoformat()
    # None should be preserved as None
    assert serialized["upcomingChangeEffectiveDate"] is None

    deserialized = _dict_to_resolution_state(serialized)

    # Round-trip should preserve values and types
    assert deserialized.change_request_effective_date == change_request_date
    assert deserialized.upcoming_change == upcoming_change_dt
    assert deserialized.upcoming_change_effective_date is None


@pytest.mark.asyncio
async def test_coordinator_load_cache(mock_store, mock_config_entry):
    """Restore cached prices without trusting unverified change permissions."""
    mock_config_entry.data = {}
    mock_config_entry.options = {}

    raw_price = {
        "from": "2026-06-26T07:30:00+00:00",
        "till": "2026-06-26T07:45:00+00:00",
        "marketPrice": 0.15,
        "marketPriceTax": 0.03,
        "sourcingMarkupPrice": 0.01,
        "energyTaxPrice": 0.12,
        "perUnit": "kwh",
    }

    cached_data = {
        "site_reference": None,
        "connection_id": None,
        "prices_today": {
            "electricity": [raw_price],
            "gas": [],
            "energy_country": "NL",
            "energy_type": "electricity",
            "electricity_resolution_minutes": 15,
            "gas_resolution_minutes": 60,
        },
        "prices_tomorrow": None,
        "contract_price_resolution_state": {
            "activeOption": "PT15M",
            "availableOptions": ["PT15M"],
            "changeRequestEffectiveDate": None,
            "isChangeRequestPossible": False,
            "upcomingChange": None,
            "upcomingChangeEffectiveDate": None,
        },
        "last_fetch_today": "2026-06-26T07:30:00+00:00",
        "last_fetch_tomorrow": None,
    }

    mock_store.async_load = AsyncMock(return_value=cached_data)

    hass = MagicMock(spec=HomeAssistant)
    hass.data = {}
    hass.config = MagicMock()
    hass.config.country = "NL"

    mock_api = MagicMock()
    settings_coordinator = FrankEnergieSettingsCoordinator(
        hass, mock_config_entry, mock_api
    )

    price_coordinator = FrankEnergiePriceCoordinator(
        hass, mock_config_entry, mock_api, settings_coordinator
    )

    # We patch super().async_config_entry_first_refresh to avoid actual update call
    with patch(
        "homeassistant.helpers.update_coordinator.DataUpdateCoordinator.async_config_entry_first_refresh",
        AsyncMock(),
    ):
        await price_coordinator.async_config_entry_first_refresh()

    assert price_coordinator._static_prices_today is not None
    assert (
        price_coordinator._static_prices_today.electricity.all[0].market_price == 0.15
    )
    # No selected electricity ID was fetched: cached change rights are untrusted.
    assert price_coordinator._static_contract_price_resolution_state is None
    assert price_coordinator.last_fetch_today == datetime.fromisoformat(
        "2026-06-26T07:30:00+00:00"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "configured_resolution",
        "api_resolution",
        "cached_resolution_minutes",
        "expected_resolution",
        "expected_loaded",
    ),
    [
        ("INVALID_RESOLUTION", None, 60, "PT15M", False),
        ("INVALID_RESOLUTION", None, 15, "PT15M", True),
        ("INVALID_RESOLUTION", "PT60M", 60, "PT60M", True),
        ("INVALID_RESOLUTION", "PT60M", 15, "PT60M", False),
        ("PT15M", "PT60M", 60, "PT60M", True),
        ("PT15M", "PT60M", 15, "PT60M", False),
        ("PT60M", "PT15M", 15, "PT15M", True),
        ("PT60M", "PT15M", 60, "PT15M", False),
        ("INVALID_RESOLUTION", "pt60m", 60, "PT60M", True),
        ("PT15M", "pT60m", 15, "PT60M", False),
        ("PT60M", "pt15m", 15, "PT15M", True),
        ("PT60M", "pT15m", 60, "PT15M", False),
        ("PT60M", "UNSUPPORTED", 60, "PT60M", True),
        ("PT60M", "UNSUPPORTED", 15, "PT60M", False),
        ("INVALID_RESOLUTION", "UNSUPPORTED", 60, "PT15M", False),
        ("INVALID_RESOLUTION", "UNSUPPORTED", 15, "PT15M", True),
    ],
)
async def test_disk_cache_matches_effective_resolution(
    mock_store: MagicMock,
    mock_config_entry: MagicMock,
    freezer: FrozenDateTimeFactory,
    configured_resolution: str,
    api_resolution: str | None,
    cached_resolution_minutes: int,
    expected_resolution: str,
    expected_loaded: bool,
) -> None:
    """Retain matching disk caches and reject resolutions that queries will not use."""
    mock_config_entry.data = {}
    mock_config_entry.options = {"resolution": configured_resolution}
    cached_start = datetime(2026, 6, 26, 7, tzinfo=UTC)
    freezer.move_to(cached_start)
    cached_end = cached_start + timedelta(minutes=cached_resolution_minutes)

    raw_price = {
        "from": cached_start.isoformat(),
        "till": cached_end.isoformat(),
        "marketPrice": 0.15,
        "marketPriceTax": 0.03,
        "sourcingMarkupPrice": 0.01,
        "energyTaxPrice": 0.12,
        "perUnit": "kwh",
    }

    cached_data = {
        "site_reference": None,
        "connection_id": None,
        "prices_today": {
            "electricity": [raw_price],
            "gas": [],
            "energy_country": "NL",
            "energy_type": "electricity",
            "electricity_resolution_minutes": cached_resolution_minutes,
            "gas_resolution_minutes": 60,
        },
        "prices_tomorrow": None,
        "contract_price_resolution_state": (
            {"activeOption": api_resolution} if api_resolution is not None else None
        ),
        "last_fetch_today": cached_start.isoformat(),
        "last_fetch_tomorrow": None,
    }

    mock_store.async_load = AsyncMock(return_value=cached_data)

    hass = MagicMock(spec=HomeAssistant)
    hass.data = {}
    hass.config = MagicMock()
    hass.config.country = "NL"

    mock_api = MagicMock()
    settings_coordinator = FrankEnergieSettingsCoordinator(
        hass, mock_config_entry, mock_api
    )

    price_coordinator = FrankEnergiePriceCoordinator(
        hass, mock_config_entry, mock_api, settings_coordinator
    )

    loaded = await price_coordinator._async_setup()
    mock_store.async_load.assert_awaited_once_with()
    assert price_coordinator.resolution == expected_resolution
    assert loaded is expected_loaded
    if expected_loaded:
        assert price_coordinator._static_prices_today is not None
        assert (
            price_coordinator._static_prices_today.electricity.resolution_minutes
            == cached_resolution_minutes
        )
        assert price_coordinator.last_fetch_today == cached_start
    else:
        assert price_coordinator._static_prices_today is None
        assert price_coordinator.last_fetch_today is None
