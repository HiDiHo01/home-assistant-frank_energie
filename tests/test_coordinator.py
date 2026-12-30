import logging
import asyncio
import pytest
from copy import copy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import UTC, date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from freezegun import freeze_time
import freezegun.api as freezegun_api
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from custom_components.frank_energie.const import (
    DATA_BATTERIES,
    DATA_BATTERY_SETTINGS,
    DATA_BATTERY_SETTINGS_FETCHED_AT,
    DATA_BATTERY_STATUS_HISTORY,
    DATA_BATTERY_STEERING_STATES,
    DATA_CONTRACT_PRICE_RESOLUTION_STATE,
    DATA_DELIVERY_SITE,
    DATA_ELECTRICITY,
    DATA_GAS,
    DATA_INVOICES,
    DATA_MONTH_SUMMARY,
    DATA_MONTH_SUMMARY_FETCHED_AT,
    DATA_USER,
    DATA_USER_SMART_FEED_IN,
    DATA_USER_SMART_FEED_IN_FETCHED,
    TIMEZONE_AMSTERDAM,
)
from custom_components.frank_energie.exceptions import NoSuitableSitesFoundError
from custom_components.frank_energie.helpers import price_cache_store
from custom_components.frank_energie.coordinator import (
    BATTERY_SETTINGS_REFRESH_INTERVAL,
    BATTERY_SETTINGS_FAILURE_RETRY_INTERVAL,
    FrankEnergieCoordinator,
    FrankEnergieData,
    PricesTodayCache,
    ReportedBatteryStatus,
    FrankEnergieSettingsCoordinator,
    FrankEnergiePriceCoordinator,
    FrankEnergieBatteryCoordinator,
    FrankEnergieChargerCoordinator,
    FrankEnergiePVCoordinator,
    FrankEnergieVehicleCoordinator,
    FrankEnergieStatisticsCoordinator,
    _dict_to_market_prices,
    _market_prices_to_dict,
)
from custom_components.frank_energie import FrankEnergieComponent
from custom_components.frank_energie.sensor import (
    FrankEnergieEntityDescription,
    FrankEnergieSensor,
    SENSOR_TYPES,
    _previous_hour_price,
)
from pytest_homeassistant.common import MockConfigEntry, MockEntityPlatform
from python_frank_energie import FrankEnergie
from python_frank_energie.domain import SmartBatteryStatus
from python_frank_energie.exceptions import (
    AuthException,
    AuthRequiredException,
    FrankEnergieException,
    NetworkError,
    RateLimitException,
    RefreshTokenInvalidException,
    RequestException,
)
from python_frank_energie.models import (
    ContractPriceResolutionState,
    DeliverySite,
    MonthSummary,
    Invoices,
    User,
    PriceData,
    MarketPrices,
    UserSmartFeedInStatus,
    SmartBatteries,
    SmartBattery,
    SmartBatteryDetails,
    SmartBatterySummary,
)
from aiohttp import ClientError


# Sample data for mocking
mock_entry_data = {
    "site_reference": "test_reference",
    "access_token": "test_token",
}


@pytest.mark.asyncio
async def test_no_suitable_sites_found():
    """NoSuitableSitesFoundError is raised when the API returns no delivery sites.

    This exercises the real code path in FrankEnergieComponent._get_site_reference_and_title
    rather than directly raising the exception, so the test fails if the guard
    logic is removed or the exception class changes.
    """
    # Stub UserSites to return a response with an empty deliverySites list
    mock_user_sites = MagicMock()
    mock_user_sites.deliverySites = []

    mock_api = AsyncMock(spec=FrankEnergie)
    mock_api.UserSites = AsyncMock(return_value=mock_user_sites)

    mock_entry = MockConfigEntry(domain="frank_energie", data={})
    mock_hass = MagicMock()
    mock_coordinator = FrankEnergieCoordinator(mock_hass, mock_entry, mock_api)

    component = FrankEnergieComponent(mock_hass, mock_entry)

    with pytest.raises(NoSuitableSitesFoundError):
        await component._get_site_reference_and_title(mock_coordinator)


@pytest.fixture
def mock_frank_energie():
    """Create a mock FrankEnergie API instance."""
    return AsyncMock(spec=FrankEnergie)


@pytest.fixture
def mock_config_entry():
    """Create a mock config entry."""
    return MockConfigEntry(
        version=1,
        domain="frank_energie",
        title="Frank Energie",
        data=mock_entry_data,
        options={},
        source="user",
        entry_id="123",
        state="loaded",
        minor_version=1,  # Set this to the appropriate minor version
        unique_id="test_unique_id",  # Ensure this is unique
    )


@pytest.fixture
def coordinator(mock_frank_energie, mock_config_entry):
    """Create an instance of FrankEnergieCoordinator."""
    return FrankEnergieCoordinator(
        hass=MagicMock(),
        config_entry=mock_config_entry,
        api=mock_frank_energie,
    )


@pytest.mark.asyncio
async def test_renew_token(coordinator, mock_frank_energie):
    """Test token renewal."""
    # Mock renewal of the token
    mock_frank_energie.renew_token.return_value = AsyncMock(
        authToken="new_token", refreshToken="new_refresh_token"
    )

    await coordinator._try_renew_token()

    # Verify that the entry data was updated with new tokens
    coordinator.hass.config_entries.async_update_entry.assert_called_once_with(
        coordinator.config_entry,
        data={
            "site_reference": "test_reference",
            "access_token": "new_token",
            "token": "new_refresh_token",  # NOSONAR
        },
    )


@pytest.mark.asyncio
async def test_aggregate_data(coordinator):
    """Aggregate actual SDK price periods and the remaining cached resources."""
    prices_today = _full_day_market_prices(date(2026, 7, 20), market_price=0.45)
    prices_tomorrow = _full_day_market_prices(date(2026, 7, 21), market_price=0.50)
    data_month_summary = MagicMock(spec=MonthSummary)
    data_invoices = MagicMock(spec=Invoices)
    data_user = MagicMock(spec=User)

    cache = PricesTodayCache(
        prices_today=prices_today,
        data_month_summary=data_month_summary,
        data_invoices=data_invoices,
        data_user=data_user,
        user_sites=None,
        data_period_usage=None,
        data_enode_chargers=None,
        data_smart_batteries=None,
        data_smart_battery_details=[],
        data_smart_battery_sessions=[],
        data_enode_vehicles=None,
        data_pv_systems=None,
        data_pv_summary=None,
        data_user_smart_feed_in=None,
        data_contract_price_resolution_state=None,
    )

    aggregated_data = coordinator._aggregate_data(
        cache,
        prices_tomorrow,
    )

    # Assertions
    assert len(aggregated_data[DATA_ELECTRICITY].all) == 192
    assert len(aggregated_data[DATA_GAS].all) == 48
    assert aggregated_data[DATA_ELECTRICITY].all[0].market_price == 0.45
    assert aggregated_data[DATA_ELECTRICITY].all[-1].market_price == 0.50
    assert isinstance(aggregated_data[DATA_MONTH_SUMMARY], MagicMock)
    assert isinstance(aggregated_data[DATA_INVOICES], MagicMock)
    assert isinstance(aggregated_data[DATA_USER], MagicMock)

    different_market = replace(prices_tomorrow, energy_country="BE")
    isolated = coordinator._aggregate_data(cache, different_market)
    assert isolated[DATA_ELECTRICITY].all == cache.prices_today.electricity.all
    assert isolated[DATA_GAS].all == cache.prices_today.gas.all


@pytest.mark.asyncio
async def test_aggregate_data_handles_contract_resolution_change(coordinator):
    """A contract resolution change (e.g. PT15M -> PT60M) must not crash the update.

    Regression test: cached "today" prices at one resolution combined with
    freshly-fetched "tomorrow" prices at a different resolution used to raise
    ValueError out of PriceData.__add__ and crash the whole coordinator
    refresh (_aggregate_data -> _combine_price_data). Today's prices carry a
    real 15-minute contract resolution here; tomorrow's switch to 60 minutes.
    """
    raw_today = {
        "from": "2026-07-31T22:00:00.000Z",
        "till": "2026-07-31T22:15:00.000Z",
        "marketPrice": 0.1,
        "marketPriceTax": 0.02,
        "sourcingMarkupPrice": 0.01,
        "energyTaxPrice": 0.1,
    }
    raw_tomorrow = {
        "from": "2026-08-01T22:00:00.000Z",
        "till": "2026-08-01T23:00:00.000Z",
        "marketPrice": 0.2,
        "marketPriceTax": 0.02,
        "sourcingMarkupPrice": 0.01,
        "energyTaxPrice": 0.1,
    }
    today_electricity = PriceData([raw_today], energy_type="electricity")
    tomorrow_electricity = PriceData([raw_tomorrow], energy_type="electricity")
    assert today_electricity.resolution_minutes == 15
    assert tomorrow_electricity.resolution_minutes == 60

    prices_today = MarketPrices(
        electricity=today_electricity,
        gas=PriceData([], energy_type="gas"),
        energy_country="NL",
    )
    prices_tomorrow = MarketPrices(
        electricity=tomorrow_electricity,
        gas=PriceData([], energy_type="gas"),
        energy_country="NL",
    )
    data_month_summary = MagicMock(spec=MonthSummary)
    data_invoices = MagicMock(spec=Invoices)
    data_user = MagicMock(spec=User)

    cache = PricesTodayCache(
        prices_today=prices_today,
        data_month_summary=data_month_summary,
        data_invoices=data_invoices,
        data_user=data_user,
        user_sites=None,
        data_period_usage=None,
        data_enode_chargers=None,
        data_smart_batteries=None,
        data_smart_battery_details=[],
        data_smart_battery_sessions=[],
        data_enode_vehicles=None,
        data_pv_systems=None,
        data_pv_summary=None,
        data_user_smart_feed_in=None,
        data_contract_price_resolution_state=None,
    )

    aggregated_data = coordinator._aggregate_data(cache, prices_tomorrow)

    # Today's real entry must survive the merge (regression: an earlier fix
    # discarded it in favor of tomorrow's, making "today" sensors go
    # unavailable), and tomorrow's entry must still be present too.
    merged_electricity = aggregated_data[DATA_ELECTRICITY]
    assert [p.date_from for p in merged_electricity.price_data] == [
        today_electricity.price_data[0].date_from,
        tomorrow_electricity.price_data[0].date_from,
    ]


def test_resolve_price_data_merge_conflict_recomputes_resolution_minutes():
    """The merged series' resolution_minutes must reflect its actual entries.

    Regression test: _resolve_price_data_merge_conflict builds `merged` via
    copy.copy(today_data), a shallow copy that keeps today_data's stale
    resolution_minutes even after price_data is replaced. Uses PT60M ->
    PT15M (the reverse direction of the other regression test) so a
    leftover stale value (60) is distinguishable from the correctly
    recomputed one (15, from tomorrow's finer-grained entries).
    """
    raw_today = {
        "from": "2026-07-31T20:00:00.000Z",
        "till": "2026-07-31T21:00:00.000Z",
        "marketPrice": 0.1,
        "marketPriceTax": 0.02,
        "sourcingMarkupPrice": 0.01,
        "energyTaxPrice": 0.1,
    }
    raw_tomorrow = {
        "from": "2026-08-01T20:00:00.000Z",
        "till": "2026-08-01T20:15:00.000Z",
        "marketPrice": 0.2,
        "marketPriceTax": 0.02,
        "sourcingMarkupPrice": 0.01,
        "energyTaxPrice": 0.1,
    }
    today_electricity = PriceData([raw_today], energy_type="electricity")
    tomorrow_electricity = PriceData([raw_tomorrow], energy_type="electricity")
    assert today_electricity.resolution_minutes == 60
    assert tomorrow_electricity.resolution_minutes == 15

    err = ValueError("Cannot merge PriceData with different resolutions: 60 vs 15")
    merged = FrankEnergiePriceCoordinator._resolve_price_data_merge_conflict(
        today_electricity, tomorrow_electricity, err
    )

    assert merged.resolution_minutes == 15


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exception_cls",
    [
        FrankEnergieException,
        RequestException,
        ClientError,
    ],
)
async def test_fetch_month_summary_exceptions_return_none(
    coordinator, mock_frank_energie, exception_cls
):
    """Test that _fetch_month_summary handles non-auth exceptions by returning None."""
    mock_frank_energie.is_authenticated = True
    mock_frank_energie.month_summary.side_effect = exception_cls("test error")
    result = await coordinator._fetch_month_summary()
    assert result is None


@pytest.mark.asyncio
async def test_fetch_month_summary_auth_exception(coordinator, mock_frank_energie):
    """Test that _fetch_month_summary handles authentication exceptions by returning None."""
    from python_frank_energie.exceptions import AuthException

    mock_frank_energie.is_authenticated = True
    mock_frank_energie.month_summary.side_effect = AuthException("auth error")
    result = await coordinator._fetch_month_summary()
    assert result is None


# ---------------------------------------------------------------------------
# Tests for code changed/added in this PR
# ---------------------------------------------------------------------------


class TestInitNewAttributes:
    """Tests for new attributes introduced in __init__ by this PR."""

    def test_last_lowest_4p_event_initialized_to_none(self, coordinator):
        """_last_lowest_4p_event must start as None."""
        assert coordinator._last_lowest_4p_event is None

    def test_last_lowest_16p_event_initialized_to_none(self, coordinator):
        """_last_lowest_16p_event must start as None."""
        assert coordinator._last_lowest_16p_event is None

    def test_api_resolution_state_initialized_to_none(self, coordinator):
        """_api_resolution_state must start as None."""
        assert coordinator._api_resolution_state is None

    def test_mutation_queue_created(self, coordinator):
        """A MutationQueue instance must be created during init."""
        from custom_components.frank_energie.mutation_queue import MutationQueue

        assert isinstance(coordinator._mutation_queue, MutationQueue)

    def test_api_set_from_argument(self, coordinator, mock_frank_energie):
        """The api attribute must equal the api argument passed to __init__."""
        assert coordinator.api is mock_frank_energie

    def test_site_reference_from_config_entry(self, mock_frank_energie):
        """site_reference must be read from config_entry.data."""
        entry = MockConfigEntry(
            version=1,
            domain="frank_energie",
            title="Frank Energie",
            data={"site_reference": "ref-xyz", "access_token": "tok"},
            options={},
            source="user",
            entry_id="abc",
            state="loaded",
            minor_version=1,
            unique_id="uid-xyz",
        )
        coord = FrankEnergieCoordinator(
            hass=MagicMock(),
            config_entry=entry,
            api=mock_frank_energie,
        )
        assert coord.site_reference == "ref-xyz"

    def test_site_reference_none_when_not_in_data(self, mock_frank_energie):
        """site_reference must be None when not present in config_entry.data."""
        # Create config entry without 'site_reference' key
        entry_data_without_site_ref = {
            k: v for k, v in mock_entry_data.items() if k != "site_reference"
        }
        entry = MockConfigEntry(
            version=1,
            domain="frank_energie",
            title="Frank Energie",
            data=entry_data_without_site_ref,
            options={},
            source="user",
            entry_id="no-site-ref",
            state="loaded",
            minor_version=1,
            unique_id="uid-no-site-ref",
        )
        coord = FrankEnergieCoordinator(
            hass=MagicMock(),
            config_entry=entry,
            api=mock_frank_energie,
        )
        assert coord.site_reference is None

    def test_site_reference_updates_dynamically(
        self, mock_frank_energie: AsyncMock
    ) -> None:
        """site_reference must update dynamically when config_entry.data is updated."""
        entry = MockConfigEntry(
            version=1,
            domain="frank_energie",
            title="Frank Energie",
            data={"access_token": "tok"},
            options={},
            source="user",
            entry_id="abc",
            state="loaded",
            minor_version=1,
            unique_id="uid-xyz",
        )
        coord = FrankEnergieCoordinator(
            hass=MagicMock(),
            config_entry=entry,
            api=mock_frank_energie,
        )
        assert coord.site_reference is None

        # Setup side effect to simulate async_update_entry behavior on entry.__dict__
        def mock_update_entry(entry, **kwargs):
            if "data" in kwargs:
                entry.__dict__["data"] = kwargs["data"]

        coord.hass.config_entries.async_update_entry.side_effect = mock_update_entry

        # Simulate updating config entry data during setup using the public API
        coord.hass.config_entries.async_update_entry(
            entry, data={**entry.data, "site_reference": "ref-xyz"}
        )
        assert coord.site_reference == "ref-xyz"


class TestMarkLowest4pEventFired:
    """Tests for the renamed _mark_lowest_4p_event_fired method."""

    def test_sets_last_lowest_4p_event(self, coordinator):
        """After calling _mark_lowest_4p_event_fired, _last_lowest_4p_event equals today."""
        from datetime import date

        today = date(2026, 5, 30)
        coordinator._mark_lowest_4p_event_fired(today)
        assert coordinator._last_lowest_4p_event == today

    def test_overwrites_previous_date(self, coordinator):
        """Calling _mark_lowest_4p_event_fired twice updates to the latest date."""
        from datetime import date

        old_date = date(2026, 5, 29)
        new_date = date(2026, 5, 30)
        coordinator._mark_lowest_4p_event_fired(old_date)
        coordinator._mark_lowest_4p_event_fired(new_date)
        assert coordinator._last_lowest_4p_event == new_date

    def test_does_not_affect_other_event_flags(self, coordinator):
        """_mark_lowest_4p_event_fired must not modify other event tracking attributes."""
        from datetime import date

        today = date(2026, 5, 30)
        coordinator._mark_lowest_4p_event_fired(today)
        assert coordinator._last_lowest_price_event is None
        assert coordinator._last_lowest_16p_event is None


class TestShouldFireLowest16pEvent:
    """Tests for the new _should_fire_lowest_16p_event method."""

    def test_returns_true_when_never_fired(self, coordinator):
        """Should return True when _last_lowest_16p_event is None."""
        from datetime import date

        today = date(2026, 5, 30)
        assert coordinator._should_fire_lowest_16p_event(today) is True

    def test_returns_true_when_fired_on_different_day(self, coordinator):
        """Should return True when last event was fired on a different day."""
        from datetime import date

        yesterday = date(2026, 5, 29)
        today = date(2026, 5, 30)
        coordinator._last_lowest_16p_event = yesterday
        assert coordinator._should_fire_lowest_16p_event(today) is True

    def test_returns_false_when_already_fired_today(self, coordinator):
        """Should return False when event was already fired today."""
        from datetime import date

        today = date(2026, 5, 30)
        coordinator._last_lowest_16p_event = today
        assert coordinator._should_fire_lowest_16p_event(today) is False


class TestMarkLowest16pEventFired:
    """Tests for the new _mark_lowest_16p_event_fired method."""

    def test_sets_last_lowest_16p_event(self, coordinator):
        """After calling _mark_lowest_16p_event_fired, _last_lowest_16p_event equals today."""
        from datetime import date

        today = date(2026, 5, 30)
        coordinator._mark_lowest_16p_event_fired(today)
        assert coordinator._last_lowest_16p_event == today

    def test_subsequent_should_fire_returns_false(self, coordinator):
        """After marking fired, _should_fire_lowest_16p_event must return False."""
        from datetime import date

        today = date(2026, 5, 30)
        coordinator._mark_lowest_16p_event_fired(today)
        assert coordinator._should_fire_lowest_16p_event(today) is False

    def test_does_not_affect_4p_event_flag(self, coordinator):
        """_mark_lowest_16p_event_fired must not modify _last_lowest_4p_event."""
        from datetime import date

        today = date(2026, 5, 30)
        coordinator._mark_lowest_16p_event_fired(today)
        assert coordinator._last_lowest_4p_event is None


class TestReconcileResolution:
    """Tests for the new _reconcile_resolution method."""

    def test_returns_early_when_no_api_resolution_state(self, coordinator):
        """Must return without error when _api_resolution_state is None."""
        coordinator._api_resolution_state = None
        # Should not raise
        coordinator._reconcile_resolution()

    def test_returns_early_when_config_entry_is_none(self, coordinator):
        """Must return without error when config_entry is None."""
        mock_state = MagicMock()
        mock_state.activeOption = "PT15M"
        coordinator._api_resolution_state = mock_state
        coordinator.config_entry = None
        # Should not raise
        coordinator._reconcile_resolution()

    def test_no_warning_when_values_match(self, coordinator):
        """Must not log a warning when API and config values are identical."""
        from unittest.mock import patch

        mock_state = MagicMock()
        mock_state.activeOption = "PT15M"
        coordinator._api_resolution_state = mock_state
        mock_config_entry = MagicMock()
        mock_config_entry.options = {"resolution": "PT15M"}
        coordinator.config_entry = mock_config_entry

        with patch(
            "custom_components.frank_energie.coordinator._LOGGER"
        ) as mock_logger:
            coordinator._reconcile_resolution()
            mock_logger.warning.assert_not_called()

    def test_logs_warning_when_unexpected_drift_detected(self, coordinator):
        """Must log a warning when config and API resolution values differ and no matching change is pending."""
        from unittest.mock import patch

        mock_state = MagicMock()
        mock_state.activeOption = "PT60M"
        mock_state.upcomingChange = None
        coordinator._api_resolution_state = mock_state
        mock_config_entry = MagicMock()
        mock_config_entry.options = {"resolution": "PT15M"}
        coordinator.config_entry = mock_config_entry

        with patch(
            "custom_components.frank_energie.coordinator._LOGGER"
        ) as mock_logger:
            coordinator._reconcile_resolution()
            mock_logger.warning.assert_called_once()
            warning_args = mock_logger.warning.call_args[0]
            assert (
                "drift" in warning_args[0].lower()
                or "resolution" in warning_args[0].lower()
            )

    def test_logs_debug_when_expected_drift_detected(self, coordinator):
        """Must log a debug message when config and API values differ but a matching change is pending."""
        from unittest.mock import patch

        mock_state = MagicMock()
        mock_state.activeOption = "PT60M"
        mock_state.upcomingChange = "PT15M"
        coordinator._api_resolution_state = mock_state
        mock_config_entry = MagicMock()
        mock_config_entry.options = {"resolution": "PT15M"}
        coordinator.config_entry = mock_config_entry

        with patch(
            "custom_components.frank_energie.coordinator._LOGGER"
        ) as mock_logger:
            coordinator._reconcile_resolution()
            mock_logger.debug.assert_called_once()
            debug_args = mock_logger.debug.call_args[0]
            assert (
                "drift" in debug_args[0].lower()
                or "resolution" in debug_args[0].lower()
            )

    def test_no_warning_when_api_value_is_none(self, coordinator):
        """Must not log a warning when api_value is None."""
        from unittest.mock import patch

        mock_state = MagicMock()
        mock_state.activeOption = None
        coordinator._api_resolution_state = mock_state
        mock_config_entry = MagicMock()
        mock_config_entry.options = {"resolution": "PT15M"}
        coordinator.config_entry = mock_config_entry

        with patch(
            "custom_components.frank_energie.coordinator._LOGGER"
        ) as mock_logger:
            coordinator._reconcile_resolution()
            mock_logger.warning.assert_not_called()

    def test_no_warning_when_config_value_is_none(self, coordinator):
        """Must not log a warning when config_value is None (not set)."""
        from unittest.mock import patch

        mock_state = MagicMock()
        mock_state.activeOption = "PT15M"
        coordinator._api_resolution_state = mock_state
        mock_config_entry = MagicMock()
        # options dict without 'resolution' key -> get returns None
        mock_config_entry.options = {}
        coordinator.config_entry = mock_config_entry

        with patch(
            "custom_components.frank_energie.coordinator._LOGGER"
        ) as mock_logger:
            coordinator._reconcile_resolution()
            mock_logger.warning.assert_not_called()


class TestResolutionProperty:
    """Tests for resolution selection and public price query parameters."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        (
            "is_authenticated",
            "api_active_option",
            "config_option",
            "pending_change",
            "expected_resolution",
        ),
        [
            # A valid API resolution wins even while a change is pending.
            (True, "PT60M", "PT15M", False, "PT60M"),
            (True, "PT60M", "PT15M", True, "PT60M"),
            (True, "PT15M", "PT60M", True, "PT15M"),
            (True, "pt60m", "PT15M", False, "PT60M"),
            (True, "pT15m", "PT60M", True, "PT15M"),
            (True, "UNSUPPORTED", "PT60M", False, "PT60M"),
            (True, "UNSUPPORTED", "INVALID", False, "PT15M"),
            (True, None, "PT60M", False, "PT60M"),
            (True, "", "PT60M", False, "PT60M"),
            (True, None, "INVALID", True, "PT15M"),
            # Authentication does not change resolution precedence.
            (False, "PT60M", "PT15M", False, "PT60M"),
            (False, "PT60M", "PT15M", True, "PT60M"),
            (False, "PT15M", "INVALID", False, "PT15M"),
            (False, "pt15m", "PT60M", False, "PT15M"),
            (False, "pT60m", "PT15M", True, "PT60M"),
            (False, "UNSUPPORTED", "PT60M", True, "PT60M"),
        ],
    )
    async def test_resolution_selection_and_fetch_resolution_parameter(
        self,
        coordinator: FrankEnergieCoordinator,
        is_authenticated: bool,
        api_active_option: str | None,
        config_option: str,
        pending_change: bool,
        expected_resolution: str,
    ) -> None:
        """Prefer valid API resolutions regardless of auth or pending changes."""
        from datetime import date
        from unittest.mock import PropertyMock

        del coordinator.api.is_authenticated
        type(coordinator.api).is_authenticated = PropertyMock(
            return_value=is_authenticated
        )

        mock_config_entry = MagicMock()
        mock_config_entry.options = {"resolution": config_option}
        coordinator.config_entry = mock_config_entry

        coordinator._resolution_change_pending = pending_change

        if api_active_option is not None:
            coordinator._api_resolution_state = ContractPriceResolutionState(
                active_option=api_active_option
            )
        else:
            coordinator._api_resolution_state = None

        assert coordinator.resolution == expected_resolution

        coordinator.api.prices = AsyncMock(return_value=MagicMock())
        today = date(2026, 7, 20)
        tomorrow = date(2026, 7, 21)

        await coordinator._fetch_public_prices_for_range(today, tomorrow, "NL")

        coordinator.api.prices.assert_awaited_once_with(
            today, resolution=expected_resolution
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "api_active_option", [None, 60, ["PT60M"], {"PT60M": True}]
    )
    @pytest.mark.parametrize(
        ("config_option", "expected_resolution"),
        [("PT60M", "PT60M"), ("INVALID", "PT15M")],
    )
    async def test_non_string_api_resolution_uses_fallback(
        self,
        hass: HomeAssistant,
        coordinator: FrankEnergieCoordinator,
        api_active_option: object,
        config_option: str,
        expected_resolution: str,
    ) -> None:
        """Reject malformed API fields without losing configured or default values."""
        entry = coordinator.config_entry
        assert isinstance(entry, MockConfigEntry)
        entry.add_to_hass(hass)
        hass.config_entries.async_update_entry(
            entry, options={"resolution": config_option}
        )
        await hass.async_block_till_done()
        coordinator._api_resolution_state = MagicMock(
            spec=ContractPriceResolutionState, activeOption=api_active_option
        )

        assert coordinator.resolution == expected_resolution


class TestApiResolutionProperty:
    """Tests for the new api_resolution property."""

    def test_returns_none_when_no_api_resolution_state(self, coordinator):
        """api_resolution must return None when _api_resolution_state is None."""
        coordinator._api_resolution_state = None
        assert coordinator.api_resolution is None

    def test_returns_active_option_when_state_set(self, coordinator):
        """api_resolution must return activeOption from _api_resolution_state."""
        mock_state = MagicMock()
        mock_state.activeOption = "PT15M"
        coordinator._api_resolution_state = mock_state
        assert coordinator.api_resolution == "PT15M"

    def test_returns_none_active_option_when_state_has_none(self, coordinator):
        """api_resolution must propagate None activeOption from _api_resolution_state."""
        mock_state = MagicMock()
        mock_state.activeOption = None
        coordinator._api_resolution_state = mock_state
        assert coordinator.api_resolution is None

    def test_property_is_read_only(self, coordinator):
        """api_resolution must be a read-only property."""
        import pytest

        with pytest.raises(AttributeError):
            coordinator.api_resolution = "PT60M"


class TestAsyncSetResolution:
    """Tests for the new async_set_resolution method."""

    @pytest.mark.parametrize("value", ["PT5M", "PT30M", "PT1M", "invalid"])
    async def test_rejects_unsupported_resolution_before_side_effects(
        self, coordinator: FrankEnergieCoordinator, value: str
    ) -> None:
        """Direct coordinator calls cannot persist or request another interval."""
        coordinator.api.is_authenticated = False
        coordinator.async_request_refresh = AsyncMock()
        with pytest.raises(ValueError, match="choose PT15M or PT60M"):
            await coordinator.async_set_resolution(value)
        coordinator.hass.config_entries.async_update_entry.assert_not_called()
        coordinator.async_request_refresh.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_raises_update_failed_when_no_connection_id(self, coordinator):
        """Must return early without raising when _connection_id is None."""
        coordinator._connection_id = None
        coordinator.async_request_refresh = AsyncMock()

        await coordinator.async_set_resolution("PT15M")
        coordinator.async_request_refresh.assert_not_called()

    @pytest.mark.asyncio
    async def test_raises_update_failed_when_api_returns_none(
        self, coordinator, mock_frank_energie
    ):
        """Must raise UpdateFailed when API returns None result."""
        from homeassistant.helpers.update_coordinator import UpdateFailed

        coordinator._connection_id = "conn-123"
        coordinator.async_request_refresh = AsyncMock()
        mock_frank_energie.contract_price_resolution_request_change = AsyncMock(
            return_value=None
        )

        with pytest.raises(UpdateFailed):
            await coordinator.async_set_resolution("PT15M")

    @pytest.mark.asyncio
    async def test_raises_update_failed_when_result_not_success(
        self, coordinator, mock_frank_energie
    ):
        """Must raise UpdateFailed when result.success is False."""
        from homeassistant.helpers.update_coordinator import UpdateFailed

        coordinator._connection_id = "conn-123"
        coordinator.async_request_refresh = AsyncMock()

        mock_result = MagicMock()
        mock_result.success = False
        mock_result.reason = "server_error"
        mock_frank_energie.contract_price_resolution_request_change = AsyncMock(
            return_value=mock_result
        )

        with pytest.raises(UpdateFailed, match="server_error"):
            await coordinator.async_set_resolution("PT15M")

    @pytest.mark.asyncio
    async def test_success_updates_config_entry_and_requests_refresh(
        self, coordinator, mock_frank_energie
    ):
        """On success, config entry must be updated and refresh must be requested."""
        coordinator._connection_id = "conn-123"
        coordinator.async_request_refresh = AsyncMock()

        mock_result = MagicMock()
        mock_result.success = True
        mock_result.data = MagicMock()
        mock_result.data.effectiveDate = "2026-06-01"
        mock_frank_energie.contract_price_resolution_request_change = AsyncMock(
            return_value=mock_result
        )

        await coordinator.async_set_resolution("PT60M")

        coordinator.hass.config_entries.async_update_entry.assert_called_once_with(
            coordinator.config_entry,
            options={**coordinator.config_entry.options, "resolution": "PT60M"},
        )
        coordinator.async_request_refresh.assert_called_once()

    @pytest.mark.asyncio
    async def test_api_called_with_connection_id_and_value(
        self, coordinator, mock_frank_energie
    ):
        """The API must be called with correct connection_id and resolution value."""
        coordinator._connection_id = "conn-abc"
        coordinator.async_request_refresh = AsyncMock()

        mock_result = MagicMock()
        mock_result.success = True
        mock_result.data = MagicMock()
        mock_result.data.effectiveDate = "2026-06-01"
        mock_frank_energie.contract_price_resolution_request_change = AsyncMock(
            return_value=mock_result
        )

        await coordinator.async_set_resolution("PT15M")

        mock_frank_energie.contract_price_resolution_request_change.assert_called_once_with(
            "conn-abc", "PT15M"
        )

    @pytest.mark.asyncio
    async def test_skips_config_update_when_config_entry_is_none(
        self, coordinator, mock_frank_energie
    ):
        """If config_entry becomes None inside mutation, update must be skipped without error."""
        coordinator._connection_id = "conn-123"
        coordinator.async_request_refresh = AsyncMock()

        mock_result = MagicMock()
        mock_result.success = True
        mock_result.data = MagicMock()
        mock_result.data.effectiveDate = "2026-06-01"
        mock_frank_energie.contract_price_resolution_request_change = AsyncMock(
            return_value=mock_result
        )

        # Set config_entry to None after coordinator is created
        coordinator.config_entry = None

        # Should not raise
        await coordinator.async_set_resolution("PT60M")
        coordinator.async_request_refresh.assert_called_once()

    @pytest.mark.asyncio
    async def test_refresh_called_even_after_mutation_success(
        self, coordinator, mock_frank_energie
    ):
        """async_request_refresh must always be called after a successful mutation."""
        coordinator._connection_id = "conn-999"
        coordinator.async_request_refresh = AsyncMock()

        mock_result = MagicMock()
        mock_result.success = True
        mock_result.data = None  # effectiveDate path: result.data is None
        mock_frank_energie.contract_price_resolution_request_change = AsyncMock(
            return_value=mock_result
        )

        await coordinator.async_set_resolution("PT15M")
        coordinator.async_request_refresh.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_refresh_not_called_when_connection_id_is_none(self, coordinator):
        """async_request_refresh must NOT be called when _connection_id is None."""
        coordinator._connection_id = None
        coordinator.async_request_refresh = AsyncMock()

        await coordinator.async_set_resolution("PT15M")
        coordinator.async_request_refresh.assert_not_called()

    @pytest.mark.asyncio
    async def test_error_message_contains_reason_when_result_fails(
        self, coordinator, mock_frank_energie
    ):
        """UpdateFailed message must include the reason from the API response."""
        from homeassistant.helpers.update_coordinator import UpdateFailed

        coordinator._connection_id = "conn-123"
        coordinator.async_request_refresh = AsyncMock()

        mock_result = MagicMock()
        mock_result.success = False
        mock_result.reason = "contract_locked"
        mock_frank_energie.contract_price_resolution_request_change = AsyncMock(
            return_value=mock_result
        )

        with pytest.raises(UpdateFailed, match="contract_locked"):
            await coordinator.async_set_resolution("PT15M")


@pytest.mark.asyncio
async def test_dynamic_fetch_network_errors_during_first_refresh(
    coordinator: FrankEnergieCoordinator, mock_frank_energie: AsyncMock
) -> None:
    """Test that transient network errors in dynamic fetch methods propagate only during initial refresh."""
    from python_frank_energie.exceptions import NetworkError

    coordinator.last_fetch_today = None
    mock_frank_energie.is_authenticated = True

    # Under initial refresh, it should propagate NetworkError
    mock_frank_energie.enode_chargers.side_effect = NetworkError(
        "transient network issue"
    )
    with pytest.raises(NetworkError):
        await coordinator._fetch_enode_chargers(datetime.now(UTC).date(), True)

    # Under subsequent refresh (last_fetch_today is set), it should swallow NetworkError and return None
    coordinator.last_fetch_today = datetime.now(UTC)
    result = await coordinator._fetch_enode_chargers(datetime.now(UTC).date(), True)
    assert result is None


@pytest.mark.asyncio
async def test_dynamic_fetch_non_network_errors_ignored(
    coordinator: FrankEnergieCoordinator, mock_frank_energie: AsyncMock
) -> None:
    """Test that non-network errors in dynamic fetch methods are swallowed even during initial refresh."""
    from python_frank_energie.exceptions import SmartTradingNotEnabledException

    coordinator.last_fetch_today = None
    mock_frank_energie.is_authenticated = True

    # SmartTradingNotEnabledException is a subclass of FrankEnergieException, not a network/connection error
    mock_frank_energie.smart_batteries.side_effect = SmartTradingNotEnabledException(
        "disabled"
    )
    result = await coordinator._fetch_smart_batteries(True)
    assert result is None


@pytest.mark.asyncio
async def test_fetch_contract_price_resolution_state_skips_when_unauthenticated_or_no_conn_id(
    coordinator: FrankEnergieCoordinator, mock_frank_energie: AsyncMock
) -> None:
    """Test that unauthenticated or missing connection IDs skip API fetches."""
    mock_frank_energie.is_authenticated = False
    mock_frank_energie.contract_price_resolution_state = AsyncMock()

    # Case 1: Unauthenticated
    result = await coordinator._fetch_contract_price_resolution_state("conn-123")
    assert result is None
    mock_frank_energie.contract_price_resolution_state.assert_not_called()

    # Case 2: Authenticated but connection_id is None
    mock_frank_energie.is_authenticated = True
    result = await coordinator._fetch_contract_price_resolution_state(None)
    assert result is None
    mock_frank_energie.contract_price_resolution_state.assert_not_called()


async def test_cancel_price_sources_before_start(
    coordinator: FrankEnergieCoordinator,
) -> None:
    """Cancel an eagerly started refresh before either source task runs."""
    day = date(2026, 7, 20)
    loop = asyncio.get_running_loop()
    previous_factory = loop.get_task_factory()
    with (
        patch.object(
            coordinator,
            "_fetch_public_prices_for_range",
            wraps=coordinator._fetch_public_prices_for_range,
        ) as public_fetch,
        patch.object(
            coordinator,
            "_fetch_user_prices_for_range",
            wraps=coordinator._fetch_user_prices_for_range,
        ) as user_fetch,
    ):
        # Start the parent eagerly, but deliberately queue its child tasks.
        loop.set_task_factory(None)
        try:
            refresh = asyncio.create_task(
                coordinator._fetch_price_sources(day, day, "NL"), eager_start=True
            )
            refresh.cancel()
        finally:
            loop.set_task_factory(previous_factory)

        with pytest.raises(asyncio.CancelledError):
            await refresh

        public_fetch.assert_not_called()
        user_fetch.assert_not_called()


@pytest.mark.parametrize("error", [AuthRequiredException, RefreshTokenInvalidException])
@pytest.mark.parametrize(
    ("failing_resource", "pending_resource"),
    [("prices", "user_prices"), ("user_prices", "prices")],
)
async def test_auth_failure_cancels_pending_price_source(
    coordinator: FrankEnergieCoordinator,
    mock_frank_energie: AsyncMock,
    error: type[Exception],
    failing_resource: str,
    pending_resource: str,
) -> None:
    """Propagate the original auth error only after the sibling has stopped."""
    mock_frank_energie.is_authenticated = True
    coordinator._user_country = "NL"
    day = date(2026, 7, 20)
    entered = asyncio.Event()
    release = asyncio.Event()
    cancelled = asyncio.Event()
    finished = asyncio.Event()

    async def pending(*args: object, **kwargs: object) -> None:
        """Hold an actual provider-boundary call until cancelled or released."""
        entered.set()
        try:
            async with asyncio.timeout(5):
                await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        finally:
            finished.set()

    auth_error = error("fixture authentication failure")

    async def fail(*args: object, **kwargs: object) -> None:
        """Fail authentication only when the sibling request is in flight."""
        async with asyncio.timeout(5):
            await entered.wait()
        raise auth_error

    getattr(mock_frank_energie, pending_resource).side_effect = pending
    getattr(mock_frank_energie, failing_resource).side_effect = fail

    loop = asyncio.get_running_loop()
    with patch.object(loop, "time", freezegun_api.real_monotonic):
        try:
            async with asyncio.timeout(5):
                with pytest.raises(error) as failure:
                    await coordinator._fetch_price_sources(day, day, "NL")
            assert failure.value is auth_error
            assert cancelled.is_set()
            assert finished.is_set()
        finally:
            release.set()
            if entered.is_set():
                async with asyncio.timeout(5):
                    await finished.wait()


@pytest.mark.asyncio
async def test_fetch_prices_with_fallback_unauthenticated_tomorrow_not_published(
    coordinator: FrankEnergieCoordinator, mock_frank_energie: AsyncMock
) -> None:
    """Unauthenticated tomorrow-fetch must not fall back to cached today prices.

    Regression test: when the public API hasn't published tomorrow's prices yet,
    the coordinator previously substituted `_cached_prices` (today's data) and
    returned it as if it were tomorrow's prices. `_refresh_tomorrow_cache` would
    then believe tomorrow was successfully fetched, cache a duplicate of today's
    data, and permanently skip retries for the rest of the day.
    """
    from datetime import date

    mock_frank_energie.is_authenticated = False

    today_prices = MagicMock()
    coordinator._cached_prices = today_prices

    coordinator._fetch_public_prices_for_range = AsyncMock(return_value=None)
    coordinator._fetch_user_prices_for_range = AsyncMock(return_value=None)

    result = await coordinator._fetch_prices_with_fallback(
        date(2026, 7, 20), date(2026, 7, 21), use_fallback=False
    )

    assert result is None


@pytest.mark.asyncio
async def test_fetch_prices_with_fallback_authenticated_tomorrow_not_published(
    coordinator: FrankEnergieCoordinator, mock_frank_energie: AsyncMock
) -> None:
    """Authenticated tomorrow-fetch must not fall back to cached today prices either.

    The unauthenticated guard (see the test above) explicitly returns before
    ever substituting _cached_prices for a missing public-prices response.
    For authenticated users that guard doesn't apply — is_authenticated=True
    means public_prices *does* get substituted with _cached_prices — but that
    substituted value is never actually returned for a tomorrow-fetch: every
    reachable return path in this branch is driven by user_prices (None here,
    so returns None), not public_prices. This proves that by code path, not
    just inspection.
    """
    from datetime import date

    mock_frank_energie.is_authenticated = True

    today_prices = MagicMock()
    coordinator._cached_prices = today_prices

    coordinator._fetch_public_prices_for_range = AsyncMock(return_value=None)
    coordinator._fetch_user_prices_for_range = AsyncMock(return_value=None)

    result = await coordinator._fetch_prices_with_fallback(
        date(2026, 7, 20), date(2026, 7, 21), use_fallback=False
    )

    assert result is None


@pytest.mark.asyncio
async def test_fetch_prices_with_fallback_authenticated_tomorrow_incomplete_user_prices_not_merged_with_public(
    coordinator: FrankEnergieCoordinator, mock_frank_energie: AsyncMock
) -> None:
    """Incomplete authenticated tomorrow prices must be returned as-is, not
    merged with (potentially poisoned) public prices — same "no fallback for
    tomorrow" rule that applies when user_prices is missing entirely.
    """
    from datetime import date

    mock_frank_energie.is_authenticated = True

    public_prices = MagicMock()
    coordinator._fetch_public_prices_for_range = AsyncMock(return_value=public_prices)

    # Electricity present, gas missing — incomplete, but real customer data.
    incomplete_user_prices = MagicMock()
    incomplete_user_prices.electricity.all = [MagicMock()]
    incomplete_user_prices.gas = None
    coordinator._fetch_user_prices_for_range = AsyncMock(
        return_value=incomplete_user_prices
    )

    result = await coordinator._fetch_prices_with_fallback(
        date(2026, 7, 20), date(2026, 7, 21), use_fallback=False
    )

    assert result is incomplete_user_prices
    # Must not have been merged with the concurrently-fetched public prices.
    assert result.gas is None


@pytest.mark.asyncio
async def test_fetch_prices_with_fallback_unauthenticated_today_uses_cache(
    coordinator: FrankEnergieCoordinator, mock_frank_energie: AsyncMock
) -> None:
    """Today's fetch should still fall back to cached prices on transient failure."""
    from datetime import date

    mock_frank_energie.is_authenticated = False

    today_prices = MagicMock()
    coordinator._cached_prices = today_prices

    coordinator._fetch_public_prices_for_range = AsyncMock(return_value=None)
    coordinator._fetch_user_prices_for_range = AsyncMock(return_value=None)

    result = await coordinator._fetch_prices_with_fallback(
        date(2026, 7, 19), date(2026, 7, 20), use_fallback=True
    )

    assert result is today_prices


@pytest.mark.asyncio
@pytest.mark.parametrize("country_code", ["BE", "FR"])
async def test_fetch_public_prices_for_range_uses_country_prices(
    coordinator: FrankEnergieCoordinator,
    mock_frank_energie: AsyncMock,
    country_code: str,
) -> None:
    """BE and FR public prices must go through the country-scoped 'x-country' query."""
    from datetime import date

    start_date = date(2026, 7, 22)
    end_date = date(2026, 7, 23)
    expected = MagicMock()
    mock_frank_energie.country_prices = AsyncMock(return_value=expected)

    result = await coordinator._fetch_public_prices_for_range(
        start_date, end_date, country_code
    )

    mock_frank_energie.country_prices.assert_awaited_once_with(
        country_code, start_date, end_date, coordinator.resolution
    )
    mock_frank_energie.prices.assert_not_awaited()
    assert result is expected


@pytest.mark.asyncio
async def test_fetch_public_prices_for_range_nl_uses_default_prices_query(
    coordinator: FrankEnergieCoordinator, mock_frank_energie: AsyncMock
) -> None:
    """NL (and other non-simplified markets) must keep using the default `prices()` query."""
    from datetime import date

    start_date = date(2026, 7, 22)
    end_date = date(2026, 7, 23)
    expected = MagicMock()
    mock_frank_energie.prices = AsyncMock(return_value=expected)

    result = await coordinator._fetch_public_prices_for_range(
        start_date, end_date, "NL"
    )

    mock_frank_energie.prices.assert_awaited_once_with(
        start_date, resolution=coordinator.resolution
    )
    mock_frank_energie.country_prices.assert_not_awaited()
    assert result is expected


@pytest.mark.asyncio
async def test_fetch_user_data_accepts_fr_country_code(
    coordinator: FrankEnergieCoordinator, mock_frank_energie: AsyncMock
) -> None:
    """Account countryCode 'FR' must be accepted, not silently dropped."""
    mock_frank_energie.is_authenticated = True
    coordinator._country_code = None

    user_data = MagicMock(spec=User)
    user_data.countryCode = "FR"
    user_data.connections = []
    mock_frank_energie.user = AsyncMock(return_value=user_data)
    mock_frank_energie.smart_hvac_status = AsyncMock(return_value=None)

    result = await coordinator._fetch_user_data()

    assert result is user_data
    assert coordinator._country_code == "FR"


@pytest.mark.asyncio
async def test_dynamic_fetches_skip_when_feature_disabled(
    coordinator: FrankEnergieCoordinator, mock_frank_energie: AsyncMock
) -> None:
    """Test that dynamic fetch methods skip calls when respective smart features are disabled."""
    mock_frank_energie.is_authenticated = True
    mock_frank_energie.enode_chargers = AsyncMock()
    mock_frank_energie.smart_batteries = AsyncMock()
    mock_frank_energie.enode_vehicles = AsyncMock()

    # Chargers fetch skipped when smart charging is disabled
    result_chargers = await coordinator._fetch_enode_chargers(
        datetime.now(UTC).date(), False
    )
    assert result_chargers is None
    mock_frank_energie.enode_chargers.assert_not_called()

    # Batteries fetch skipped when smart trading is disabled
    result_batteries = await coordinator._fetch_smart_batteries(False)
    assert result_batteries is None
    mock_frank_energie.smart_batteries.assert_not_called()

    # Vehicles fetch skipped when smart charging is disabled
    result_vehicles = await coordinator._fetch_enode_vehicles(False)
    assert result_vehicles is None
    mock_frank_energie.enode_vehicles.assert_not_called()


@pytest.mark.asyncio
async def test_promote_tomorrow_prices_updates_all_caches(
    coordinator: FrankEnergieCoordinator, freezer: FrozenDateTimeFactory
) -> None:
    """Test that promote_tomorrow_prices promotes tomorrow's prices to all relevant today caching fields."""
    freezer.move_to(datetime(2026, 7, 21, tzinfo=ZoneInfo(TIMEZONE_AMSTERDAM)))
    tomorrow_prices = _full_day_market_prices(date(2026, 7, 21))
    previous = _full_day_market_prices(date(2026, 7, 20))
    coordinator.cached_prices_tomorrow = tomorrow_prices
    coordinator.cached_prices = {
        DATA_ELECTRICITY: previous.electricity,
        DATA_GAS: previous.gas,
    }

    # Mock cached_prices_today
    coordinator.cached_prices_today = PricesTodayCache(
        prices_today=MagicMock(),
        data_month_summary=None,
        data_invoices=None,
        data_user=None,
        user_sites=None,
        data_period_usage=None,
        data_enode_chargers=None,
        data_smart_batteries=None,
        data_smart_battery_details=[],
        data_smart_battery_sessions=[],
        data_enode_vehicles=None,
        data_pv_systems=None,
        data_pv_summary=None,
        data_user_smart_feed_in=None,
        data_contract_price_resolution_state=None,
    )

    coordinator.promote_tomorrow_prices()

    # Assertions
    assert coordinator.cached_prices_tomorrow is None
    # The new behavior preserves the combined electricity/gas from cached_prices
    assert (
        coordinator._static_prices_today.electricity
        is coordinator.cached_prices[DATA_ELECTRICITY]
    )
    assert coordinator._static_prices_today.gas is coordinator.cached_prices[DATA_GAS]
    assert (
        coordinator._static_prices_today.energy_country
        is tomorrow_prices.energy_country
    )
    assert coordinator._static_prices_today.energy_type is tomorrow_prices.energy_type
    for commodity in (DATA_ELECTRICITY, DATA_GAS):
        published = coordinator.cached_prices[commodity].all
        series_name = "electricity" if commodity == DATA_ELECTRICITY else "gas"
        expected = [
            *getattr(previous, series_name).all,
            *getattr(tomorrow_prices, series_name).all,
        ]
        assert [
            (price.date_from, price.date_till, price.market_price, price.total)
            for price in published
        ] == [
            (price.date_from, price.date_till, price.market_price, price.total)
            for price in expected
        ]


@pytest.mark.asyncio
async def test_price_coordinator_before_window(
    mock_frank_energie, mock_config_entry, monkeypatch
) -> None:
    """Before local 13:00 with no cached tomorrow prices, the coordinator keeps
    a low-frequency (hourly) fallback interval rather than going idle."""
    # Mock utcnow to 10:00 UTC (12:00 local time CEST on May 27th)
    mock_now = datetime(2026, 5, 27, 10, 0, 0, tzinfo=ZoneInfo("UTC"))
    from homeassistant.util import dt as dt_util

    monkeypatch.setattr(dt_util, "utcnow", lambda: mock_now)

    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    price_coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )

    price_coordinator.cached_prices_tomorrow = None
    price_coordinator._adjust_update_interval(mock_now)

    assert price_coordinator.update_interval == timedelta(hours=1)


@pytest.mark.asyncio
async def test_price_coordinator_inside_window(
    mock_frank_energie, mock_config_entry, monkeypatch
) -> None:
    """Test the five-minute update interval when tomorrow prices are not cached."""
    # Mock utcnow to 12:00 UTC (14:00 local time CEST on May 27th)
    mock_now = datetime(2026, 5, 27, 12, 0, 0, tzinfo=ZoneInfo("UTC"))
    from homeassistant.util import dt as dt_util

    monkeypatch.setattr(dt_util, "utcnow", lambda: mock_now)

    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    price_coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )

    price_coordinator.cached_prices_tomorrow = None
    price_coordinator._adjust_update_interval(mock_now)

    assert price_coordinator.update_interval == timedelta(minutes=5)


@pytest.mark.asyncio
async def test_price_coordinator_skipped_when_cached(
    mock_frank_energie, mock_config_entry, monkeypatch
) -> None:
    """With tomorrow's prices already cached, the coordinator keeps a fallback
    interval (15 min at PT15M) rather than going idle."""
    # Mock utcnow to 12:00 UTC (14:00 local time CEST on May 27th)
    mock_now = datetime(2026, 5, 27, 12, 0, 0, tzinfo=ZoneInfo("UTC"))
    from homeassistant.util import dt as dt_util

    monkeypatch.setattr(dt_util, "utcnow", lambda: mock_now)

    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    price_coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )

    # Mock cached tomorrow prices as available, genuinely dated tomorrow, and
    # fetched today.
    tomorrow_prices = _full_day_market_prices(date(2026, 5, 28))
    price_coordinator.cached_prices_tomorrow = tomorrow_prices
    price_coordinator.last_fetch_tomorrow = mock_now

    price_coordinator._adjust_update_interval(mock_now)

    assert price_coordinator.update_interval == timedelta(minutes=15)


@pytest.mark.asyncio
async def test_price_coordinator_not_skipped_when_cache_poisoned(
    mock_frank_energie, mock_config_entry, monkeypatch
) -> None:
    """A same-day cache that isn't actually dated tomorrow must not silence polling.

    Regression test: trusting last_fetch_tomorrow's date alone let a poisoned
    cache set update_interval to None, which meant nothing would ever
    automatically re-trigger _async_update_data (and therefore the
    _refresh_tomorrow_cache self-heal check) again for the rest of the day.
    """
    # Mock utcnow to 12:00 UTC (14:00 local time CEST on May 27th)
    mock_now = datetime(2026, 5, 27, 12, 0, 0, tzinfo=ZoneInfo("UTC"))
    from homeassistant.util import dt as dt_util

    monkeypatch.setattr(dt_util, "utcnow", lambda: mock_now)

    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    price_coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )

    # Poisoned: claims to be fetched today, but entries are dated today too.
    poisoned_prices = _make_market_prices("2026-05-27T10:00:00.000Z")
    price_coordinator.cached_prices_tomorrow = poisoned_prices
    price_coordinator.last_fetch_tomorrow = mock_now

    price_coordinator._adjust_update_interval(mock_now)

    assert price_coordinator.update_interval == timedelta(minutes=5)


@pytest.mark.asyncio
async def test_price_coordinator_midnight_rollover(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test that promote_tomorrow_prices correctly promotes tomorrow's prices to today."""
    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    price_coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )

    freezer.move_to(datetime(2026, 7, 21, tzinfo=ZoneInfo(TIMEZONE_AMSTERDAM)))
    tomorrow_prices = _full_day_market_prices(date(2026, 7, 21))
    previous = _full_day_market_prices(date(2026, 7, 20))
    price_coordinator.cached_prices_tomorrow = tomorrow_prices
    price_coordinator.cached_prices = {
        DATA_ELECTRICITY: previous.electricity,
        DATA_GAS: previous.gas,
    }

    original_electricity = price_coordinator.cached_prices[DATA_ELECTRICITY]
    original_gas = price_coordinator.cached_prices[DATA_GAS]

    price_coordinator.promote_tomorrow_prices()

    assert price_coordinator.cached_prices_tomorrow is None

    expected_electricity = original_electricity + tomorrow_prices.electricity
    expected_gas = original_gas + tomorrow_prices.gas

    assert (
        price_coordinator.cached_prices[DATA_ELECTRICITY].all
        == expected_electricity.all
    )
    assert price_coordinator.cached_prices[DATA_GAS].all == expected_gas.all
    assert (
        price_coordinator._static_prices_today.electricity.all
        == expected_electricity.all
    )
    assert price_coordinator._static_prices_today.gas.all == expected_gas.all


@pytest.mark.parametrize(
    ("local_midnight", "old_day", "new_day", "following_day"),
    (
        (
            "2026-01-01",
            "2025-12-30T23:00:00.000Z",
            "2025-12-31T23:00:00.000Z",
            "2026-01-01T23:00:00.000Z",
        ),
        (
            "2026-07-21",
            "2026-07-19T22:00:00.000Z",
            "2026-07-20T22:00:00.000Z",
            "2026-07-21T22:00:00.000Z",
        ),
    ),
    ids=("winter-cet", "summer-cest"),
)
def test_midnight_rollover_clears_tomorrow_cache_for_multi_day_prices(
    mock_frank_energie,
    mock_config_entry,
    freezer,
    local_midnight: str,
    old_day: str,
    new_day: str,
    following_day: str,
) -> None:
    """Always invalidate the former tomorrow cache at Amsterdam midnight."""
    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )
    previous_prices = _make_market_prices(old_day)
    future_prices = _make_market_prices(new_day, following_day)
    coordinator.cached_prices = {
        DATA_ELECTRICITY: previous_prices.electricity,
        DATA_GAS: previous_prices.gas,
    }
    coordinator.cached_prices_tomorrow = future_prices
    coordinator.last_fetch_tomorrow = datetime(2026, 1, 1, tzinfo=UTC)

    freezer.move_to(
        datetime.fromisoformat(local_midnight).replace(
            tzinfo=ZoneInfo(TIMEZONE_AMSTERDAM)
        )
    )
    coordinator.promote_tomorrow_prices()

    assert coordinator.cached_prices_tomorrow is None
    assert coordinator.last_fetch_tomorrow is None
    assert coordinator._static_prices_today is not None
    assert {
        price.date_from for price in coordinator._static_prices_today.electricity.all
    } >= {
        datetime.fromisoformat(new_day.replace("Z", "+00:00")),
        datetime.fromisoformat(following_day.replace("Z", "+00:00")),
    }


@pytest.mark.parametrize("cache_loaded", (False, True))
def test_midnight_rollover_clears_fetch_marker_without_promotable_data(
    mock_frank_energie, mock_config_entry, freezer, cache_loaded: bool
) -> None:
    """Clear yesterday's tomorrow status even when promotion cannot proceed."""
    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )
    coordinator.cached_prices_tomorrow = (
        _make_market_prices("2026-07-20T22:00:00.000Z") if cache_loaded else None
    )
    coordinator.last_fetch_tomorrow = datetime(2026, 7, 20, 12, tzinfo=UTC)
    if cache_loaded:
        # A populated tomorrow cache but no today source must exercise the
        # explicit no-source cleanup path, not the normal promotion.
        coordinator.cached_prices = None
        coordinator.data = None
    freezer.move_to(datetime(2026, 7, 21, tzinfo=ZoneInfo(TIMEZONE_AMSTERDAM)))

    coordinator.promote_tomorrow_prices()

    assert coordinator.cached_prices_tomorrow is None
    assert coordinator.last_fetch_tomorrow is None


@pytest.mark.parametrize(("old_minutes", "new_minutes"), [(15, 60), (60, 15)])
async def test_price_coordinator_midnight_rollover_resolution_mismatch(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    old_minutes: int,
    new_minutes: int,
) -> None:
    """Promote a new resolution without discarding real previous-day intervals."""
    tz = ZoneInfo(TIMEZONE_AMSTERDAM)
    today = date(2026, 7, 21)
    freezer.move_to(datetime.combine(today, datetime.min.time(), tz))
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    previous = _full_day_market_prices(
        today - timedelta(days=1), electricity_minutes=old_minutes
    )
    incoming = _full_day_market_prices(today, electricity_minutes=new_minutes)
    coordinator._static_prices_today = previous
    coordinator.cached_prices = {
        DATA_ELECTRICITY: previous.electricity,
        DATA_GAS: previous.gas,
    }
    coordinator.cached_prices_tomorrow = incoming

    coordinator.promote_tomorrow_prices()

    electricity = coordinator._static_prices_today.electricity
    assert electricity.resolution_minutes == new_minutes
    assert electricity.all == previous.electricity.all + incoming.electricity.all
    assert electricity.previous_hour is not None
    assert coordinator.cached_prices_tomorrow is None


@pytest.mark.asyncio
async def test_promote_tomorrow_prices_rejects_stale_multi_day_old_cache(
    mock_frank_energie, mock_config_entry, freezer
) -> None:
    """Promotion must not merge a tomorrow-cache that isn't dated for the new today.

    Regression test: unlike _refresh_tomorrow_cache and _adjust_update_interval,
    promote_tomorrow_prices trusted cached_prices_tomorrow unconditionally. In
    normal operation _refresh_tomorrow_cache always clears anything not
    fetched today before every 13:00+ run, so this couldn't happen — but if a
    whole day is ever skipped (HA down across it) days-old prices would
    otherwise get merged straight into "today" with no validation at all.
    """
    tz = ZoneInfo(TIMEZONE_AMSTERDAM)

    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )

    existing_today = _make_market_prices("2026-07-19T10:00:00.000Z")
    coordinator._static_prices_today = existing_today
    coordinator.cached_prices = {
        DATA_ELECTRICITY: existing_today.electricity,
        DATA_GAS: existing_today.gas,
    }

    # Three days stale: last genuinely fetched for 2026-07-20, but midnight
    # rollover is now happening for 2026-07-23 (e.g. HA was down in between).
    stale_prices = _make_market_prices("2026-07-19T22:00:00.000Z")
    coordinator.cached_prices_tomorrow = stale_prices
    coordinator.last_fetch_tomorrow = datetime(2026, 7, 19, 12, 0, tzinfo=UTC)

    freezer.move_to(datetime(2026, 7, 23, 0, 0, tzinfo=tz))
    coordinator.promote_tomorrow_prices()

    assert coordinator.cached_prices_tomorrow is None
    assert coordinator.last_fetch_tomorrow is None
    # Today's prices must be untouched, not poisoned with the stale merge.
    assert coordinator._static_prices_today is existing_today


@pytest.mark.asyncio
async def test_full_day_cycle_fetch_promote_refetch(
    mock_frank_energie, mock_config_entry, freezer
) -> None:
    """Simulate three real days end-to-end through the actual production entry point.

    FrankEnergiePriceCoordinator fully overrides _async_update_data (it does
    NOT use the base class's _refresh_today_cache/_fetch_today_data at all —
    those are dead code in production, since every real coordinator subclass
    replaces _async_update_data). So driving _refresh_tomorrow_cache directly,
    as the previous version of this test did, exercised real logic but not
    the real entry point or the real "today" fetch path
    (_fetch_prices_with_fallback + _carry_forward_previous_day).

    This drives the actual await coordinator._async_update_data() HA calls,
    for Day 1 -> Day 2 -> Day 3 -> (into Day 4), with a midnight
    promote_tomorrow_prices() between each pair — matching production, where
    that call comes from __init__.py's independent midnight scheduler, not
    from _async_update_data itself. Each day also does a second call 5
    minutes later, mirroring the real 5-minute in-window polling, to confirm
    the second call is a genuine no-op (matches the observed real-world log:
    fetch completes one cycle, "update interval changed to None" appears
    only on the next).
    """
    from datetime import date

    tz = ZoneInfo(TIMEZONE_AMSTERDAM)
    day1, day2, day3, day4 = (
        date(2026, 7, 20),
        date(2026, 7, 21),
        date(2026, 7, 22),
        date(2026, 7, 23),
    )

    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    settings_coordinator.data = {}

    coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )
    coordinator._fetch_contract_price_resolution_state = AsyncMock(return_value=None)
    coordinator.store.async_save = AsyncMock()

    # "Today" fetches, keyed by the local date being fetched as of.
    today_fetches = {
        day1: _full_day_market_prices(day1),
        day2: _full_day_market_prices(day2),
        day3: _full_day_market_prices(day3),
    }
    # "Tomorrow" fetches, keyed by the tomorrow date being fetched.
    tomorrow_fetches = {
        day2: _full_day_market_prices(day2),
        day3: _full_day_market_prices(day3),
        day4: _full_day_market_prices(day4),
    }

    async def fake_fetch_prices_with_fallback(start_date, end_date, use_fallback=True):
        return today_fetches[start_date]

    async def fake_fetch_tomorrow_data(tomorrow):
        return tomorrow_fetches[tomorrow]

    coordinator._fetch_prices_with_fallback = AsyncMock(
        side_effect=fake_fetch_prices_with_fallback
    )
    coordinator._fetch_tomorrow_data = AsyncMock(side_effect=fake_fetch_tomorrow_data)

    for today, tomorrow in ((day1, day2), (day2, day3), (day3, day4)):
        # --- {today}, 13:00 local: the real update cycle fetches tomorrow ---
        freezer.move_to(datetime(today.year, today.month, today.day, 13, 0, tzinfo=tz))
        now_utc_first = dt_util.utcnow()

        result = await coordinator._async_update_data()

        assert coordinator.cached_prices_tomorrow is tomorrow_fetches[tomorrow]
        assert coordinator.last_fetch_tomorrow == now_utc_first
        assert (
            result[DATA_ELECTRICITY].all[-1].date_from.astimezone(tz).date() == tomorrow
        )
        tomorrow_fetch_calls_after_first = coordinator._fetch_tomorrow_data.call_count
        today_fetch_calls_after_first = (
            coordinator._fetch_prices_with_fallback.call_count
        )

        # --- {today}, 13:05 local: next in-window tick must be a pure no-op ---
        freezer.move_to(datetime(today.year, today.month, today.day, 13, 5, tzinfo=tz))
        await coordinator._async_update_data()

        assert (
            coordinator._fetch_tomorrow_data.call_count
            == tomorrow_fetch_calls_after_first
        )
        # Today's fetch must also skip re-fetching once already done today —
        # the live _async_update_data has its own separate freshness check
        # for this (last_fetch_today.date() == today), distinct from
        # _refresh_tomorrow_cache's.
        assert (
            coordinator._fetch_prices_with_fallback.call_count
            == today_fetch_calls_after_first
        )
        # Stays alive on the fallback interval rather than going idle.
        assert coordinator.update_interval == timedelta(minutes=15)

        # --- Midnight {today} -> {tomorrow}: promote tomorrow's cache ---
        freezer.move_to(
            datetime(tomorrow.year, tomorrow.month, tomorrow.day, 0, 0, tzinfo=tz)
        )
        coordinator.promote_tomorrow_prices()

        assert coordinator.cached_prices_tomorrow is None
        assert (
            coordinator._static_prices_today.electricity.all[-1]
            .date_from.astimezone(tz)
            .date()
            == tomorrow
        )
        # The old day's fetch marker must be cleared with its tomorrow cache.
        assert coordinator.last_fetch_tomorrow is None


@pytest.mark.asyncio
async def test_full_day_cycle_survives_contract_resolution_change(
    mock_frank_energie, mock_config_entry, freezer
) -> None:
    """A real end-to-end contract resolution change (PT15M -> PT60M) must not
    crash the update or make "today" sensors go unavailable, across the
    transition day and into the day after.

    Drives the same real entry points as test_full_day_cycle_fetch_promote_refetch
    (_async_update_data + promote_tomorrow_prices), but with day1's "today" fetch
    at 15-minute resolution and day1's "tomorrow" fetch already at 60-minute
    resolution — the exact shape of a genuine in-progress contract resolution
    change reported in production. Confirms three things:
    1. Day 1's live aggregation survives the mismatch and keeps both today's
       and tomorrow's entries visible (regression: an earlier fix dropped
       today's entries in favor of tomorrow's here).
    2. Midnight promotion still cleanly adopts the new (60-minute) resolution.
    3. Day 2 onward, now that both sides agree on resolution, merging goes
       through the normal path with no further conflict.
    """
    from datetime import date

    tz = ZoneInfo(TIMEZONE_AMSTERDAM)
    day1, day2, day3 = date(2026, 7, 31), date(2026, 8, 1), date(2026, 8, 2)

    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    settings_coordinator.data = {}

    coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )
    coordinator._fetch_contract_price_resolution_state = AsyncMock(return_value=None)
    coordinator.store.async_save = AsyncMock()

    day1_today = _full_day_market_prices(day1, electricity_minutes=15)
    day1_tomorrow = _full_day_market_prices(
        day2, electricity_minutes=60
    )  # day2, already on the new resolution
    day2_tomorrow = _full_day_market_prices(
        day3, electricity_minutes=60
    )  # day3, resolution has settled

    today_fetches = {day1: day1_today}
    tomorrow_fetches = {day2: day1_tomorrow, day3: day2_tomorrow}

    async def fake_fetch_prices_with_fallback(start_date, end_date, use_fallback=True):
        return today_fetches[start_date]

    async def fake_fetch_tomorrow_data(tomorrow):
        return tomorrow_fetches[tomorrow]

    coordinator._fetch_prices_with_fallback = AsyncMock(
        side_effect=fake_fetch_prices_with_fallback
    )
    coordinator._fetch_tomorrow_data = AsyncMock(side_effect=fake_fetch_tomorrow_data)

    # --- Day 1, 13:00: today=15min, tomorrow=60min. Must not crash. ---
    freezer.move_to(datetime(day1.year, day1.month, day1.day, 13, 0, tzinfo=tz))
    result = await coordinator._async_update_data()

    merged_electricity = result[DATA_ELECTRICITY]
    assert len(merged_electricity.today) == 96
    assert merged_electricity.today[0].date_from.astimezone(tz).date() == day1
    assert len(merged_electricity.tomorrow) == 24
    assert merged_electricity.tomorrow[0].date_from.astimezone(tz).date() == day2

    # --- Midnight day1 -> day2: promote tomorrow's (60min) cache ---
    freezer.move_to(datetime(day2.year, day2.month, day2.day, 0, 0, tzinfo=tz))
    coordinator.promote_tomorrow_prices()

    assert coordinator.cached_prices_tomorrow is None
    assert coordinator._static_prices_today.electricity.resolution_minutes == 60
    assert (
        coordinator._static_prices_today.electricity.all[-1]
        .date_from.astimezone(tz)
        .date()
        == day2
    )

    # --- Day 2, 13:00: both sides now agree on 60min, no more conflict ---
    freezer.move_to(datetime(day2.year, day2.month, day2.day, 13, 0, tzinfo=tz))
    # day2's "today" prices are already the ones promoted at midnight (60min).
    coordinator.last_fetch_today = None  # force a live "today" re-check this cycle
    coordinator._fetch_prices_with_fallback = AsyncMock(
        side_effect=lambda *a, **kw: coordinator._static_prices_today
    )

    result_day2 = await coordinator._async_update_data()

    assert coordinator.cached_prices_tomorrow is day2_tomorrow
    assert len(result_day2[DATA_ELECTRICITY].tomorrow) == 24
    assert (
        result_day2[DATA_ELECTRICITY].tomorrow[0].date_from.astimezone(tz).date()
        == day3
    )


@pytest.mark.asyncio
async def test_async_update_data_falls_back_to_cached_today_on_fetch_failure(
    mock_frank_energie, mock_config_entry, freezer
) -> None:
    """A failed today-fetch must fall back to cached data instead of failing the update.

    Coverage gap left by removing the dead _fetch_today_data/_get_static_data
    path: FrankEnergiePriceCoordinator's real _async_update_data has its own,
    different fallback-on-exception logic for today's fetch (checking
    electricity/gas .current instead of a date-range check), which had no
    test coverage of its own — the old tests exercised the dead method's
    version of this behavior, not the live one.
    """
    tz = ZoneInfo(TIMEZONE_AMSTERDAM)

    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    settings_coordinator.data = {}

    coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )
    coordinator._fetch_contract_price_resolution_state = AsyncMock(return_value=None)
    coordinator.store.async_save = AsyncMock()
    coordinator._fetch_tomorrow_data = AsyncMock(return_value=None)

    freezer.move_to(datetime(2026, 7, 20, 13, 0, tzinfo=tz))

    # Valid cached "today" data whose current entry covers this exact moment —
    # the fallback check requires both electricity AND gas to have a .current
    # entry, so (unlike _make_market_prices' always-empty gas) both need data.
    from python_frank_energie.models import MarketPrices, PriceData

    cached_today = MarketPrices(
        electricity=_make_market_prices("2026-07-20T11:00:00.000Z").electricity,
        gas=PriceData(
            [
                {
                    "from": "2026-07-20T11:00:00.000Z",
                    "till": "2026-07-20T11:15:00.000Z",
                    "marketPrice": 0.5,
                    "marketPriceTax": 0.1,
                    "sourcingMarkupPrice": 0.05,
                    "energyTaxPrice": 0.3,
                }
            ],
            energy_type="gas",
        ),
        energy_country="NL",
    )
    coordinator._static_prices_today = cached_today

    coordinator._fetch_prices_with_fallback = AsyncMock(
        side_effect=RequestException("simulated network error")
    )

    result = await coordinator._async_update_data()

    assert result[DATA_ELECTRICITY] is cached_today.electricity
    assert coordinator.last_fetch_today is None  # fallback path never updates it


@pytest.mark.asyncio
async def test_async_update_data_raises_when_fetch_fails_and_no_valid_cache(
    mock_frank_energie, mock_config_entry, freezer
) -> None:
    """A failed today-fetch with nothing valid to fall back to must raise UpdateFailed."""
    tz = ZoneInfo(TIMEZONE_AMSTERDAM)

    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    settings_coordinator.data = {}

    coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )
    coordinator._fetch_contract_price_resolution_state = AsyncMock(return_value=None)
    coordinator.store.async_save = AsyncMock()

    freezer.move_to(datetime(2026, 7, 20, 13, 0, tzinfo=tz))

    assert coordinator._static_prices_today is None  # nothing cached yet

    coordinator._fetch_prices_with_fallback = AsyncMock(
        side_effect=RequestException("simulated network error")
    )

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


@pytest.mark.asyncio
async def test_full_day_cycle_recovers_when_first_attempt_is_poisoned(
    mock_frank_energie, mock_config_entry, freezer
) -> None:
    """A day whose first 13:00 attempt is poisoned must still self-heal via retry.

    Reported in the wild: the fix worked for one day, then failed the next.
    This simulates the shape of that report directly — Day 2's first fetch
    attempt at 13:00 comes back non-empty but dated for today instead of
    tomorrow (the API echo case), and only the retry a few minutes later
    (as _adjust_update_interval's 5-minute in-window polling would trigger)
    actually gets tomorrow's real data. Confirms two things stay true across
    a poisoned attempt: the coordinator does not go idle after it (so the
    retry can happen automatically), and the retry itself succeeds cleanly.
    """
    from datetime import date

    tz = ZoneInfo(TIMEZONE_AMSTERDAM)
    day1, day2, day3 = date(2026, 7, 20), date(2026, 7, 21), date(2026, 7, 22)

    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )

    # --- Day 1, 13:00: fetch succeeds cleanly, same as the happy path ---
    freezer.move_to(datetime(2026, 7, 20, 13, 0, tzinfo=tz))
    now_utc_1 = dt_util.utcnow()

    day1_today_prices = _full_day_market_prices(day1)
    coordinator._static_prices_today = day1_today_prices
    coordinator.cached_prices = {
        DATA_ELECTRICITY: day1_today_prices.electricity,
        DATA_GAS: day1_today_prices.gas,
    }

    day2_prices = _full_day_market_prices(day2)
    coordinator._fetch_tomorrow_data = AsyncMock(return_value=day2_prices)
    await coordinator._refresh_tomorrow_cache(day1, day2, now_utc_1)
    coordinator._adjust_update_interval(now_utc_1)

    assert coordinator.cached_prices_tomorrow is day2_prices
    # Stays alive on the fallback interval rather than going idle.
    assert coordinator.update_interval == timedelta(minutes=15)

    # --- Midnight Day 1 -> Day 2 ---
    freezer.move_to(datetime(2026, 7, 21, 0, 0, tzinfo=tz))
    coordinator.promote_tomorrow_prices()
    assert coordinator.cached_prices_tomorrow is None

    # --- Day 2, 13:00: first attempt is poisoned (echoes today's date) ---
    freezer.move_to(datetime(2026, 7, 21, 13, 0, tzinfo=tz))
    now_utc_2_first = dt_util.utcnow()

    poisoned_response = _make_market_prices(
        "2026-07-21T10:00:00.000Z"
    )  # today, not tomorrow
    coordinator._fetch_tomorrow_data = AsyncMock(return_value=poisoned_response)

    result_first_attempt = await coordinator._refresh_tomorrow_cache(
        day2, day3, now_utc_2_first
    )
    coordinator._adjust_update_interval(now_utc_2_first)

    assert result_first_attempt is None
    assert coordinator.cached_prices_tomorrow is None
    assert coordinator.last_fetch_tomorrow is None
    # Must not go idle — the retry needs the polling loop to still be running.
    assert coordinator.update_interval == timedelta(minutes=5)

    # --- Day 2, 13:05: retry gets the real data ---
    freezer.move_to(datetime(2026, 7, 21, 13, 5, tzinfo=tz))
    now_utc_2_retry = dt_util.utcnow()

    day3_prices = _full_day_market_prices(day3)
    coordinator._fetch_tomorrow_data = AsyncMock(return_value=day3_prices)

    result_retry = await coordinator._refresh_tomorrow_cache(
        day2, day3, now_utc_2_retry
    )
    coordinator._adjust_update_interval(now_utc_2_retry)

    assert result_retry is day3_prices
    assert coordinator.cached_prices_tomorrow is day3_prices
    assert coordinator.last_fetch_tomorrow == now_utc_2_retry
    # Stays alive on the fallback interval rather than going idle.
    assert coordinator.update_interval == timedelta(minutes=15)


@pytest.mark.asyncio
async def test_carry_forward_previous_day_merges_yesterday_tail(
    mock_frank_energie: AsyncMock, mock_config_entry: MockConfigEntry
) -> None:
    """A live today-only fetch across midnight must keep yesterday's tail.

    Regression test: promote_tomorrow_prices only merges yesterday's prices
    with the already-cached tomorrow prices at exactly 00:00 local time. If
    tomorrow's prices weren't cached yet when midnight hit (late API
    publication, a failed fetch, a restart), promotion has nothing to
    promote, and _async_update_data instead does a live, today-only fetch.
    Without carrying yesterday's cached prices forward, that fetch replaced
    `_static_prices_today` outright and `previous_hour` had no matching entry
    for the entire first hour of the new day.
    """
    from datetime import date

    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    price_coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )

    # Amsterdam is UTC+2 in July (CEST): 21:00 UTC on the 20th is 23:00 local
    # on the 20th (yesterday), and 22:00 UTC on the 20th is 00:00 local on
    # the 21st (the new "today").
    price_coordinator._static_prices_today = _make_market_prices(
        "2026-07-20T21:00:00.000Z"
    )

    new_today = date(2026, 7, 21)
    fresh_today_prices = _make_market_prices("2026-07-20T22:00:00.000Z")

    merged = price_coordinator._carry_forward_previous_day(
        fresh_today_prices, new_today
    )

    dates = {p.date_from for p in merged.electricity.all}
    assert datetime(2026, 7, 20, 21, 0, tzinfo=UTC) in dates
    assert datetime(2026, 7, 20, 22, 0, tzinfo=UTC) in dates


@pytest.mark.asyncio
async def test_carry_forward_previous_day_preserves_partial_same_day_cache(
    mock_frank_energie: AsyncMock, mock_config_entry: MockConfigEntry
) -> None:
    """A partial same-day refresh must not erase a valid cached interval."""
    from datetime import date

    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    price_coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )

    today = date(2026, 7, 21)
    price_coordinator._static_prices_today = _make_market_prices(
        "2026-07-21T10:00:00.000Z"
    )
    fresh_today_prices = _make_market_prices("2026-07-21T11:00:00.000Z")

    result = price_coordinator._carry_forward_previous_day(fresh_today_prices, today)

    assert result.electricity.all == (
        price_coordinator._static_prices_today.electricity.all
        + fresh_today_prices.electricity.all
    )


@pytest.mark.asyncio
async def test_carry_forward_previous_day_prunes_older_than_yesterday(
    mock_frank_energie: AsyncMock, mock_config_entry: MockConfigEntry
) -> None:
    """Stale multi-day-old cached data must not accumulate forever."""
    from datetime import date

    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    price_coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )

    # Cached data is two days stale (e.g. HA was offline over midnight twice):
    # 21:00 UTC on the 19th is 23:00 local on the 19th.
    price_coordinator._static_prices_today = _make_market_prices(
        "2026-07-19T21:00:00.000Z"
    )

    new_today = date(2026, 7, 21)
    fresh_today_prices = _make_market_prices("2026-07-20T22:00:00.000Z")

    merged = price_coordinator._carry_forward_previous_day(
        fresh_today_prices, new_today
    )

    dates = {p.date_from for p in merged.electricity.all}
    assert datetime(2026, 7, 19, 21, 0, tzinfo=UTC) not in dates
    assert datetime(2026, 7, 20, 22, 0, tzinfo=UTC) in dates


@pytest.mark.parametrize(("old_minutes", "new_minutes"), [(15, 60), (60, 15)])
async def test_carry_forward_previous_day_preserves_mixed_resolution(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    old_minutes: int,
    new_minutes: int,
) -> None:
    """Keep prior-day intervals at their original resolution."""
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    today = date(2026, 7, 21)
    previous = _full_day_market_prices(
        today - timedelta(days=1), electricity_minutes=old_minutes
    )
    incoming = _full_day_market_prices(today, electricity_minutes=new_minutes)
    coordinator._static_prices_today = previous

    result = coordinator._carry_forward_previous_day(incoming, today)

    assert result.electricity.all == previous.electricity.all + incoming.electricity.all
    assert result.electricity.resolution_minutes == new_minutes
    assert len(previous.electricity.all) == 24 * 60 // old_minutes


@pytest.mark.asyncio
async def test_sub_coordinators_properties(
    mock_frank_energie, mock_config_entry
) -> None:
    """Test default properties and intervals of sub-coordinators."""
    hass = MagicMock()
    settings = FrankEnergieSettingsCoordinator(
        hass, mock_config_entry, mock_frank_energie
    )
    price = FrankEnergiePriceCoordinator(
        hass, mock_config_entry, mock_frank_energie, settings
    )
    battery = FrankEnergieBatteryCoordinator(
        hass, mock_config_entry, mock_frank_energie, settings
    )
    charger = FrankEnergieChargerCoordinator(
        hass, mock_config_entry, mock_frank_energie, settings
    )
    pv = FrankEnergiePVCoordinator(
        hass, mock_config_entry, mock_frank_energie, settings
    )
    vehicle = FrankEnergieVehicleCoordinator(
        hass, mock_config_entry, mock_frank_energie, settings
    )
    stats = FrankEnergieStatisticsCoordinator(
        hass, mock_config_entry, mock_frank_energie, settings
    )

    assert settings.update_interval == timedelta(hours=24)
    assert price.update_interval is None
    assert battery.update_interval == timedelta(minutes=5)
    assert charger.update_interval == timedelta(minutes=5)
    assert pv.update_interval == timedelta(minutes=5)
    assert vehicle.update_interval == timedelta(minutes=15)
    assert stats.update_interval == timedelta(hours=1)


@pytest.mark.asyncio
async def test_async_update_enode_charge_settings_optimistic_cache(
    coordinator, mock_frank_energie, create_mock_vehicle
) -> None:
    """Test optimistic cache updates for all mutation fields in async_update_enode_charge_settings."""
    from custom_components.frank_energie.const import DATA_ENODE_VEHICLES
    from datetime import datetime
    from unittest.mock import MagicMock

    vehicle_id = "veh_123"
    mock_vehicle = create_mock_vehicle(
        vehicle_id=vehicle_id,
        charge_settings_kwargs={
            "is_smart_charging_enabled": False,
            "min_charge_limit": 20,
            "max_charge_limit": 80,
        },
    )
    mock_vehicles = MagicMock()
    mock_vehicles.vehicles = [mock_vehicle]
    coordinator.data = {DATA_ENODE_VEHICLES: mock_vehicles}

    # Successful mutation
    mock_frank_energie.enode_update_vehicle_charge_settings.return_value = True

    dt_str = "2026-05-29T08:30:00+00:00"
    mutations = {
        "deadline": dt_str,
        "isSmartChargingEnabled": True,
        "isSolarChargingEnabled": True,
        "minChargeLimit": 30,
        "maxChargeLimit": 90,
        "initialCharge": 15.0,
        "hourMonday": 480,
        "hourTuesday": 490,
        "hourWednesday": 500,
        "hourThursday": 510,
        "hourFriday": 520,
        "hourSaturday": 530,
        "hourSunday": 540,
    }

    success = await coordinator.async_update_enode_charge_settings(
        vehicle_id, is_vehicle=True, mutations=mutations
    )

    assert success is True
    assert mock_vehicle.charge_settings.deadline == datetime.fromisoformat(dt_str)
    assert mock_vehicle.charge_settings.is_smart_charging_enabled is True
    assert mock_vehicle.charge_settings.is_solar_charging_enabled is True
    assert mock_vehicle.charge_settings.min_charge_limit == 30
    assert mock_vehicle.charge_settings.max_charge_limit == 90
    assert mock_vehicle.charge_settings.initial_charge == pytest.approx(15.0)
    assert mock_vehicle.charge_settings.hour_monday == 480
    assert mock_vehicle.charge_settings.hour_tuesday == 490
    assert mock_vehicle.charge_settings.hour_wednesday == 500
    assert mock_vehicle.charge_settings.hour_thursday == 510
    assert mock_vehicle.charge_settings.hour_friday == 520
    assert mock_vehicle.charge_settings.hour_saturday == 530
    assert mock_vehicle.charge_settings.hour_sunday == 540


def test_merge_price_history_rejects_incompatible_commodity() -> None:
    """Never merge price series with conflicting energy identities."""
    today = date(2026, 7, 21)
    cached = _full_day_price_data(today - timedelta(days=1), "gas", 60)
    incoming = _full_day_price_data(today, "electricity", 15)
    assert (
        FrankEnergieCoordinator._merge_price_history(cached, incoming, today)
        is incoming
    )


@pytest.mark.asyncio
async def test_price_data_after_with_real_pricedata() -> None:
    """Filter a real multi-day PriceData without losing resolution metadata."""
    from datetime import date, timezone
    from python_frank_energie.models import PriceData

    raw_today = {
        "from": "2026-07-19T22:00:00.000Z",
        "till": "2026-07-19T22:15:00.000Z",
        "marketPrice": 0.1,
        "marketPriceTax": 0.02,
        "sourcingMarkupPrice": 0.01,
        "energyTaxPrice": 0.1,
    }
    raw_day_after = {
        "from": "2026-07-20T22:00:00.000Z",
        "till": "2026-07-20T22:15:00.000Z",
        "marketPrice": 0.2,
        "marketPriceTax": 0.02,
        "sourcingMarkupPrice": 0.01,
        "energyTaxPrice": 0.1,
    }
    multi_day_electricity = PriceData(
        [raw_today, raw_day_after], energy_type="electricity"
    )
    empty_gas = PriceData([], energy_type="gas")

    new_today = date(2026, 7, 20)

    remaining_electricity = FrankEnergiePriceCoordinator._price_data_after(
        multi_day_electricity, new_today
    )
    remaining_gas = FrankEnergiePriceCoordinator._price_data_after(empty_gas, new_today)

    assert remaining_electricity is not None
    assert len(remaining_electricity.all) == 1
    assert remaining_electricity.all[0].date_from == datetime(
        2026, 7, 20, 22, 0, tzinfo=timezone.utc
    )
    # Metadata (e.g. resolution) must survive the rebuild.
    assert remaining_electricity.resolution_minutes == 15
    assert remaining_gas is None


def _make_market_prices(*entry_date_isos: str):
    """Build a minimal real MarketPrices with one electricity entry per given ISO start."""
    return _make_market_prices_with_resolution(15, *entry_date_isos)


def _make_market_prices_with_resolution(
    resolution_minutes: int, *entry_date_isos: str
) -> MarketPrices:
    """Build a minimal real MarketPrices with entries spaced `resolution_minutes` apart."""
    from datetime import timedelta as _timedelta

    raw_prices = []
    for entry_date_iso in entry_date_isos:
        entry_start = datetime.fromisoformat(entry_date_iso.replace("Z", "+00:00"))
        raw_prices.append(
            {
                "from": entry_date_iso,
                "till": (
                    entry_start + _timedelta(minutes=resolution_minutes)
                ).isoformat(),
                "marketPrice": 0.1,
                "marketPriceTax": 0.02,
                "sourcingMarkupPrice": 0.01,
                "energyTaxPrice": 0.1,
            }
        )
    electricity = PriceData(raw_prices, energy_type="electricity")
    gas = PriceData([], energy_type="gas")
    return MarketPrices(electricity=electricity, gas=gas, energy_country="NL")


@pytest.mark.asyncio
async def test_refresh_tomorrow_cache_detects_poisoned_same_day_cache(
    coordinator: FrankEnergieCoordinator,
) -> None:
    """A same-day cache whose entries aren't actually dated for tomorrow must be discarded.

    Regression test for a real post-release bug report: a cache poisoned by
    the (now-fixed) unauthenticated tomorrow-fetch bug has last_fetch_tomorrow
    dated today, so the short-circuit treated it as a legitimate same-day
    fetch forever — surviving reloads, restarts, and the manual refresh
    button, since nothing ever re-validated the cached data against the date
    it claims to represent.
    """
    from datetime import date

    today = date(2026, 7, 20)
    tomorrow = date(2026, 7, 21)
    now_utc = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)

    # Poisoned: claims to be fetched "today", but its entries are dated today,
    # not tomorrow (exactly what the old bug produced).
    coordinator.cached_prices_tomorrow = _make_market_prices("2026-07-20T10:00:00.000Z")
    coordinator.last_fetch_tomorrow = now_utc

    fresh_tomorrow_prices = _make_market_prices("2026-07-20T22:00:00.000Z")
    coordinator._fetch_tomorrow_data = AsyncMock(return_value=fresh_tomorrow_prices)

    result = await coordinator._refresh_tomorrow_cache(today, tomorrow, now_utc)

    coordinator._fetch_tomorrow_data.assert_called_once()
    assert result is fresh_tomorrow_prices
    assert coordinator.cached_prices_tomorrow is fresh_tomorrow_prices


@pytest.mark.asyncio
async def test_refresh_tomorrow_cache_returns_valid_same_day_cache(
    coordinator: FrankEnergieCoordinator,
) -> None:
    """A genuinely valid same-day cache must still short-circuit without an API call."""
    from datetime import date

    today = date(2026, 7, 20)
    tomorrow = date(2026, 7, 21)
    now_utc = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)

    valid_tomorrow_prices = _full_day_market_prices(date(2026, 7, 21))
    coordinator.cached_prices_tomorrow = valid_tomorrow_prices
    coordinator.last_fetch_tomorrow = now_utc

    coordinator._fetch_tomorrow_data = AsyncMock()

    result = await coordinator._refresh_tomorrow_cache(today, tomorrow, now_utc)

    coordinator._fetch_tomorrow_data.assert_not_called()
    assert result is valid_tomorrow_prices


@pytest.mark.asyncio
async def test_refresh_tomorrow_cache_detects_poisoned_entry_after_a_valid_first_entry(
    coordinator: FrankEnergieCoordinator,
) -> None:
    """A poisoned entry later in the series must be caught, not just entry[0].

    Regression test raised in code review: checking only the first cached
    entry would miss a partially-poisoned or unsorted series where a later
    entry is dated today instead of tomorrow.
    """
    from datetime import date

    today = date(2026, 7, 20)
    tomorrow = date(2026, 7, 21)
    now_utc = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)

    # First entry is correctly dated tomorrow, second entry is poisoned (today).
    coordinator.cached_prices_tomorrow = _make_market_prices(
        "2026-07-20T22:00:00.000Z",  # tomorrow (local)
        "2026-07-20T10:00:00.000Z",  # today (local) — poisoned
    )
    coordinator.last_fetch_tomorrow = now_utc

    fresh_tomorrow_prices = _make_market_prices("2026-07-20T22:00:00.000Z")
    coordinator._fetch_tomorrow_data = AsyncMock(return_value=fresh_tomorrow_prices)

    result = await coordinator._refresh_tomorrow_cache(today, tomorrow, now_utc)

    coordinator._fetch_tomorrow_data.assert_called_once()
    assert result is fresh_tomorrow_prices


@pytest.mark.asyncio
async def test_refresh_tomorrow_cache_accepts_legitimate_multi_day_window(
    coordinator: FrankEnergieCoordinator,
) -> None:
    """A cache spanning tomorrow and the day after must still short-circuit.

    Regression test raised in code review: tightening the date check to
    require every entry to match tomorrow exactly (rather than tomorrow or
    later) would incorrectly discard legitimately-cached multi-day API
    windows, whose future-dated entries remain in the combined price data
    after promote_tomorrow_prices clears the dedicated tomorrow cache.
    """
    from datetime import date

    today = date(2026, 7, 20)
    tomorrow = date(2026, 7, 21)
    now_utc = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)

    multi_day_prices = _full_day_market_prices(tomorrow)
    following_day_prices = _full_day_market_prices(tomorrow + timedelta(days=1))
    multi_day_prices.electricity.price_data.extend(following_day_prices.electricity.all)
    multi_day_prices.gas.price_data.extend(following_day_prices.gas.all)
    coordinator.cached_prices_tomorrow = multi_day_prices
    coordinator.last_fetch_tomorrow = now_utc

    coordinator._fetch_tomorrow_data = AsyncMock()

    result = await coordinator._refresh_tomorrow_cache(today, tomorrow, now_utc)

    coordinator._fetch_tomorrow_data.assert_not_called()
    assert result is multi_day_prices


@pytest.mark.asyncio
async def test_refresh_tomorrow_cache_rejects_freshly_fetched_poisoned_data(
    coordinator: FrankEnergieCoordinator,
) -> None:
    """A freshly fetched response dated for today, not tomorrow, must not be cached.

    Regression test: the self-heal check only re-validated an *existing*
    same-day cache one cycle later. It never validated the response of the
    fetch it triggered to fix that cache, so a fetch that itself came back
    non-empty but still dated for today (e.g. the API echoing the latest
    available day back for a not-yet-published date) got cached as a
    genuine success — silently re-poisoning the cache with no further
    warning, and (via _adjust_update_interval) going idle for the rest of
    the day.
    """
    from datetime import date

    today = date(2026, 7, 20)
    tomorrow = date(2026, 7, 21)
    now_utc = datetime(2026, 7, 20, 12, 0, tzinfo=UTC)

    coordinator.cached_prices_tomorrow = None
    coordinator.last_fetch_tomorrow = None

    poisoned_fetch_result = _make_market_prices("2026-07-20T10:00:00.000Z")
    coordinator._fetch_tomorrow_data = AsyncMock(return_value=poisoned_fetch_result)

    result = await coordinator._refresh_tomorrow_cache(today, tomorrow, now_utc)

    assert result is None
    assert coordinator.cached_prices_tomorrow is None
    assert coordinator.last_fetch_tomorrow is None


@pytest.mark.asyncio
async def test_is_cache_fresh_detects_poisoned_same_day_tomorrow_cache(
    hass: HomeAssistant,
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """_is_cache_fresh must not be fooled by a poisoned same-day tomorrow cache.

    Regression test: _is_cache_fresh had the same last_fetch_tomorrow-only
    trust issue as the old _refresh_tomorrow_cache short-circuit. Since a
    "fresh" verdict here makes async_config_entry_first_refresh skip the
    live refresh entirely (super().async_config_entry_first_refresh() is
    never called), a poisoned cache could survive every reload/restart
    indefinitely — the _refresh_tomorrow_cache validation never even runs,
    because _async_update_data is never reached on that path.
    """
    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    price_coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )

    now_utc = datetime(2026, 7, 20, 18, 0, tzinfo=timezone.utc)

    # Valid today cache, so only the tomorrow check can make it stale.
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry, options={"resolution": "PT15M"}
    )
    price_coordinator.last_fetch_today = now_utc
    price_coordinator._static_prices_today = _make_market_prices(
        "2026-07-20T10:00:00.000Z"
    )

    # Poisoned: claims to be fetched today, but entries are dated today too.
    price_coordinator.last_fetch_tomorrow = now_utc
    price_coordinator.cached_prices_tomorrow = _make_market_prices(
        "2026-07-20T10:00:00.000Z"
    )

    assert price_coordinator._is_cache_fresh(now_utc) is False


@pytest.mark.asyncio
async def test_is_cache_fresh_accepts_valid_same_day_tomorrow_cache(
    hass: HomeAssistant,
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """_is_cache_fresh must still return True for a genuinely valid same-day cache."""
    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    price_coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )

    now_utc = datetime(2026, 7, 20, 18, 0, tzinfo=timezone.utc)

    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry, options={"resolution": "PT15M"}
    )
    price_coordinator.last_fetch_today = now_utc
    price_coordinator._static_prices_today = _full_day_market_prices(date(2026, 7, 20))

    price_coordinator.last_fetch_tomorrow = now_utc
    price_coordinator.cached_prices_tomorrow = _full_day_market_prices(
        date(2026, 7, 21)
    )

    assert price_coordinator._is_cache_fresh(now_utc) is True


@pytest.mark.parametrize(
    ("scenario", "expected"),
    (
        ("complete", True),
        ("gap", False),
        ("yesterday", False),
        ("multi-day", True),
    ),
)
def test_prices_cover_date(scenario: str, expected: bool) -> None:
    """Accept only an uninterrupted full Amsterdam-local day, ignoring history."""
    day = date(2026, 7, 20)
    prices = _full_day_market_prices(day)
    if scenario == "gap":
        prices.electricity.price_data.pop(10)
    elif scenario == "yesterday":
        prices = _full_day_market_prices(day - timedelta(days=1))
    elif scenario == "multi-day":
        yesterday = _full_day_market_prices(day - timedelta(days=1))
        tomorrow = _full_day_market_prices(day + timedelta(days=1))
        prices.electricity.price_data = (
            yesterday.electricity.all
            + prices.electricity.all
            + tomorrow.electricity.all
        )
        prices.gas.price_data = yesterday.gas.all + prices.gas.all + tomorrow.gas.all

    assert FrankEnergiePriceCoordinator._prices_cover_date(prices, day) is expected


def test_prices_cover_date_handles_missing_prices() -> None:
    """No prices at all never cover a date."""
    from datetime import date

    assert (
        FrankEnergiePriceCoordinator._prices_cover_date(None, date(2026, 7, 20))
        is False
    )


def _make_gas_price_data(*entry_date_isos: str):
    """Build a minimal hourly gas PriceData with one entry per given ISO start."""
    from datetime import timedelta as _timedelta

    from python_frank_energie.models import PriceData

    raw_prices = [
        {
            "from": entry_date_iso,
            "till": (
                datetime.fromisoformat(entry_date_iso.replace("Z", "+00:00"))
                + _timedelta(hours=1)
            ).isoformat(),
            "marketPrice": 0.5,
            "marketPriceTax": 0.1,
            "sourcingMarkupPrice": 0.05,
            "energyTaxPrice": 0.3,
        }
        for entry_date_iso in entry_date_isos
    ]
    return PriceData(raw_prices, energy_type="gas")


@pytest.mark.parametrize(
    ("gas_case", "expected"),
    (
        ("complete", True),
        ("stale", False),
        ("missing", False),
    ),
)
def test_prices_cover_date_checks_each_series(gas_case: str, expected: bool) -> None:
    """A complete electricity day cannot hide missing or old gas prices."""
    day = date(2026, 7, 20)
    prices = _full_day_market_prices(day)
    if gas_case == "stale":
        prices.gas = _full_day_price_data(day - timedelta(days=1), "gas", 60)
    elif gas_case == "missing":
        prices.gas = PriceData([], energy_type="gas")

    assert (
        FrankEnergiePriceCoordinator._prices_cover_date(
            prices, day, required_contracts={"ELECTRICITY", "GAS"}
        )
        is expected
    )


def test_prices_cover_date_gas_only_site() -> None:
    """A gas-only site validates on its gas series alone."""
    from datetime import date

    from python_frank_energie.models import MarketPrices, PriceData

    prices = MarketPrices(
        electricity=PriceData([], energy_type="electricity"),
        gas=_full_day_price_data(date(2026, 7, 20), "gas", 60),
        energy_country="NL",
    )

    assert (
        FrankEnergiePriceCoordinator._prices_cover_date(prices, date(2026, 7, 20))
        is True
    )


@pytest.mark.asyncio
async def test_is_cache_fresh_detects_stale_today_cache(
    hass: HomeAssistant,
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """_is_cache_fresh must not trust last_fetch_today when the prices are yesterday's.

    Regression test: when both price fetches failed at startup,
    _fetch_prices_with_fallback returned the previous day's disk cache, which
    was then stamped with today's last_fetch_today. Since a "fresh" verdict
    skips the live refresh on every later reload/restart, the stale set
    survived until the midnight promotion and every price sensor stayed
    unavailable.
    """
    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    price_coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )

    now_utc = datetime(2026, 7, 20, 8, 0, tzinfo=timezone.utc)

    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry, options={"resolution": "PT15M"}
    )
    price_coordinator.last_fetch_today = now_utc
    price_coordinator._static_prices_today = _make_market_prices(
        "2026-07-19T10:00:00.000Z"  # yesterday (local)
    )

    assert price_coordinator._is_cache_fresh(now_utc) is False


@pytest.mark.asyncio
async def test_async_update_data_does_not_stamp_stale_today_fallback(
    mock_frank_energie, mock_config_entry, freezer
) -> None:
    """A today-fetch that returns yesterday's cached prices is not a live update.

    Regression test: last_fetch_today was set even when the fetch result was
    the cache fallback, so later cycles skipped the today fetch for the rest
    of the day. Now it stays unset and the next cycle retries, which then
    picks up the real prices.
    """
    tz = ZoneInfo(TIMEZONE_AMSTERDAM)

    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    settings_coordinator.data = {}

    coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )
    coordinator._fetch_contract_price_resolution_state = AsyncMock(return_value=None)
    coordinator.store.async_save = AsyncMock()
    coordinator._fetch_tomorrow_data = AsyncMock(return_value=None)

    freezer.move_to(datetime(2026, 7, 20, 9, 0, tzinfo=tz))

    yesterday_prices = _make_market_prices("2026-07-19T10:00:00.000Z")
    coordinator._fetch_prices_with_fallback = AsyncMock(return_value=yesterday_prices)

    await coordinator._async_update_data()

    assert coordinator.last_fetch_today is None

    # --- Next cycle: the API is back and returns today's prices ---
    freezer.move_to(datetime(2026, 7, 20, 10, 0, tzinfo=tz))
    now_utc = dt_util.utcnow()

    today_prices = _full_day_market_prices(date(2026, 7, 20))
    coordinator._fetch_prices_with_fallback = AsyncMock(return_value=today_prices)

    await coordinator._async_update_data()

    coordinator._fetch_prices_with_fallback.assert_awaited_once()
    assert coordinator.last_fetch_today == now_utc


@pytest.mark.asyncio
async def test_async_update_data_refetches_stale_today_cache(
    mock_frank_energie, mock_config_entry, freezer
) -> None:
    """A today cache stamped today but holding yesterday's prices is refetched.

    Covers caches already written by the old behavior: last_fetch_today says
    today, so the date check alone would skip the fetch until midnight.
    """
    tz = ZoneInfo(TIMEZONE_AMSTERDAM)

    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    settings_coordinator.data = {}

    coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )
    coordinator._fetch_contract_price_resolution_state = AsyncMock(return_value=None)
    coordinator.store.async_save = AsyncMock()
    coordinator._fetch_tomorrow_data = AsyncMock(return_value=None)

    freezer.move_to(datetime(2026, 7, 20, 10, 0, tzinfo=tz))
    now_utc = dt_util.utcnow()

    coordinator._static_prices_today = _make_market_prices("2026-07-19T10:00:00.000Z")
    coordinator.last_fetch_today = now_utc - timedelta(hours=2)

    today_prices = _full_day_market_prices(date(2026, 7, 20))
    coordinator._fetch_prices_with_fallback = AsyncMock(return_value=today_prices)

    await coordinator._async_update_data()

    coordinator._fetch_prices_with_fallback.assert_awaited_once()
    assert coordinator.last_fetch_today == now_utc


def _full_day_price_data(
    day: date, energy_type: str, resolution_minutes: int, market_price: float = 0.1
) -> PriceData:
    """Build a real full-day interval series across Amsterdam DST boundaries."""
    local_tz = ZoneInfo(TIMEZONE_AMSTERDAM)
    start_utc = datetime.combine(day, datetime.min.time(), local_tz).astimezone(UTC)
    end_utc = datetime.combine(
        day + timedelta(days=1), datetime.min.time(), local_tz
    ).astimezone(UTC)
    prices: list[dict[str, object]] = []
    current = start_utc
    while current < end_utc:
        next_start = min(current + timedelta(minutes=resolution_minutes), end_utc)
        prices.append(
            {
                "from": current.isoformat(),
                "till": next_start.isoformat(),
                "marketPrice": market_price,
                "marketPriceTax": 0.02,
                "sourcingMarkupPrice": 0.01,
                "energyTaxPrice": 0.1,
            }
        )
        current = next_start

    return PriceData(prices, energy_type=energy_type)


def _full_day_market_prices(
    day: date,
    *,
    electricity: bool = True,
    gas: bool = True,
    electricity_minutes: int = 15,
    gas_minutes: int = 60,
    market_price: float = 0.1,
) -> MarketPrices:
    """Build complete or absent commodity series for a whole Amsterdam market day."""
    return MarketPrices(
        electricity=_full_day_price_data(
            day, "electricity", electricity_minutes, market_price
        )
        if electricity
        else PriceData([], energy_type="electricity"),
        gas=_full_day_price_data(day, "gas", gas_minutes, market_price)
        if gas
        else PriceData([], energy_type="gas"),
        energy_country="NL",
    )


def _tomorrow_prices_for_gas_window(
    day: date, *, gas_minutes: int = 60
) -> MarketPrices:
    """Build a complete electricity day and gas prices through 06:00 local."""
    prices = _full_day_market_prices(day, gas_minutes=gas_minutes)
    tz_amsterdam = ZoneInfo(TIMEZONE_AMSTERDAM)
    gas_cutoff = datetime.combine(
        day, datetime.min.time().replace(hour=6), tz_amsterdam
    ).astimezone(UTC)
    prices.gas.price_data = [
        price
        for price in prices.gas.all
        if price.date_till.astimezone(UTC) <= gas_cutoff
    ]
    return prices


def _market_prices_for_cache_test(
    electricity_start: str | None, gas_start: str | None
) -> MarketPrices:
    """Build independent real price series, including omitted commodities."""
    return MarketPrices(
        electricity=_make_market_prices(
            *([electricity_start] if electricity_start else [])
        ).electricity,
        gas=_make_gas_price_data(*([gas_start] if gas_start else [])),
        energy_country="NL",
    )


def _price_coordinator_for_cache_test(
    api: AsyncMock, entry: MockConfigEntry, contracts: list[str] | None
) -> FrankEnergiePriceCoordinator:
    """Keep the real price-fetch path while isolating settings and disk writes."""
    settings = FrankEnergieSettingsCoordinator(MagicMock(), entry, api)
    if contracts is not None:
        settings.data[DATA_DELIVERY_SITE] = DeliverySite.from_dict(
            {"reference": entry.data.get("site_reference"), "segments": contracts}
        )
    prices = FrankEnergiePriceCoordinator(MagicMock(), entry, api, settings)
    prices.country_code = "NL"
    prices._fetch_contract_price_resolution_state = AsyncMock(return_value=None)
    prices._fetch_tomorrow_data = AsyncMock(return_value=None)
    prices.store.async_save = AsyncMock()
    return prices


@pytest.mark.parametrize(
    ("market_day", "quarter_hours", "hours"),
    [
        (date(2026, 3, 29), 92, 23),
        (date(2026, 7, 20), 96, 24),
        (date(2026, 10, 25), 100, 25),
    ],
)
def test_prices_cover_full_dst_market_day(
    market_day: date, quarter_hours: int, hours: int
) -> None:
    """Verify full day coverage through spring and autumn DST changes."""
    prices = _full_day_market_prices(market_day)
    assert len(prices.electricity.all) == quarter_hours
    assert len(prices.gas.all) == hours
    assert FrankEnergiePriceCoordinator._prices_cover_date(
        prices, market_day, required_contracts={"ELECTRICITY", "GAS"}
    )


@pytest.mark.parametrize("invalidity", ("gap", "overlap", "truncated"))
@pytest.mark.parametrize("commodity", ("electricity", "gas"))
def test_prices_cover_date_rejects_incomplete_intervals(
    invalidity: str, commodity: str
) -> None:
    """Reject missing, duplicate or truncated intervals for either commodity."""
    market_day = date(2026, 11, 14)
    prices = _full_day_market_prices(market_day, electricity_minutes=15, gas_minutes=15)
    series = getattr(prices, commodity)
    if invalidity == "gap":
        series.price_data.pop(10)
    elif invalidity == "overlap":
        series.price_data.insert(10, series.price_data[9])
    else:
        del series.price_data[24:]

    assert (
        FrankEnergiePriceCoordinator._prices_cover_date(
            prices, market_day, required_contracts={"ELECTRICITY", "GAS"}
        )
        is False
    )


def test_price_intervals_cover_repeated_dst_hour_in_local_timezone() -> None:
    """Order and compare local ZoneInfo folds by UTC instant, not wall time."""
    market_day = date(2026, 10, 25)
    tz_amsterdam = ZoneInfo(TIMEZONE_AMSTERDAM)
    prices = _full_day_market_prices(market_day)

    for series in (prices.electricity, prices.gas):
        for price in series.all:
            price.date_from = price.date_from.astimezone(tz_amsterdam)
            price.date_till = price.date_till.astimezone(tz_amsterdam)
        series.price_data.reverse()

    assert FrankEnergiePriceCoordinator._prices_cover_date(
        prices, market_day, required_contracts={"ELECTRICITY", "GAS"}
    )


@pytest.mark.parametrize("minutes", (15, 60))
def test_prices_cover_date_accepts_mixed_interval_resolutions(
    minutes: int,
) -> None:
    """Use each entry's actual duration rather than a hard-coded entry count."""
    market_day = date(2026, 10, 25)
    prices = _full_day_market_prices(
        market_day, electricity_minutes=minutes, gas_minutes=60
    )
    assert FrankEnergiePriceCoordinator._prices_cover_date(
        prices, market_day, required_contracts={"ELECTRICITY", "GAS"}
    )


@pytest.mark.parametrize("gas_minutes", (15, 60))
@pytest.mark.parametrize(
    ("market_day", "electricity_periods", "gas_quarters"),
    (
        (date(2026, 3, 29), 92, 20),
        (date(2026, 7, 20), 96, 24),
        (date(2026, 10, 25), 100, 28),
    ),
)
def test_tomorrow_gas_prices_end_at_six_local_on_dst_days(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    market_day: date,
    electricity_periods: int,
    gas_quarters: int,
    gas_minutes: int,
) -> None:
    """Accept hourly and quarterly gas until 06:00 on every DST day length."""
    mock_frank_energie.is_authenticated = False
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    prices = _tomorrow_prices_for_gas_window(market_day, gas_minutes=gas_minutes)

    assert len(prices.electricity.all) == electricity_periods
    assert len(prices.gas.all) == gas_quarters * 15 // gas_minutes
    assert coordinator._tomorrow_prices_complete(prices, market_day)
    # A full gas calendar day is still required by today's cache validation.
    assert (
        coordinator._prices_cover_date(
            prices, market_day, required_contracts={"ELECTRICITY", "GAS"}
        )
        is False
    )


@pytest.mark.parametrize("invalidity", ("gap", "overlap", "truncated"))
def test_tomorrow_gas_window_rejects_missing_price_intervals(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    invalidity: str,
) -> None:
    """Keep retrying when gas intervals are missing before 06:00 local."""
    mock_frank_energie.is_authenticated = False
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    tomorrow = date(2026, 11, 14)
    prices = _tomorrow_prices_for_gas_window(tomorrow, gas_minutes=15)
    if invalidity == "gap":
        prices.gas.price_data.pop(6)
    elif invalidity == "overlap":
        prices.gas.price_data.insert(6, prices.gas.price_data[5])
    else:
        del prices.gas.price_data[12:]

    assert coordinator._tomorrow_prices_complete(prices, tomorrow) is False


@pytest.mark.parametrize("contract", ("GAS", "ELECTRICITY"))
def test_tomorrow_price_window_preserves_single_contract_sites(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    contract: str,
) -> None:
    """Require 00:00–06:00 gas only for GAS sites, whole day for electricity."""
    mock_frank_energie.is_authenticated = True
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, [contract]
    )
    tomorrow = date(2026, 11, 14)
    prices = _tomorrow_prices_for_gas_window(tomorrow)
    if contract == "GAS":
        prices.electricity.price_data.clear()
    else:
        prices.gas.price_data.clear()

    assert coordinator._tomorrow_prices_complete(prices, tomorrow)


def test_tomorrow_full_electricity_required_with_six_hour_gas(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Missing electricity intervals still invalidate complete early gas."""
    mock_frank_energie.is_authenticated = False
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    tomorrow = date(2026, 11, 14)
    prices = _tomorrow_prices_for_gas_window(tomorrow)
    prices.electricity.price_data.pop(40)

    assert coordinator._tomorrow_prices_complete(prices, tomorrow) is False


async def test_partial_gas_day_requires_retry_and_merges_new_intervals(
    mock_frank_energie: AsyncMock, mock_config_entry: MockConfigEntry
) -> None:
    """Retry three hours of missing gas within the published six-hour window."""
    mock_frank_energie.is_authenticated = False
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    today = date(2026, 11, 13)
    tomorrow = date(2026, 11, 14)
    fetched_at = datetime(2026, 11, 13, 12, 15, tzinfo=UTC)
    first = _tomorrow_prices_for_gas_window(tomorrow, gas_minutes=15)
    remaining = _tomorrow_prices_for_gas_window(tomorrow, gas_minutes=15)
    remaining.electricity.price_data.clear()
    first.gas.price_data = first.gas.price_data[:12]
    remaining.gas.price_data = remaining.gas.price_data[12:]
    coordinator._fetch_tomorrow_data = AsyncMock(side_effect=(first, remaining))

    first_result = await coordinator._refresh_tomorrow_cache(
        today, tomorrow, fetched_at
    )
    assert first_result is first
    assert len(first_result.electricity.all) == 96
    assert len(first_result.gas.all) == 12
    assert coordinator.last_fetch_tomorrow is None
    coordinator._adjust_update_interval(fetched_at)
    assert coordinator.update_interval == timedelta(minutes=5)

    next_fetch = fetched_at + timedelta(minutes=5)
    completed = await coordinator._refresh_tomorrow_cache(today, tomorrow, next_fetch)
    assert completed is coordinator.cached_prices_tomorrow
    assert completed is not None
    assert len(completed.electricity.all) == 96
    assert len(completed.gas.all) == 24
    assert coordinator.last_fetch_tomorrow == next_fetch
    assert coordinator._fetch_tomorrow_data.await_count == 2

    await coordinator._refresh_tomorrow_cache(
        today, tomorrow, next_fetch + timedelta(minutes=5)
    )
    assert coordinator._fetch_tomorrow_data.await_count == 2


@pytest.mark.parametrize(("cached_minutes", "incoming_minutes"), ((15, 60), (60, 15)))
def test_tomorrow_cache_replaces_overlapping_resolution_intervals(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    cached_minutes: int,
    incoming_minutes: int,
) -> None:
    """Keep earlier non-overlapping prices when a new resolution supersedes them."""
    mock_frank_energie.is_authenticated = False
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    tomorrow = date(2026, 11, 14)
    fetched_at = datetime(2026, 11, 13, 12, 15, tzinfo=UTC)
    day_start = datetime.combine(
        tomorrow, datetime.min.time(), ZoneInfo(TIMEZONE_AMSTERDAM)
    ).astimezone(UTC)
    incoming_start = day_start + timedelta(hours=2)

    cached = _full_day_market_prices(tomorrow, electricity_minutes=cached_minutes)
    cached.electricity.price_data = cached.electricity.price_data[
        : 3 * 60 // cached_minutes
    ]
    cached.gas.price_data = _tomorrow_prices_for_gas_window(tomorrow).gas.all
    cached_electricity = tuple(cached.electricity.all)
    coordinator._cache_tomorrow_prices(cached, tomorrow, fetched_at)

    assert coordinator.last_fetch_tomorrow is None

    incoming = _full_day_market_prices(
        tomorrow, electricity_minutes=incoming_minutes, gas=False
    )
    incoming.electricity.price_data = [
        price
        for price in incoming.electricity.all
        if price.date_from.astimezone(UTC) >= incoming_start
    ]
    next_fetch = fetched_at + timedelta(minutes=5)
    coordinator._cache_tomorrow_prices(incoming, tomorrow, next_fetch)

    combined = coordinator.cached_prices_tomorrow
    assert combined is not None
    assert len(combined.electricity.all) == (
        2 * 60 // cached_minutes + 22 * 60 // incoming_minutes
    )
    assert len(combined.gas.all) == 6
    assert coordinator._tomorrow_prices_complete(combined, tomorrow)
    assert coordinator.last_fetch_tomorrow == next_fetch
    assert tuple(cached.electricity.all) == cached_electricity
    # The API's replacement covers the third hour: stale entries are removed,
    # but the first two hours and the existing gas window are retained.
    assert all(
        price.date_till.astimezone(UTC) <= incoming_start
        for price in combined.electricity.all
        if price.date_from.astimezone(UTC) < incoming_start
    )


@pytest.mark.parametrize("missing_commodity", ("electricity", "gas"))
async def test_unauthed_restart_with_complete_today_retries_tomorrow(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_frank_energie: AsyncMock,
    missing_commodity: str,
) -> None:
    """Refetch missing tomorrow prices on real coordinator startup after disk restore."""
    mock_frank_energie.is_authenticated = False
    now_utc = datetime(2026, 11, 13, 12, 58, tzinfo=UTC)
    freezer.move_to(now_utc)
    today = date(2026, 11, 13)
    tomorrow = date(2026, 11, 14)
    setup_entry = MockConfigEntry(
        domain="frank_energie",
        title="Frank Energie",
        data={},
        options={"resolution": "PT15M"},
        state=ConfigEntryState.SETUP_IN_PROGRESS,
    )
    setup_entry.add_to_hass(hass)
    settings = FrankEnergieSettingsCoordinator(hass, setup_entry, mock_frank_energie)
    coordinator = FrankEnergiePriceCoordinator(
        hass, setup_entry, mock_frank_energie, settings
    )

    cached_today = _full_day_market_prices(today)
    cached_tomorrow = _tomorrow_prices_for_gas_window(tomorrow)
    getattr(cached_tomorrow, missing_commodity).price_data.clear()
    persisted = {
        "site_reference": None,
        "connection_id": None,
        "prices_today": _market_prices_to_dict(cached_today),
        "prices_tomorrow": _market_prices_to_dict(cached_tomorrow),
        "last_fetch_today": now_utc.isoformat(),
        "last_fetch_tomorrow": (now_utc - timedelta(minutes=43)).isoformat(),
    }
    coordinator.store.async_load = AsyncMock(return_value=persisted)
    coordinator.store.async_save = AsyncMock()
    coordinator._fetch_contract_price_resolution_state = AsyncMock(return_value=None)
    coordinator._fetch_prices_with_fallback = AsyncMock(
        side_effect=AssertionError("Complete today's prices must be reused")
    )

    recovered = _tomorrow_prices_for_gas_window(tomorrow)
    other_commodity = "gas" if missing_commodity == "electricity" else "electricity"
    getattr(recovered, other_commodity).price_data.clear()
    coordinator._fetch_tomorrow_data = AsyncMock(return_value=recovered)

    await coordinator.async_config_entry_first_refresh()

    # Home Assistant can restore the cache again during the base class's
    # initial refresh; the important contract is that disk restore occurred.
    coordinator.store.async_load.assert_awaited()
    coordinator._fetch_prices_with_fallback.assert_not_awaited()
    coordinator._fetch_tomorrow_data.assert_awaited_once_with(tomorrow)
    assert coordinator.last_fetch_today == now_utc
    assert coordinator.last_fetch_tomorrow == now_utc
    assert coordinator._tomorrow_prices_complete(
        coordinator.cached_prices_tomorrow, tomorrow
    )
    assert coordinator.last_update_success


@pytest.mark.parametrize("missing_commodity", ("electricity", "gas"))
async def test_unauthed_restart_retries_incomplete_tomorrow_disk_cache(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    missing_commodity: str,
) -> None:
    """Reject a gas-only/electricity-only tomorrow disk cache without site metadata."""
    mock_frank_energie.is_authenticated = False
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    now_utc = datetime(2026, 11, 13, 12, 58, tzinfo=UTC)
    today = date(2026, 11, 13)
    tomorrow = date(2026, 11, 14)
    today_start = "2026-11-12T23:00:00Z"
    coordinator._static_prices_today = _market_prices_for_cache_test(
        today_start, today_start
    )
    coordinator.last_fetch_today = now_utc
    incomplete = _full_day_market_prices(
        tomorrow,
        electricity=missing_commodity != "electricity",
        gas=missing_commodity != "gas",
    )
    coordinator.cached_prices_tomorrow = incomplete
    coordinator.last_fetch_tomorrow = now_utc - timedelta(minutes=43)

    assert coordinator._price_contracts() == {"ELECTRICITY", "GAS"}
    assert coordinator._tomorrow_prices_complete(incomplete, tomorrow) is False
    assert coordinator._is_cache_fresh(now_utc) is False
    coordinator._adjust_update_interval(now_utc)
    assert coordinator.update_interval == timedelta(minutes=5)

    # The next refresh recovers the missing commodity without discarding the
    # series restored from disk for the other commodity.
    recovered = _full_day_market_prices(
        tomorrow,
        electricity=missing_commodity == "electricity",
        gas=missing_commodity == "gas",
    )
    coordinator._fetch_tomorrow_data = AsyncMock(return_value=recovered)

    result = await coordinator._refresh_tomorrow_cache(today, tomorrow, now_utc)

    coordinator._fetch_tomorrow_data.assert_awaited_once_with(tomorrow)
    assert result is coordinator.cached_prices_tomorrow
    assert result is not None
    assert len(result.electricity.all) == 96
    assert len(result.gas.all) == 24
    assert coordinator.last_fetch_tomorrow == now_utc


@pytest.mark.parametrize(
    "today_prices",
    ("missing", "gas-only", "historical-electricity"),
)
def test_unauthenticated_public_prices_require_both_commodities(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    today_prices: str,
) -> None:
    """Check the public price feed without relying on incomplete or old history."""
    mock_frank_energie.is_authenticated = False
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    today_start = "2026-11-12T23:00:00Z"
    yesterday_start = "2026-11-11T23:00:00Z"
    if today_prices == "gas-only":
        coordinator._static_prices_today = _market_prices_for_cache_test(
            None, today_start
        )
    elif today_prices == "historical-electricity":
        coordinator._static_prices_today = _market_prices_for_cache_test(
            yesterday_start, today_start
        )

    gas_only_tomorrow = _full_day_market_prices(date(2026, 11, 14), electricity=False)
    both_tomorrow = _full_day_market_prices(date(2026, 11, 14))

    assert coordinator._price_contracts() == {"ELECTRICITY", "GAS"}
    assert (
        coordinator._tomorrow_prices_complete(gas_only_tomorrow, date(2026, 11, 14))
        is False
    )
    assert coordinator._tomorrow_prices_complete(both_tomorrow, date(2026, 11, 14))


async def test_partial_disk_cache_clears_fetch_marker_before_empty_retry(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Preserve valid gas prices but clear the old success timestamp on an empty retry."""
    mock_frank_energie.is_authenticated = False
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    now_utc = datetime(2026, 11, 13, 12, 58, tzinfo=UTC)
    today = date(2026, 11, 13)
    tomorrow = date(2026, 11, 14)
    tomorrow_start = "2026-11-13T23:00:00Z"
    partial = _market_prices_for_cache_test(None, tomorrow_start)
    coordinator.cached_prices_tomorrow = partial
    coordinator.last_fetch_tomorrow = now_utc - timedelta(minutes=43)

    # Verify the prior marker is cleared before the request, even when there
    # are no new prices to merge with the disk-restored gas series.
    async def _fetch_no_prices(requested_day: date) -> None:
        """Simulate an empty public API response with the old marker already gone."""
        assert requested_day == tomorrow
        assert coordinator.last_fetch_tomorrow is None
        return None

    coordinator._fetch_tomorrow_data = AsyncMock(side_effect=_fetch_no_prices)

    result = await coordinator._refresh_tomorrow_cache(today, tomorrow, now_utc)

    assert result is partial
    assert coordinator.cached_prices_tomorrow is partial
    assert coordinator.cached_prices_tomorrow.gas.all
    assert coordinator.last_fetch_tomorrow is None
    assert coordinator._fetch_tomorrow_data.await_count == 1

    await coordinator._refresh_tomorrow_cache(
        today, tomorrow, now_utc + timedelta(minutes=5)
    )
    assert coordinator._fetch_tomorrow_data.await_count == 2
    assert coordinator.last_fetch_tomorrow is None


@pytest.mark.parametrize("contract", ("ELECTRICITY", "GAS"))
def test_known_single_contract_does_not_require_second_commodity_from_disk(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    contract: str,
) -> None:
    """Known single-contract sites remain complete with one tomorrow price series."""
    mock_frank_energie.is_authenticated = True
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, [contract]
    )
    today_start = "2026-11-12T23:00:00Z"
    coordinator._static_prices_today = _market_prices_for_cache_test(
        today_start, today_start
    )
    single_contract_prices = _full_day_market_prices(
        date(2026, 11, 14),
        electricity=contract == "ELECTRICITY",
        gas=contract == "GAS",
    )

    assert coordinator._price_contracts() == {contract}
    assert (
        coordinator._tomorrow_prices_complete(
            single_contract_prices, date(2026, 11, 14)
        )
        is True
    )


@pytest.mark.parametrize("first_commodity", ("gas", "electricity"))
async def test_partial_tomorrow_prices_retry_missing_commodity_next_refresh(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    first_commodity: str,
) -> None:
    """Retry a missing contract's tomorrow prices without discarding the first."""

    mock_frank_energie.is_authenticated = True
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, ["ELECTRICITY", "GAS"]
    )
    today = date(2026, 7, 20)
    tomorrow = date(2026, 7, 21)
    fetched_at = datetime(2026, 7, 20, 12, 0, tzinfo=UTC)

    first_prices = _full_day_market_prices(
        tomorrow,
        electricity=first_commodity == "electricity",
        gas=first_commodity == "gas",
    )
    second_prices = _full_day_market_prices(
        tomorrow,
        electricity=first_commodity == "gas",
        gas=first_commodity == "electricity",
    )
    coordinator._fetch_tomorrow_data = AsyncMock(
        side_effect=(first_prices, second_prices)
    )

    # A successful response for only one of the two contracts is incomplete.
    first_result = await coordinator._refresh_tomorrow_cache(
        today, tomorrow, fetched_at
    )

    assert first_result is first_prices
    assert coordinator.cached_prices_tomorrow is first_prices
    assert coordinator.last_fetch_tomorrow is None
    coordinator._adjust_update_interval(fetched_at)
    assert coordinator.update_interval == timedelta(minutes=5)

    # The next refresh retries the API, fills the missing contract and keeps
    # the previously fetched commodity; only now is the cache marked complete.
    next_fetch = fetched_at + timedelta(minutes=5)
    second_result = await coordinator._refresh_tomorrow_cache(
        today, tomorrow, next_fetch
    )

    assert second_result is coordinator.cached_prices_tomorrow
    assert second_result is not None
    assert len(second_result.electricity.all) == 96
    assert len(second_result.gas.all) == 24
    assert [item.date_from for item in getattr(second_result, first_commodity).all] == [
        item.date_from for item in getattr(first_prices, first_commodity).all
    ]
    assert coordinator.last_fetch_tomorrow == next_fetch
    assert coordinator._fetch_tomorrow_data.await_count == 2
    coordinator._adjust_update_interval(next_fetch)
    assert coordinator.update_interval == timedelta(minutes=15)

    # Once both commodities are complete, an additional refresh uses the cache.
    again = await coordinator._refresh_tomorrow_cache(
        today, tomorrow, next_fetch + timedelta(minutes=5)
    )
    assert again is coordinator.cached_prices_tomorrow
    assert coordinator._fetch_tomorrow_data.await_count == 2


@pytest.mark.parametrize("missing_commodity", ["electricity", "gas"])
async def test_partial_today_prices_preserve_contract_cache_and_retry(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    missing_commodity: str,
) -> None:
    """Missing contract data preserves usable prices without stopping recovery."""
    mock_frank_energie.is_authenticated = True
    now_utc = datetime(2026, 7, 20, 8, 5, tzinfo=UTC)
    freezer.move_to(now_utc)
    prices = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, ["ELECTRICITY", "GAS"]
    )
    previous = _market_prices_for_cache_test(
        "2026-07-20T08:00:00Z"
        if missing_commodity == "electricity"
        else "2026-07-19T08:00:00Z",
        "2026-07-20T08:00:00Z"
        if missing_commodity == "gas"
        else "2026-07-19T08:00:00Z",
    )
    prices._static_prices_today = previous
    prices._cached_prices = previous
    prices.last_fetch_today = now_utc - timedelta(hours=1)
    partial = _market_prices_for_cache_test(
        None if missing_commodity == "electricity" else "2026-07-20T08:00:00Z",
        None if missing_commodity == "gas" else "2026-07-20T08:00:00Z",
    )
    recovered = _full_day_market_prices(date(2026, 7, 20))
    prices._fetch_public_prices_for_range = AsyncMock(side_effect=[partial, recovered])
    prices._fetch_user_prices_for_range = AsyncMock(side_effect=[partial, recovered])

    await prices._async_update_data()

    retained = getattr(prices._static_prices_today, missing_commodity)
    expected = getattr(previous, missing_commodity).current
    assert retained is not None
    assert retained.current is not None
    assert expected is not None
    assert retained.current.date_from == expected.date_from
    assert retained.current.total == expected.total
    assert prices.last_fetch_today is None
    assert prices.store.async_save.call_args.args[0]["last_fetch_today"] is None

    freezer.move_to(now_utc + timedelta(minutes=15))
    await prices._async_update_data()

    assert prices._fetch_user_prices_for_range.await_count == 2
    assert prices.last_fetch_today == dt_util.utcnow()

    freezer.move_to(now_utc + timedelta(minutes=30))
    await prices._async_update_data()
    assert prices._fetch_user_prices_for_range.await_count == 2


@pytest.mark.parametrize("authenticated", [False, True])
async def test_cached_same_day_fallback_does_not_suppress_live_retry(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    authenticated: bool,
) -> None:
    """A cache with today's date remains retryable after both live calls fail."""
    mock_frank_energie.is_authenticated = authenticated
    now_utc = datetime(2026, 7, 20, 8, 5, tzinfo=UTC)
    freezer.move_to(now_utc)
    prices = _price_coordinator_for_cache_test(
        mock_frank_energie,
        mock_config_entry,
        ["ELECTRICITY", "GAS"] if authenticated else None,
    )
    prices._static_prices_today = _market_prices_for_cache_test(
        "2026-07-19T08:00:00Z", "2026-07-19T08:00:00Z"
    )
    prices._cached_prices = _market_prices_for_cache_test(
        "2026-07-19T22:00:00Z", "2026-07-19T22:00:00Z"
    )
    prices.last_fetch_today = now_utc - timedelta(hours=1)
    recovered = _full_day_market_prices(date(2026, 7, 20))
    prices._fetch_public_prices_for_range = AsyncMock(side_effect=[None, recovered])
    prices._fetch_user_prices_for_range = AsyncMock(
        side_effect=[None, recovered if authenticated else None]
    )

    await prices._async_update_data()

    assert not prices._prices_cover_date(prices._static_prices_today, now_utc.date())
    assert prices._static_prices_today.electricity.current is None
    assert prices.last_fetch_today is None
    assert prices.store.async_save.call_args.args[0]["last_fetch_today"] is None

    freezer.move_to(now_utc + timedelta(minutes=15))
    await prices._async_update_data()

    assert prices._fetch_public_prices_for_range.await_count == 2
    assert prices.last_fetch_today == dt_util.utcnow()
    assert prices._static_prices_today.electricity.current is not None


@pytest.mark.parametrize("contract", ["ELECTRICITY", "GAS"])
async def test_live_prices_for_single_contract_are_accepted(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    contract: str,
) -> None:
    """An absent second contract must not make a complete live fetch retry."""
    mock_frank_energie.is_authenticated = True
    freezer.move_to("2026-07-20T08:05:00Z")
    prices = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, [contract]
    )
    live = _full_day_market_prices(
        date(2026, 7, 20),
        electricity=contract == "ELECTRICITY",
        gas=contract == "GAS",
    )
    prices._fetch_public_prices_for_range = AsyncMock(return_value=live)
    prices._fetch_user_prices_for_range = AsyncMock(return_value=live)

    await prices._async_update_data()

    assert prices.last_fetch_today == dt_util.utcnow()


@pytest.mark.parametrize("missing_commodity", ["electricity", "gas"])
async def test_partial_today_response_without_cache_remains_retryable(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    missing_commodity: str,
) -> None:
    """A failed public call and partial user data must not require an old cache."""
    mock_frank_energie.is_authenticated = True
    freezer.move_to("2026-07-20T08:05:00Z")
    prices = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, ["ELECTRICITY", "GAS"]
    )
    prices._cached_prices = None
    partial = _market_prices_for_cache_test(
        None if missing_commodity == "electricity" else "2026-07-20T08:00:00Z",
        None if missing_commodity == "gas" else "2026-07-20T08:00:00Z",
    )
    prices._fetch_public_prices_for_range = AsyncMock(return_value=None)
    prices._fetch_user_prices_for_range = AsyncMock(return_value=partial)

    result = await prices._async_update_data()

    assert not result[missing_commodity].all
    assert prices.last_fetch_today is None
    assert prices.store.async_save.call_args.args[0]["last_fetch_today"] is None


@pytest.mark.asyncio
async def test_battery_coordinator_fetches_settings_per_battery(
    mock_frank_energie, mock_config_entry
) -> None:
    """Per-battery settings are keyed by battery ID and skipped on library
    releases without ``smart_battery_settings`` (the entities then keep their
    static options)."""
    hass = MagicMock()
    settings = FrankEnergieSettingsCoordinator(
        hass, mock_config_entry, mock_frank_energie
    )
    battery_coordinator = FrankEnergieBatteryCoordinator(
        hass, mock_config_entry, mock_frank_energie, settings
    )
    mock_frank_energie.smart_battery_details.return_value = None
    mock_frank_energie.smart_battery_sessions.return_value = None
    library_has_settings = hasattr(FrankEnergie, "smart_battery_settings")
    if library_has_settings:
        mock_frank_energie.smart_battery_settings.side_effect = lambda battery_id: (
            None if battery_id == "bat_2" else f"settings-{battery_id}"
        )

    batteries = SimpleNamespace(
        batteries=[SimpleNamespace(id="bat_1"), SimpleNamespace(id="bat_2")]
    )
    *_, settings_by_battery = await battery_coordinator._get_battery_data(
        batteries, date(2026, 11, 4), date(2026, 11, 6), {}
    )

    assert settings_by_battery == (
        {"bat_1": "settings-bat_1"} if library_has_settings else {}
    )


@pytest.mark.asyncio
async def test_battery_settings_refresh_interval_and_carry_over(
    mock_config_entry, freezer
) -> None:
    """Settings refetch at most every refresh interval or after invalidation,
    and the last known settings carry over a skipped or failed fetch."""
    api = AsyncMock()  # no spec: exercises the fetch logic on any library release
    api.smart_battery_details.return_value = None
    api.smart_battery_sessions.return_value = None
    api.smart_battery_settings.side_effect = [
        "settings-1",
        RequestException("Too Many Requests"),
        "settings-2",
    ]
    hass = MagicMock()
    settings = FrankEnergieSettingsCoordinator(hass, mock_config_entry, api)
    battery_coordinator = FrankEnergieBatteryCoordinator(
        hass, mock_config_entry, api, settings
    )
    batteries = SimpleNamespace(batteries=[SimpleNamespace(id="bat_1")])

    async def refresh() -> dict[str, object]:
        _, _, by_battery = await battery_coordinator._get_battery_data(
            batteries, date(2026, 11, 4), date(2026, 11, 6), {}
        )
        battery_coordinator.data = {DATA_BATTERY_SETTINGS: by_battery}
        return by_battery

    assert await refresh() == {"bat_1": "settings-1"}
    # Within the refresh interval: no request, previous settings kept
    assert await refresh() == {"bat_1": "settings-1"}
    assert api.smart_battery_settings.await_count == 1

    # After a change: refetched; a failure keeps the previous settings
    battery_coordinator.invalidate_battery_settings("bat_1")
    assert await refresh() == {"bat_1": "settings-1"}
    # The failure preserves known settings without triggering every 5-minute poll.
    assert await refresh() == {"bat_1": "settings-1"}
    assert api.smart_battery_settings.await_count == 2
    freezer.tick(BATTERY_SETTINGS_FAILURE_RETRY_INTERVAL + timedelta(seconds=1))
    assert await refresh() == {"bat_1": "settings-2"}
    assert api.smart_battery_settings.await_count == 3

    # Past the refresh interval: refetched without an invalidation
    freezer.tick(BATTERY_SETTINGS_REFRESH_INTERVAL + timedelta(minutes=1))
    api.smart_battery_settings.side_effect = ["settings-3"]
    assert await refresh() == {"bat_1": "settings-3"}
    assert api.smart_battery_settings.await_count == 4


def _battery_coordinator_for(
    api: AsyncMock, config_entry: MockConfigEntry
) -> FrankEnergieBatteryCoordinator:
    """Model the account-only SDK with no battery details or sessions."""
    api.user_smart_trading = None
    api.smart_battery_details.return_value = None
    api.smart_battery_sessions.return_value = None
    hass = MagicMock()
    settings = FrankEnergieSettingsCoordinator(hass, config_entry, api)
    return FrankEnergieBatteryCoordinator(hass, config_entry, api, settings)


async def _settings_after_refresh(
    coordinator: FrankEnergieBatteryCoordinator, *battery_ids: str
) -> dict[str, object]:
    batteries = SimpleNamespace(
        batteries=[SimpleNamespace(id=battery_id) for battery_id in battery_ids]
    )
    *_, by_battery = await coordinator._get_battery_data(
        batteries, date(2026, 11, 4), date(2026, 11, 6), {}
    )
    return by_battery


@pytest.mark.asyncio
async def test_battery_settings_response_after_invalidation_is_discarded(
    mock_config_entry,
) -> None:
    """A response for a request that overlapped an invalidation is discarded:
    the known settings stay authoritative and the next refresh refetches."""
    api = AsyncMock()
    coordinator = _battery_coordinator_for(api, mock_config_entry)
    api.smart_battery_settings.side_effect = ["settings-0"]
    assert await _settings_after_refresh(coordinator, "bat_1") == {
        "bat_1": "settings-0"
    }

    async def fetch(battery_id: str) -> str:
        coordinator.invalidate_battery_settings(battery_id)  # change lands mid-request
        return "pre-change"

    api.smart_battery_settings.side_effect = fetch
    coordinator.invalidate_battery_settings("bat_1")
    assert await _settings_after_refresh(coordinator, "bat_1") == {
        "bat_1": "settings-0"
    }

    api.smart_battery_settings.side_effect = ["settings-2"]
    assert await _settings_after_refresh(coordinator, "bat_1") == {
        "bat_1": "settings-2"
    }
    assert api.smart_battery_settings.await_count == 3


@pytest.mark.asyncio
async def test_older_battery_settings_response_never_overwrites_newer(
    mock_config_entry,
) -> None:
    """When an older request completes after a newer one was recorded, the
    newer settings stay authoritative."""
    api = AsyncMock()
    coordinator = _battery_coordinator_for(api, mock_config_entry)
    older_started = asyncio.Event()
    older_may_finish = asyncio.Event()

    async def fetch(battery_id: str) -> str:
        if api.smart_battery_settings.await_count == 1:
            older_started.set()
            await older_may_finish.wait()
            return "older"
        return "newer"

    api.smart_battery_settings.side_effect = fetch

    older = asyncio.create_task(_settings_after_refresh(coordinator, "bat_1"))
    await older_started.wait()
    assert await _settings_after_refresh(coordinator, "bat_1") == {"bat_1": "newer"}

    older_may_finish.set()
    assert await older == {"bat_1": "newer"}
    assert await _settings_after_refresh(coordinator, "bat_1") == {"bat_1": "newer"}
    assert api.smart_battery_settings.await_count == 2


@pytest.mark.asyncio
async def test_battery_settings_user_error_propagates(mock_config_entry) -> None:
    """``user-error:`` request failures are authentication failures and propagate."""
    api = AsyncMock()
    api.smart_battery_settings.side_effect = RequestException(
        "user-error:auth-not-authorised"
    )
    coordinator = _battery_coordinator_for(api, mock_config_entry)

    with pytest.raises(RequestException, match="user-error:"):
        await _settings_after_refresh(coordinator, "bat_1")


@pytest.mark.asyncio
async def test_battery_settings_survive_a_briefly_missing_battery(
    mock_config_entry,
) -> None:
    """A battery missing from one refresh gets its settings back on return
    without a refetch, instead of falling back to static options."""
    api = AsyncMock()
    api.smart_battery_settings.return_value = "settings-1"
    coordinator = _battery_coordinator_for(api, mock_config_entry)

    assert await _settings_after_refresh(coordinator, "bat_1") == {
        "bat_1": "settings-1"
    }
    assert await _settings_after_refresh(coordinator) == {}
    assert await _settings_after_refresh(coordinator, "bat_1") == {
        "bat_1": "settings-1"
    }
    assert api.smart_battery_settings.await_count == 1


@pytest.mark.asyncio
async def test_battery_settings_failed_batch_records_nothing(mock_config_entry) -> None:
    """When one battery's auth failure fails the update, the other battery's
    settings are not marked fresh, so the next refresh fetches them again."""
    api = AsyncMock()
    coordinator = _battery_coordinator_for(api, mock_config_entry)
    calls: list[str] = []

    async def fetch(battery_id: str) -> str:
        calls.append(battery_id)
        if battery_id == "bat_2" and calls.count("bat_2") == 1:
            raise AuthException("Not authorized")
        return f"settings-{battery_id}"

    api.smart_battery_settings.side_effect = fetch

    with pytest.raises(AuthException):
        await _settings_after_refresh(coordinator, "bat_1", "bat_2")
    assert await _settings_after_refresh(coordinator, "bat_1", "bat_2") == {
        "bat_1": "settings-bat_1",
        "bat_2": "settings-bat_2",
    }
    assert calls.count("bat_1") == 2


@pytest.mark.asyncio
async def test_battery_settings_none_result_keeps_known_settings(
    mock_config_entry, freezer
) -> None:
    """A None result keeps known settings and is retried at the refresh interval."""
    api = AsyncMock()
    api.smart_battery_settings.side_effect = ["settings-1", None, "settings-2"]
    coordinator = _battery_coordinator_for(api, mock_config_entry)

    assert await _settings_after_refresh(coordinator, "bat_1") == {
        "bat_1": "settings-1"
    }
    coordinator.invalidate_battery_settings("bat_1")
    assert await _settings_after_refresh(coordinator, "bat_1") == {
        "bat_1": "settings-1"
    }
    assert await _settings_after_refresh(coordinator, "bat_1") == {
        "bat_1": "settings-1"
    }
    assert api.smart_battery_settings.await_count == 2

    freezer.tick(BATTERY_SETTINGS_REFRESH_INTERVAL + timedelta(seconds=1))
    assert await _settings_after_refresh(coordinator, "bat_1") == {
        "bat_1": "settings-2"
    }
    assert api.smart_battery_settings.await_count == 3


@pytest.mark.asyncio
async def test_battery_settings_none_result_retries_at_refresh_interval(
    mock_config_entry, freezer
) -> None:
    """A battery without settings is not queried more often than one with."""
    api = AsyncMock()
    api.smart_battery_settings.side_effect = [None, "recovered-settings"]
    coordinator = _battery_coordinator_for(api, mock_config_entry)

    assert await _settings_after_refresh(coordinator, "bat_1") == {}
    freezer.tick(BATTERY_SETTINGS_FAILURE_RETRY_INTERVAL + timedelta(seconds=1))
    assert await _settings_after_refresh(coordinator, "bat_1") == {}
    assert api.smart_battery_settings.await_count == 1

    freezer.tick(BATTERY_SETTINGS_REFRESH_INTERVAL)
    assert await _settings_after_refresh(coordinator, "bat_1") == {
        "bat_1": "recovered-settings"
    }
    assert api.smart_battery_settings.await_count == 2


@pytest.mark.asyncio
async def test_battery_settings_rate_limit_honors_retry_after(
    mock_config_entry, freezer
) -> None:
    """Rate limits retain cached options and respect the longer server delay."""

    class RateLimitedRequest(RequestException):
        """Simulate a newer client rate limit without importing its new class."""

        retry_after = 45 * 60

    api = AsyncMock()
    api.smart_battery_settings.side_effect = [
        "known-settings",
        RateLimitedRequest("limited"),
        "recovered-settings",
    ]
    coordinator = _battery_coordinator_for(api, mock_config_entry)
    assert await _settings_after_refresh(coordinator, "bat_1") == {
        "bat_1": "known-settings"
    }

    coordinator.invalidate_battery_settings("bat_1")
    assert await _settings_after_refresh(coordinator, "bat_1") == {
        "bat_1": "known-settings"
    }
    freezer.tick(BATTERY_SETTINGS_FAILURE_RETRY_INTERVAL + timedelta(seconds=1))
    assert await _settings_after_refresh(coordinator, "bat_1") == {
        "bat_1": "known-settings"
    }
    assert api.smart_battery_settings.await_count == 2

    freezer.tick(timedelta(minutes=31))
    assert await _settings_after_refresh(coordinator, "bat_1") == {
        "bat_1": "recovered-settings"
    }
    assert api.smart_battery_settings.await_count == 3


@pytest.mark.asyncio
async def test_battery_settings_invalidation_clears_retry_cooldown(
    mock_config_entry,
) -> None:
    """Invalidation permits immediate retry after a successful mutation."""
    api = AsyncMock()
    api.smart_battery_settings.side_effect = [
        RequestException("temporary failure"),
        "settings-after-change",
    ]
    coordinator = _battery_coordinator_for(api, mock_config_entry)

    assert await _settings_after_refresh(coordinator, "bat_1") == {}
    assert await _settings_after_refresh(coordinator, "bat_1") == {}
    assert api.smart_battery_settings.await_count == 1

    coordinator.invalidate_battery_settings("bat_1")
    assert await _settings_after_refresh(coordinator, "bat_1") == {
        "bat_1": "settings-after-change"
    }
    assert api.smart_battery_settings.await_count == 2


@pytest.mark.asyncio
async def test_battery_settings_inflight_failure_does_not_restore_cooldown(
    mock_config_entry,
) -> None:
    """A stale failed request cannot block a newer post-mutation refresh."""
    api = AsyncMock()
    coordinator = _battery_coordinator_for(api, mock_config_entry)

    async def fail_during_change(battery_id: str) -> None:
        """Simulate a mutation while the older settings request is in flight."""
        coordinator.invalidate_battery_settings(battery_id)
        raise RequestException("stale failure")

    api.smart_battery_settings.side_effect = fail_during_change
    assert await _settings_after_refresh(coordinator, "bat_1") == {}
    assert "bat_1" not in coordinator._battery_settings_retry_after

    api.smart_battery_settings.side_effect = ["fresh-settings"]
    assert await _settings_after_refresh(coordinator, "bat_1") == {
        "bat_1": "fresh-settings"
    }
    assert api.smart_battery_settings.await_count == 2


@pytest.mark.asyncio
async def test_battery_update_publishes_settings(
    mock_config_entry: MockConfigEntry,
) -> None:
    """The battery coordinator's update result carries the per-battery settings."""
    api = AsyncMock()
    api.smart_battery_settings.side_effect = lambda battery_id: f"settings-{battery_id}"
    coordinator = _battery_coordinator_for(api, mock_config_entry)
    coordinator.settings_coordinator.data = {}
    batteries = SmartBatteries([SmartBattery(id="bat_1"), SmartBattery(id="bat_2")])

    with (
        patch.object(coordinator, "_should_skip_api_calls", return_value=False),
        patch.object(coordinator, "_is_smart_trading_enabled", return_value=True),
        patch.object(coordinator, "_fetch_smart_batteries", return_value=batteries),
    ):
        result = await coordinator._async_update_data()

    assert result[DATA_BATTERY_SETTINGS] == {
        "bat_1": "settings-bat_1",
        "bat_2": "settings-bat_2",
    }
    fetched = result[DATA_BATTERY_SETTINGS_FETCHED_AT]
    assert set(fetched) == {"bat_1", "bat_2"}
    assert all(stamp.tzinfo is UTC for stamp in fetched.values())

    batteries.batteries.reverse()
    coordinator.invalidate_battery_settings("bat_1")
    api.smart_battery_settings.side_effect = TimeoutError
    with (
        patch.object(coordinator, "_should_skip_api_calls", return_value=False),
        patch.object(coordinator, "_is_smart_trading_enabled", return_value=True),
        patch.object(coordinator, "_fetch_smart_batteries", return_value=batteries),
    ):
        refreshed = await coordinator._async_update_data()
    assert refreshed[DATA_BATTERY_SETTINGS] == result[DATA_BATTERY_SETTINGS]
    assert refreshed[DATA_BATTERY_SETTINGS_FETCHED_AT] == {"bat_2": fetched["bat_2"]}
    assert api.smart_battery_settings.await_count == 3
    api.smart_battery_settings.assert_awaited_with("bat_1")


@pytest.mark.asyncio
async def test_overlapping_battery_setting_changes_are_serialized(
    mock_config_entry,
) -> None:
    """Two overlapping changes for one battery apply in request order: the
    second starts only after the first finished, so the last requested value
    wins, and each success invalidates the settings and requests a refresh."""
    api = AsyncMock()
    coordinator = _battery_coordinator_for(api, mock_config_entry)
    coordinator.async_request_refresh = AsyncMock()
    coordinator._battery_settings_fetched_at["bat_1"] = datetime.now(UTC)
    order: list[str] = []
    first_started = asyncio.Event()
    first_may_finish = asyncio.Event()

    async def update(battery_id: str, settings: dict[str, object]) -> bool:
        mode = settings["batteryMode"]
        order.append(f"start {mode}")
        if mode == "TRADING":
            first_started.set()
            await first_may_finish.wait()
        order.append(f"end {mode}")
        return True

    api.smart_battery_update_settings.side_effect = update

    first = asyncio.create_task(
        coordinator.async_update_battery_settings("bat_1", {"batteryMode": "TRADING"})
    )
    await first_started.wait()
    second = asyncio.create_task(
        coordinator.async_update_battery_settings(
            "bat_1", {"batteryMode": "SELF_CONSUMPTION_MIX"}
        )
    )
    await asyncio.sleep(0)
    assert order == ["start TRADING"]  # the second change waits for the first

    first_may_finish.set()
    assert await asyncio.gather(first, second) == [True, True]

    assert order == [
        "start TRADING",
        "end TRADING",
        "start SELF_CONSUMPTION_MIX",
        "end SELF_CONSUMPTION_MIX",
    ]
    assert "bat_1" not in coordinator._battery_settings_fetched_at
    assert coordinator._battery_settings_generation["bat_1"] == 2
    assert coordinator.async_request_refresh.await_count == 2


@pytest.mark.asyncio
async def test_failed_battery_setting_change_keeps_settings(mock_config_entry) -> None:
    """An unsuccessful change neither invalidates the settings nor refreshes."""
    api = AsyncMock()
    api.smart_battery_update_settings.return_value = False
    coordinator = _battery_coordinator_for(api, mock_config_entry)
    coordinator.async_request_refresh = AsyncMock()
    fetched_at = datetime.now(UTC)
    coordinator._battery_settings_fetched_at["bat_1"] = fetched_at

    assert (
        await coordinator.async_update_battery_settings(
            "bat_1", {"batteryMode": "TRADING"}
        )
        is False
    )
    assert coordinator._battery_settings_fetched_at["bat_1"] == fetched_at
    coordinator.async_request_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancelled_battery_settings_request_records_nothing(
    mock_config_entry,
) -> None:
    """A refresh cancelled while a settings request is in flight records
    nothing, so the next refresh fetches again."""
    api = AsyncMock()
    coordinator = _battery_coordinator_for(api, mock_config_entry)
    started = asyncio.Event()

    async def hang(battery_id: str) -> str:
        started.set()
        await asyncio.Event().wait()
        return "never"

    api.smart_battery_settings.side_effect = hang
    refresh = asyncio.create_task(_settings_after_refresh(coordinator, "bat_1"))
    await started.wait()
    refresh.cancel()
    with pytest.raises(asyncio.CancelledError):
        await refresh

    assert "bat_1" not in coordinator._battery_settings
    assert "bat_1" not in coordinator._battery_settings_fetched_at

    api.smart_battery_settings.side_effect = ["settings-1"]
    assert await _settings_after_refresh(coordinator, "bat_1") == {
        "bat_1": "settings-1"
    }


@pytest.mark.asyncio
async def test_battery_settings_failure_logs_only_the_error_type(
    mock_config_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed settings fetch logs only the error type without battery or account data."""
    api = AsyncMock()
    api.smart_battery_settings.side_effect = RequestException(
        "upstream detail: account 12345"
    )
    coordinator = _battery_coordinator_for(api, mock_config_entry)

    with caplog.at_level(logging.DEBUG, logger="custom_components.frank_energie"):
        assert await _settings_after_refresh(coordinator, "bat_1") == {}

    assert "Failed to fetch battery settings (RequestException)" in caplog.text
    assert "bat_1" not in caplog.text
    assert "account 12345" not in caplog.text


@pytest.mark.asyncio
async def test_api_resolution_change_invalidates_same_day_price_cache(
    mock_frank_energie, mock_config_entry
) -> None:
    """Refetch prices when the account resolution changes after today's cache."""
    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    settings_coordinator.data = {}
    price_coordinator = FrankEnergiePriceCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )
    # The resolution endpoint requires a selected electricity connection.
    price_coordinator._connection_id = "selected-electricity"

    now_utc = datetime.now(UTC)
    cached_prices = _make_market_prices_with_resolution(15, now_utc.isoformat())
    refreshed_prices = _full_day_market_prices(
        now_utc.astimezone(ZoneInfo(TIMEZONE_AMSTERDAM)).date(),
        electricity_minutes=60,
    )
    price_coordinator._static_prices_today = cached_prices
    price_coordinator.last_fetch_today = now_utc
    price_coordinator.cached_prices_tomorrow = cached_prices
    price_coordinator.last_fetch_tomorrow = now_utc

    resolution_state = MagicMock(spec=ContractPriceResolutionState)
    resolution_state.activeOption = "PT60M"

    async def fetch_resolution(_connection_id: str | None):
        """Simulate the API updating the coordinator's active resolution."""
        price_coordinator._api_resolution_state = resolution_state
        return resolution_state

    price_coordinator._fetch_contract_price_resolution_state = AsyncMock(
        side_effect=fetch_resolution
    )
    price_coordinator._fetch_prices_with_fallback = AsyncMock(
        return_value=refreshed_prices
    )
    price_coordinator._refresh_tomorrow_cache = AsyncMock(return_value=None)
    price_coordinator._should_skip_api_calls = MagicMock(return_value=False)
    price_coordinator.store.async_save = AsyncMock()

    await price_coordinator._async_update_data()

    price_coordinator._fetch_prices_with_fallback.assert_awaited_once()
    assert price_coordinator._static_prices_today is refreshed_prices
    assert price_coordinator._static_prices_today.electricity.resolution_minutes == 60
    assert price_coordinator.last_fetch_today is not None
    assert price_coordinator.cached_prices_tomorrow is None
    assert price_coordinator.last_fetch_tomorrow is None


@pytest.mark.asyncio
async def test_fetch_user_data_uses_main_user_smart_hvac(
    coordinator: FrankEnergieCoordinator, mock_frank_energie: AsyncMock
) -> None:
    """Attach site-level UserSmartHvac from Me to the existing user service data."""
    mock_frank_energie.is_authenticated = True
    user_data = MagicMock(spec=User)
    user_data.countryCode = "NL"
    user_data.connections = []
    user_data.smartHvac = None
    feature = SimpleNamespace(isActivated=True, is_available_on_site=True)
    mock_frank_energie.user = AsyncMock(return_value=user_data)
    mock_frank_energie.me = AsyncMock(
        return_value=SimpleNamespace(user_smart_hvac=feature)
    )
    mock_frank_energie.smart_hvac_status = AsyncMock(
        side_effect=AssertionError(
            "The legacy SmartHvacStatus query must not be called"
        )
    )

    result = await coordinator._fetch_user_data()

    assert result is user_data
    assert result.smartHvac is feature
    mock_frank_energie.user.assert_awaited_once_with(coordinator.site_reference)
    mock_frank_energie.me.assert_awaited_once_with(coordinator.site_reference)
    mock_frank_energie.smart_hvac_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_fetch_user_data_preserves_false_hvac_activation(
    coordinator: FrankEnergieCoordinator, mock_frank_energie: AsyncMock
) -> None:
    """Preserve explicit False activation independently of service availability."""
    mock_frank_energie.is_authenticated = True
    user_data = MagicMock(spec=User)
    user_data.countryCode = "NL"
    user_data.connections = []
    feature = SimpleNamespace(isActivated=False, is_available_on_site=True)
    mock_frank_energie.user = AsyncMock(return_value=user_data)
    mock_frank_energie.me = AsyncMock(
        return_value=SimpleNamespace(user_smart_hvac=feature)
    )

    result = await coordinator._fetch_user_data()

    assert result is user_data
    assert result.smartHvac is feature
    assert result.smartHvac.isActivated is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "me_data",
    [SimpleNamespace(user_smart_hvac=None), SimpleNamespace()],
)
async def test_fetch_user_data_missing_smart_hvac_is_unknown(
    coordinator: FrankEnergieCoordinator, mock_frank_energie: AsyncMock, me_data: object
) -> None:
    """Missing fields and old library models must not invent a False state."""
    mock_frank_energie.is_authenticated = True
    user_data = MagicMock(spec=User)
    user_data.countryCode = "NL"
    user_data.connections = []
    user_data.smartHvac = SimpleNamespace(isActivated=True)
    mock_frank_energie.user = AsyncMock(return_value=user_data)
    mock_frank_energie.me = AsyncMock(return_value=me_data)

    result = await coordinator._fetch_user_data()

    assert result is user_data
    assert result.smartHvac is None


@pytest.mark.asyncio
async def test_fetch_user_data_isolates_smart_hvac_query_failures(
    coordinator: FrankEnergieCoordinator,
    mock_frank_energie: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Keep user data when Smart HVAC fails without logging private upstream identifiers."""
    mock_frank_energie.is_authenticated = True
    user_data = MagicMock(spec=User)
    user_data.countryCode = "NL"
    user_data.connections = []
    user_data.smartHvac = None
    mock_frank_energie.user = AsyncMock(return_value=user_data)
    mock_frank_energie.me = AsyncMock(
        side_effect=RequestException("synthetic-private-identifier")
    )

    result = await coordinator._fetch_user_data()

    assert result is user_data
    assert result.smartHvac is None
    assert "synthetic-private-identifier" not in caplog.text


@pytest.mark.asyncio
async def test_fetch_user_data_optional_hvac_auth_exception_preserves_other_features(
    coordinator: FrankEnergieCoordinator,
    mock_frank_energie: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Isolate optional Me auth failure without dropping valid account data."""
    caplog.set_level("DEBUG")
    mock_frank_energie.is_authenticated = True
    user_data = MagicMock(spec=User)
    user_data.countryCode = "NL"
    user_data.connections = []
    smart_charging = SimpleNamespace(isActivated=True)
    smart_trading = SimpleNamespace(isActivated=False)
    user_data.smartCharging = smart_charging
    user_data.smartTrading = smart_trading
    user_data.smartHvac = SimpleNamespace(isActivated=True)
    mock_frank_energie.user = AsyncMock(return_value=user_data)
    mock_frank_energie.me = AsyncMock(
        side_effect=AuthException("synthetic-private-identifier")
    )

    result = await coordinator._fetch_user_data()

    assert result is user_data
    assert result.smartHvac is None
    assert result.smartCharging is smart_charging
    assert result.smartTrading is smart_trading
    mock_frank_energie.user.assert_awaited_once_with(coordinator.site_reference)
    mock_frank_energie.me.assert_awaited_once_with(coordinator.site_reference)
    assert "synthetic-private-identifier" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_type", [NetworkError, TimeoutError])
async def test_fetch_user_data_optional_hvac_transport_error_is_isolated(
    coordinator: FrankEnergieCoordinator,
    mock_frank_energie: AsyncMock,
    failure_type: type[Exception],
) -> None:
    """A failed optional HVAC request must not invalidate the other user data."""
    mock_frank_energie.is_authenticated = True
    user_data = MagicMock(spec=User)
    user_data.countryCode = "NL"
    user_data.connections = []
    user_data.smartHvac = None
    mock_frank_energie.user = AsyncMock(return_value=user_data)
    mock_frank_energie.me = AsyncMock(side_effect=failure_type("temporary failure"))

    result = await coordinator._fetch_user_data()

    assert result is user_data
    assert result.smartHvac is None


@pytest.mark.asyncio
async def test_fetch_user_data_propagates_auth_required(
    coordinator: FrankEnergieCoordinator,
    mock_frank_energie: AsyncMock,
) -> None:
    """Allow the coordinator to trigger a reauthentication flow when required."""
    mock_frank_energie.is_authenticated = True
    user_data = MagicMock(spec=User)
    user_data.countryCode = "NL"
    user_data.connections = []
    mock_frank_energie.user = AsyncMock(return_value=user_data)
    mock_frank_energie.me = AsyncMock(
        side_effect=AuthRequiredException("synthetic-auth-rejected")
    )

    with pytest.raises(ConfigEntryAuthFailed, match="authentication is required"):
        await coordinator._fetch_user_data()

    mock_frank_energie.me.assert_awaited_once_with(coordinator.site_reference)


@pytest.mark.asyncio
async def test_pv_feed_in_distinguishes_null_from_failure_and_recovers(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Confirm a missing contract without treating API failures as inactivity."""
    mock_frank_energie.is_authenticated = True
    mock_frank_energie.smart_pv_systems = AsyncMock(return_value=None)
    mock_frank_energie.user_smart_feed_in = AsyncMock(return_value=None)

    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    pv_coordinator = FrankEnergiePVCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )

    with patch.object(pv_coordinator, "_should_skip_api_calls", return_value=False):
        no_contract = await pv_coordinator._async_update_data()
        assert no_contract[DATA_USER_SMART_FEED_IN] is None
        assert no_contract[DATA_USER_SMART_FEED_IN_FETCHED] is True

        mock_frank_energie.user_smart_feed_in.side_effect = RequestException(
            "Temporary API failure"
        )
        failed = await pv_coordinator._async_update_data()
        assert failed[DATA_USER_SMART_FEED_IN] is None
        assert failed[DATA_USER_SMART_FEED_IN_FETCHED] is False

        mock_frank_energie.user_smart_feed_in.side_effect = None
        for is_activated in (True, False):
            status = UserSmartFeedInStatus(
                has_accepted_terms=True,
                is_activated=is_activated,
                is_app_onboarding_available=True,
                is_available_in_country=True,
                user_created_at=datetime(2026, 11, 9, tzinfo=UTC),
                user_id="synthetic-user",
            )
            mock_frank_energie.user_smart_feed_in.return_value = status
            recovered = await pv_coordinator._async_update_data()
            assert recovered[DATA_USER_SMART_FEED_IN] is status
            assert recovered[DATA_USER_SMART_FEED_IN_FETCHED] is True


@pytest.mark.asyncio
async def test_pv_feed_in_skipped_without_authentication(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Do not interpret an unauthenticated skipped request as no contract."""
    mock_frank_energie.is_authenticated = False
    mock_frank_energie.smart_pv_systems = AsyncMock(return_value=None)
    mock_frank_energie.user_smart_feed_in = AsyncMock()

    settings_coordinator = FrankEnergieSettingsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie
    )
    pv_coordinator = FrankEnergiePVCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )
    with patch.object(pv_coordinator, "_should_skip_api_calls", return_value=False):
        data = await pv_coordinator._async_update_data()

    mock_frank_energie.user_smart_feed_in.assert_not_awaited()
    assert data[DATA_USER_SMART_FEED_IN] is None
    assert data[DATA_USER_SMART_FEED_IN_FETCHED] is False


class TestFindLowestConsecutiveHours:
    """Regression tests for cheapest consecutive price-window selection."""

    @staticmethod
    def _make_prices(totals: list[float]) -> list[SimpleNamespace]:
        """Create minimal price-like records with stable object identities."""
        return [SimpleNamespace(total=total) for total in totals]

    @pytest.mark.parametrize(
        ("totals", "window"),
        [
            ([], 4),
            ([1.0], 4),
            ([1.0], 0),
            ([1.0], -1),
        ],
    )
    def test_rejects_invalid_window(
        self,
        coordinator: FrankEnergieCoordinator,
        totals: list[float],
        window: int,
    ) -> None:
        """Reject empty, undersized, or non-positive price windows."""
        assert (
            coordinator._find_lowest_consecutive_hours(
                self._make_prices(totals), window
            )
            is None
        )

    @pytest.mark.parametrize(
        ("totals", "window", "expected_index", "expected_average"),
        [
            ([1.0, 2.0, 3.0], 3, 0, 2.0),
            ([5.0, 1.5, 3.0], 1, 1, 1.5),
            ([10.0, 10.0, 1.0, 2.0, 3.0, 10.0], 3, 2, 2.0),
            ([5.0, 1.0, 2.0, 8.0, 9.0], 2, 1, 1.5),
            ([2.0, 2.0, 2.0, 2.0], 2, 0, 2.0),
            ([-0.1, -0.1, -0.3, 0.8], 2, 1, -0.2),
            ([0.2, 0.2, 0.20000000000001, 0.19999999999998], 2, 2, 0.199999999999995),
        ],
    )
    def test_selects_earliest_lowest_window(
        self,
        coordinator: FrankEnergieCoordinator,
        totals: list[float],
        window: int,
        expected_index: int,
        expected_average: float,
    ) -> None:
        """Return the lowest average and the original boundary price objects."""
        prices = self._make_prices(totals)

        result = coordinator._find_lowest_consecutive_hours(prices, window)

        assert result is not None
        average, start, end = result
        assert average == pytest.approx(expected_average)
        assert start is prices[expected_index]
        assert end is prices[expected_index + window - 1]

    @pytest.mark.parametrize(
        ("totals", "window", "expected_index", "expected_average"),
        [
            ([0.13262] * 4 + [0.5] * 4 + [0.13262] * 4, 4, 0, 0.13262),
            ([0.3, 0.2, 0.3, 0.3, 0.1, 0.3, 0.2] + [0.5] * 17, 4, 1, 0.225),
        ],
    )
    def test_decimal_ties_preserve_first_price_block(
        self,
        coordinator: FrankEnergieCoordinator,
        totals: list[float],
        window: int,
        expected_index: int,
        expected_average: float,
    ) -> None:
        """Do not shift lowest-period events after floating-point drift."""
        prices = self._make_prices(totals)

        result = coordinator._find_lowest_consecutive_hours(prices, window)

        assert result is not None
        average, start, end = result
        assert average == pytest.approx(expected_average)
        assert start is prices[expected_index]
        assert end is prices[expected_index + window - 1]

    @pytest.mark.parametrize(
        "invalid_price",
        [float("nan"), float("inf"), float("-inf")],
    )
    def test_recovers_after_nonfinite_price(
        self,
        coordinator: FrankEnergieCoordinator,
        invalid_price: float,
    ) -> None:
        """Ignore contaminated windows and resume at later finite prices."""
        prices = self._make_prices([0.5, 0.5, invalid_price, 0.4, 0.3, 0.1, 0.2])

        result = coordinator._find_lowest_consecutive_hours(prices, 2)

        assert result is not None
        average, start, end = result
        assert average == pytest.approx(0.15)
        assert start is prices[5]
        assert end is prices[6]

    def test_returns_none_when_every_window_contains_nonfinite_price(
        self,
        coordinator: FrankEnergieCoordinator,
    ) -> None:
        """Do not report a cheapest interval if none has valid prices."""
        prices = self._make_prices([0.1, float("nan"), 0.1])

        assert coordinator._find_lowest_consecutive_hours(prices, 2) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("last_day", "next_day"),
    (
        ("2026-11-30T12:02:23+00:00", "2026-12-01T12:05:00+00:00"),
        ("2026-12-31T12:02:23+00:00", "2027-01-01T12:05:00+00:00"),
    ),
)
async def test_statistics_preserves_last_month_estimate_and_source_time(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    last_day: str,
    next_day: str,
) -> None:
    """Keep the last verified estimate during rollover without pretending it is fresh."""
    from custom_components.frank_energie.sensor import SENSOR_TYPES

    settings_coordinator = MagicMock()
    settings_coordinator.data = {}
    coordinator = FrankEnergieStatisticsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )
    coordinator._should_skip_api_calls = MagicMock(return_value=False)
    summary = MonthSummary.from_dict(
        {
            "data": {
                "monthSummary": {
                    "_id": "synthetic-rollover-summary",
                    "actualCostsUntilLastMeterReadingDate": 0.0,
                    "expectedCostsUntilLastMeterReadingDate": 0.0,
                    "expectedCosts": 101.25,
                    "lastMeterReadingDate": last_day[:10],
                    "meterReadingDayCompleteness": 0.5,
                    "gasExcluded": False,
                    "__typename": "MonthSummaryPayload",
                }
            }
        }
    )
    assert summary is not None
    coordinator._fetch_month_summary = AsyncMock(side_effect=[summary, None, None])
    coordinator._fetch_period_usage = AsyncMock(return_value=None)
    forecast_description = next(
        desc for desc in SENSOR_TYPES if desc.key == "expected_costs_this_month"
    )

    with freeze_time(last_day):
        first_result = await coordinator._async_update_data()
    coordinator.data = first_result
    original_fetched_at = first_result[DATA_MONTH_SUMMARY_FETCHED_AT]
    assert original_fetched_at == datetime.fromisoformat(last_day)
    assert forecast_description.value_fn(first_result) == 101.25

    with freeze_time(next_day):
        retained_result = await coordinator._async_update_data()
    assert retained_result[DATA_MONTH_SUMMARY] is summary
    assert retained_result[DATA_MONTH_SUMMARY_FETCHED_AT] == original_fetched_at
    assert forecast_description.value_fn(retained_result) == 101.25
    assert (
        forecast_description.attr_fn(retained_result)["source_updated_at"]
        == original_fetched_at.isoformat()
    )
    assert "period" not in forecast_description.attr_fn(retained_result)
    coordinator.data = retained_result

    with freeze_time(next_day):
        repeated_result = await coordinator._async_update_data()
    assert repeated_result[DATA_MONTH_SUMMARY_FETCHED_AT] == original_fetched_at
    assert repeated_result[DATA_MONTH_SUMMARY] is summary
    assert coordinator._fetch_month_summary.await_count == 3
    assert coordinator._fetch_period_usage.await_count == 3


@pytest.mark.asyncio
async def test_statistics_replaces_retained_estimate_when_new_summary_arrives(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Replace cached MonthSummary only after the provider supplies a valid newer one."""
    settings_coordinator = MagicMock()
    settings_coordinator.data = {}
    coordinator = FrankEnergieStatisticsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )
    coordinator._should_skip_api_calls = MagicMock(return_value=False)
    initial_summary = SimpleNamespace(expectedCosts=20.0)
    updated_summary = SimpleNamespace(expectedCosts=35.0)
    coordinator._fetch_month_summary = AsyncMock(
        side_effect=[initial_summary, None, updated_summary]
    )
    coordinator._fetch_period_usage = AsyncMock(return_value=None)

    with freeze_time("2026-11-30T12:00:00+00:00"):
        first = await coordinator._async_update_data()
    coordinator.data = first
    with freeze_time("2026-12-01T12:00:00+00:00"):
        second = await coordinator._async_update_data()
    coordinator.data = second
    assert second[DATA_MONTH_SUMMARY] is initial_summary
    assert second[DATA_MONTH_SUMMARY_FETCHED_AT] == first[DATA_MONTH_SUMMARY_FETCHED_AT]

    with freeze_time("2026-12-01T12:10:00+00:00"):
        third = await coordinator._async_update_data()
    assert third[DATA_MONTH_SUMMARY] is updated_summary
    assert third[DATA_MONTH_SUMMARY_FETCHED_AT] == datetime(
        2026, 12, 1, 12, 10, tzinfo=UTC
    )


@pytest.mark.asyncio
async def test_statistics_monthly_estimate_is_scoped_to_delivery_site(
    hass: HomeAssistant,
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Never carry a previous site's forecast into a different selected site."""
    mock_config_entry.add_to_hass(hass)
    settings_coordinator = MagicMock()
    settings_coordinator.data = {}
    coordinator = FrankEnergieStatisticsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )
    coordinator._should_skip_api_calls = MagicMock(return_value=False)
    previous_summary = SimpleNamespace(expectedCosts=15.0)
    coordinator._fetch_month_summary = AsyncMock(side_effect=[previous_summary, None])
    coordinator._fetch_period_usage = AsyncMock(return_value=None)

    first = await coordinator._async_update_data()
    coordinator.data = first
    assert first[DATA_MONTH_SUMMARY] is previous_summary
    assert first[DATA_MONTH_SUMMARY_FETCHED_AT] is not None

    hass.config_entries.async_update_entry(
        mock_config_entry,
        data={**mock_config_entry.data, "site_reference": "different-site"},
    )
    second = await coordinator._async_update_data()
    assert second[DATA_MONTH_SUMMARY] is None
    assert second[DATA_MONTH_SUMMARY_FETCHED_AT] is None


@pytest.mark.asyncio
async def test_statistics_does_not_fabricate_estimate_after_fresh_start(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """An empty coordinator after restart has no estimate or source timestamp."""
    settings_coordinator = MagicMock()
    settings_coordinator.data = {}
    coordinator = FrankEnergieStatisticsCoordinator(
        MagicMock(), mock_config_entry, mock_frank_energie, settings_coordinator
    )
    coordinator._should_skip_api_calls = MagicMock(return_value=False)
    coordinator._fetch_month_summary = AsyncMock(return_value=None)
    coordinator._fetch_period_usage = AsyncMock(return_value=None)

    result = await coordinator._async_update_data()
    assert result[DATA_MONTH_SUMMARY] is None
    assert result[DATA_MONTH_SUMMARY_FETCHED_AT] is None


# --- Battery status history ---------------------------------------------------
#
# The API sometimes sends a null ``lastKnownStatus`` while every other field is
# fresh; the client reports that as UNKNOWN. The status sensor keeps showing
# unknown then. The coordinator only remembers the last reported status, and
# exposes it as explicitly historical data for the sensor's attributes.

_T0 = datetime(2026, 11, 24, 11, 44, tzinfo=UTC)
_UPDATED = datetime(2026, 11, 24, 11, 40, tzinfo=UTC)


def _status_batteries(
    updated: datetime | None = _UPDATED, **status_by_id: str | None
) -> SmartBatteries:
    """Parse synthetic provider plans; None omits the entire summary."""
    batteries = []
    for battery_id, status in status_by_id.items():
        battery = SmartBattery.from_dict({"id": battery_id})
        if status is not None:
            summary = SmartBatterySummary.from_dict(
                {
                    "lastKnownStatus": None if status == "unknown" else status,
                    "lastUpdate": (updated or _UPDATED).isoformat(),
                }
            )
            # Exercise an untimestamped SDK object separately from the required wire field.
            battery.summary = (
                summary if updated is not None else replace(summary, last_update=None)
            )
        batteries.append(battery)
    return SmartBatteries(batteries)


def _observe_status_poll(
    coordinator: FrankEnergieBatteryCoordinator,
    inventory: SmartBatteries | None,
    received_at: datetime,
) -> tuple[dict[str, SmartBatteryStatus], dict[str, ReportedBatteryStatus]]:
    """Apply a poll's inventory observation and collect the resulting steering data."""
    positions = coordinator._observe_battery_inventory(inventory, received_at)
    return coordinator._resolve_battery_statuses(inventory, positions)


def _history(
    coordinator: FrankEnergieBatteryCoordinator,
    minutes: float,
    updated: datetime | None = _UPDATED,
    **status_by_id: str | None,
) -> dict[str, ReportedBatteryStatus]:
    """Return visible historical reports for one poll at a fixed receipt time."""
    _, history = _observe_status_poll(
        coordinator,
        _status_batteries(updated, **status_by_id),
        _T0 + timedelta(minutes=minutes),
    )
    return history


def _updated_at(minutes: float) -> datetime:
    """The summary's ``lastUpdate`` ``minutes`` after the first one."""
    return _UPDATED + timedelta(minutes=minutes)


def test_reported_status_is_remembered_but_not_exposed(
    mock_config_entry: MockConfigEntry,
) -> None:
    """With a status present there is nothing historical to show."""
    coordinator = _battery_coordinator_for(AsyncMock(), mock_config_entry)

    assert _history(coordinator, 0, bat_1="discharge_smart_home") == {}

    reported = coordinator._battery_steering["bat_1"].reported
    assert reported.status == "discharge_smart_home"
    assert reported.seen_at == _T0


def test_missing_status_exposes_the_last_reported_one(
    mock_config_entry: MockConfigEntry,
) -> None:
    """A null status leaves the state alone and offers the previous one as history."""
    coordinator = _battery_coordinator_for(AsyncMock(), mock_config_entry)
    _history(coordinator, 0, bat_1="discharge_smart_home")

    reported = _history(coordinator, 45, _updated_at(45), bat_1="unknown")["bat_1"]

    assert reported.status == "discharge_smart_home"
    assert reported.seen_at == _T0


def test_missing_status_without_history_exposes_nothing(
    mock_config_entry: MockConfigEntry,
) -> None:
    """Nothing was ever reported, so there is nothing to show."""
    coordinator = _battery_coordinator_for(AsyncMock(), mock_config_entry)

    assert _history(coordinator, 0, bat_1="unknown") == {}


def test_a_new_status_ends_the_history(mock_config_entry: MockConfigEntry) -> None:
    """The first status reported again leaves no historical data behind."""
    coordinator = _battery_coordinator_for(AsyncMock(), mock_config_entry)
    _history(coordinator, 0, bat_1="discharge_smart_home")
    _history(coordinator, 45, _updated_at(45), bat_1="unknown")

    assert _history(coordinator, 85, _updated_at(85), bat_1="charge_smart_home") == {}
    assert coordinator._battery_steering["bat_1"].reported.status == "charge_smart_home"
    assert coordinator._battery_steering["bat_1"].reported.seen_at == _T0 + timedelta(
        minutes=85
    )


def test_the_same_summary_served_again_does_not_renew_the_time(
    mock_config_entry: MockConfigEntry,
) -> None:
    """A stale summary repeated by the API is not a new report, so the time of
    the observation stays where it was."""
    coordinator = _battery_coordinator_for(AsyncMock(), mock_config_entry)
    _history(coordinator, 0, bat_1="discharge_smart_home")

    _history(coordinator, 30, _UPDATED, bat_1="discharge_smart_home")  # same summary
    assert coordinator._battery_steering["bat_1"].reported.seen_at == _T0

    _history(coordinator, 35, _updated_at(35), bat_1="discharge_smart_home")  # newer
    assert coordinator._battery_steering["bat_1"].reported.seen_at == _T0 + timedelta(
        minutes=35
    )


@pytest.mark.parametrize("incoming_minute", [2, 10])
def test_older_or_equal_conflicting_plan_keeps_the_accepted_observation(
    mock_config_entry: MockConfigEntry,
    incoming_minute: int,
) -> None:
    """An older or tied conflicting plan cannot renew or replace the accepted plan."""
    coordinator = _battery_coordinator_for(AsyncMock(), mock_config_entry)
    _history(coordinator, 0, _updated_at(10), bat_1="discharge_smart_home")

    states, _ = _observe_status_poll(
        coordinator,
        _status_batteries(_updated_at(incoming_minute), bat_1="charge_smart_home"),
        _T0 + timedelta(minutes=5),
    )
    assert states["bat_1"] == "discharge_smart_home"
    reported = _history(coordinator, 15, _updated_at(15), bat_1="unknown")["bat_1"]
    assert reported.status == "discharge_smart_home"
    assert reported.seen_at == _T0


def test_untimestamped_plan_preserves_the_latest_provider_timestamp(
    mock_config_entry: MockConfigEntry,
) -> None:
    """An untimestamped observation survives a later-arriving older summary."""
    coordinator = _battery_coordinator_for(AsyncMock(), mock_config_entry)
    _history(coordinator, 0, _updated_at(10), bat_1="charge_smart_home")
    _history(coordinator, 5, None, bat_1="discharge_smart_home")

    states, _ = _observe_status_poll(
        coordinator,
        _status_batteries(_updated_at(2), bat_1="idle_smart_home"),
        _T0 + timedelta(minutes=8),
    )
    assert states["bat_1"] == "discharge_smart_home"
    assert coordinator._battery_steering["bat_1"].latest_summary_at == _updated_at(10)
    reported = _history(coordinator, 15, _updated_at(15), bat_1="unknown")["bat_1"]
    assert reported.status == "discharge_smart_home"
    assert reported.seen_at == _T0 + timedelta(minutes=5)


def test_a_summary_without_a_timestamp_is_always_a_new_report(
    mock_config_entry: MockConfigEntry,
) -> None:
    """With no way to tell a repeat, the status is recorded each time."""
    coordinator = _battery_coordinator_for(AsyncMock(), mock_config_entry)
    _history(coordinator, 0, None, bat_1="discharge_smart_home")

    _history(coordinator, 20, None, bat_1="discharge_smart_home")

    assert coordinator._battery_steering["bat_1"].reported.seen_at == _T0 + timedelta(
        minutes=20
    )


def test_history_is_not_kept_across_a_restart(
    mock_config_entry: MockConfigEntry,
) -> None:
    """It lives in memory only, so a new coordinator starts clean."""
    first = _battery_coordinator_for(AsyncMock(), mock_config_entry)
    _history(first, 0, bat_1="discharge_smart_home")
    restarted = _battery_coordinator_for(AsyncMock(), mock_config_entry)

    assert _history(restarted, 5, _updated_at(5), bat_1="unknown") == {}


def test_history_is_per_battery_and_dropped_when_a_battery_is_removed(
    mock_config_entry: MockConfigEntry,
) -> None:
    """Each battery has its own history, and a battery that disappears loses it."""
    coordinator = _battery_coordinator_for(AsyncMock(), mock_config_entry)
    _history(coordinator, 0, bat_1="discharge_smart_home", bat_2="idle_smart_home")

    history = _history(
        coordinator, 5, _updated_at(5), bat_1="unknown", bat_2="charge_smart_home"
    )
    assert list(history) == ["bat_1"]
    assert history["bat_1"].status == "discharge_smart_home"

    _history(coordinator, 10, _updated_at(10), bat_2="charge_smart_home")  # bat_1 gone
    assert "bat_1" not in coordinator._battery_steering
    returned = _history(
        coordinator, 15, _updated_at(1), bat_1="unknown", bat_2="unknown"
    )
    assert returned == {}
    assert coordinator._battery_steering["bat_1"].latest_summary_at == _updated_at(1)
    assert coordinator._battery_steering["bat_2"].latest_summary_at == _updated_at(10)
    other = _history(coordinator, 20, _updated_at(20), bat_1="unknown", bat_2="unknown")
    assert other["bat_2"].status == "charge_smart_home"
    assert "bat_1" not in other


def test_entries_with_the_same_provider_id_keep_independent_history() -> None:
    """A missing or removed plan in one entry cannot change the other entry."""
    first = _battery_coordinator_for(
        AsyncMock(), MockConfigEntry(domain="frank_energie", unique_id="site-a")
    )
    second = _battery_coordinator_for(
        AsyncMock(), MockConfigEntry(domain="frank_energie", unique_id="site-b")
    )
    _history(first, 0, bat_1="discharge_smart_home")
    _history(second, 5, bat_1="charge_smart_home")

    report_a = _history(first, 10, _updated_at(10), bat_1="unknown")["bat_1"]
    _history(first, 15)
    report_b = _history(second, 20, _updated_at(20), bat_1="unknown")["bat_1"]
    assert report_a.status == "discharge_smart_home"
    assert report_a.seen_at == _T0
    assert report_b.status == "charge_smart_home"
    assert report_b.seen_at == _T0 + timedelta(minutes=5)


def test_a_failed_fetch_hides_history_and_preserves_memory(
    mock_config_entry: MockConfigEntry,
) -> None:
    """Unavailable inventories expose no plan or attributes; a later null report recovers history."""
    coordinator = _battery_coordinator_for(AsyncMock(), mock_config_entry)
    _history(coordinator, 0, bat_1="discharge_smart_home")
    shown = _history(coordinator, 5, _updated_at(5), bat_1="unknown")

    assert _observe_status_poll(coordinator, None, _T0) == ({}, {})
    assert _history(coordinator, 30, _updated_at(30), bat_1="unknown") == shown


def test_an_empty_inventory_clears_the_history(
    mock_config_entry: MockConfigEntry,
) -> None:
    """A real response with no batteries does mean they are gone."""
    coordinator = _battery_coordinator_for(AsyncMock(), mock_config_entry)
    _history(coordinator, 0, bat_1="discharge_smart_home")

    _history(coordinator, 5)  # a real, empty inventory

    assert coordinator._battery_steering == {}


def test_a_battery_without_a_summary_has_no_history(
    mock_config_entry: MockConfigEntry,
) -> None:
    """An absent summary hides previously exposed history, even across a failed fetch."""
    coordinator = _battery_coordinator_for(AsyncMock(), mock_config_entry)
    _history(coordinator, 0, bat_1="idle_smart_home")
    shown = _history(coordinator, 5, _updated_at(5), bat_1="unknown")
    assert shown["bat_1"].seen_at == _T0
    assert _observe_status_poll(coordinator, _status_batteries(bat_1=None), _T0) == (
        {},
        {},
    )
    assert _observe_status_poll(coordinator, None, _T0) == ({}, {})
    assert _history(coordinator, 30, _updated_at(30), bat_1="unknown") == shown


@pytest.mark.parametrize(
    "bad_record", ["duplicate", "blank", "invalid_id", "mapping", "invalid_summary"]
)
async def test_malformed_inventory_cannot_overwrite_or_prune_steering_history(
    mock_config_entry: MockConfigEntry,
    bad_record: str,
) -> None:
    """Invalid SDK inventories suppress steering and retain both absent and present batteries."""
    coordinator = _battery_coordinator_for(AsyncMock(), mock_config_entry)
    coordinator.settings_coordinator.data = {}
    _history(coordinator, 0, bat_1="idle_smart_home", bat_2="charge_smart_home")
    shown = _history(coordinator, 10, _updated_at(10), bat_1="unknown", bat_2="unknown")
    malformed = _status_batteries(
        _updated_at(30), bat_1="discharge_smart_home", bad="idle_smart_home"
    )
    malformed.batteries[1] = {
        "duplicate": SmartBattery(id="bat_1"),
        "blank": SmartBattery(id="  "),
        "invalid_id": SmartBattery(id=None),
        "mapping": {"id": "bat_3"},
        "invalid_summary": SmartBattery(id="bat_3", summary={}),
    }[bad_record]

    with (
        patch.object(coordinator, "_should_skip_api_calls", return_value=False),
        patch.object(coordinator, "_fetch_smart_batteries", return_value=malformed),
    ):
        result = await coordinator._async_update_data()

    assert result[DATA_BATTERY_STEERING_STATES] == {}
    assert result[DATA_BATTERY_STATUS_HISTORY] == {}
    assert coordinator._battery_steering["bat_1"].latest_summary_at == _updated_at(10)
    assert coordinator._battery_steering["bat_2"].latest_summary_at == _updated_at(10)
    assert (
        _history(coordinator, 15, _updated_at(15), bat_1="unknown", bat_2="unknown")
        == shown
    )


async def test_battery_update_orders_steering_independently_of_other_fields(
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A stale known plan after a newer null cannot become current or log a recovery."""
    coordinator = _battery_coordinator_for(AsyncMock(), mock_config_entry)
    coordinator.settings_coordinator.data = {}
    stale = _status_batteries(_updated_at(20), bat_1="discharge_smart_home")
    stale.batteries[0].summary.last_known_state_of_charge = 72
    polls = [
        _status_batteries(_updated_at(10), bat_1="idle_smart_home"),
        _status_batteries(_updated_at(30), bat_1="unknown"),
        stale,
        _status_batteries(_updated_at(40), bat_1="charge_smart_home"),
    ]
    freezer.move_to(_T0)
    with (
        patch.object(coordinator, "_should_skip_api_calls", return_value=False),
        patch.object(coordinator, "_fetch_smart_batteries", side_effect=polls),
        caplog.at_level(logging.DEBUG, logger="custom_components.frank_energie"),
    ):
        first = await coordinator._async_update_data()
        freezer.tick(timedelta(minutes=1))
        missing = await coordinator._async_update_data()
        older = await coordinator._async_update_data()
        assert not any("status reported again" in line for line in _status_log(caplog))
        recovered = await coordinator._async_update_data()

    assert first[DATA_BATTERY_STATUS_HISTORY] == {}
    assert missing[DATA_BATTERY_STEERING_STATES]["bat_1"] == "unknown"
    assert older[DATA_BATTERY_STEERING_STATES]["bat_1"] == "unknown"
    assert older[DATA_BATTERY_STATUS_HISTORY] == missing[DATA_BATTERY_STATUS_HISTORY]
    report = older[DATA_BATTERY_STATUS_HISTORY]["bat_1"]
    assert report.status == "idle_smart_home"
    assert report.seen_at == _T0
    assert older[DATA_BATTERIES].batteries[0].summary.last_known_state_of_charge == 72
    assert recovered[DATA_BATTERY_STEERING_STATES]["bat_1"] == "charge_smart_home"
    assert recovered[DATA_BATTERY_STATUS_HISTORY] == {}
    assert sum("status reported again" in line for line in _status_log(caplog)) == 1


@pytest.mark.parametrize(
    ("detail_minute", "detail_status", "expected_plan", "expected_receipt_seconds"),
    [
        (0, "charge_smart_home", "idle_smart_home", 7),
        (1, "charge_smart_home", "idle_smart_home", 7),
        (2, "charge_smart_home", "charge_smart_home", 18),
        (2, "unknown", "idle_smart_home", 7),
    ],
    ids=["older-detail", "equal-detail", "newer-detail", "newer-unknown-detail"],
)
async def test_status_observation_uses_the_accepted_summary_receipt(
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    detail_minute: int,
    detail_status: str,
    expected_plan: str,
    expected_receipt_seconds: int,
) -> None:
    """Order live summaries and retain each receipt time despite slower sessions."""
    api = AsyncMock()
    coordinator = _battery_coordinator_for(api, mock_config_entry)
    coordinator.settings_coordinator.data = {}
    freezer.move_to(_T0)
    detail_received = asyncio.Event()

    async def fetch_inventory() -> SmartBatteries:
        """Simulate time in transit before the inventory summary arrives."""
        freezer.move_to(_T0 + timedelta(seconds=7))
        return _status_batteries(_updated_at(1), bat_1="idle_smart_home")

    async def fetch_detail(battery_id: str) -> SmartBatteryDetails:
        """Return a parsed detail summary at a distinct receipt time."""
        freezer.move_to(_T0 + timedelta(seconds=18))
        detail = _status_batteries(
            _updated_at(detail_minute), **{battery_id: detail_status}
        ).batteries[0]
        detail_received.set()
        return SmartBatteryDetails(
            smart_battery=detail, smart_battery_summary=detail.summary
        )

    async def fetch_sessions(battery_id: str, start: date, end: date) -> None:
        """Finish an independent request after both summaries were received."""
        await detail_received.wait()
        freezer.move_to(_T0 + timedelta(seconds=50))

    api.smart_batteries.side_effect = fetch_inventory
    api.smart_battery_details.side_effect = fetch_detail
    api.smart_battery_sessions.side_effect = fetch_sessions
    with (
        patch.object(coordinator, "_should_skip_api_calls", return_value=False),
        patch.object(coordinator, "_is_smart_trading_enabled", return_value=True),
    ):
        result = await coordinator._async_update_data()

    assert datetime.now(UTC) == _T0 + timedelta(seconds=50)
    assert (
        result[DATA_BATTERIES].batteries[0].summary.last_known_status == detail_status
    )
    expected_current = "unknown" if detail_status == "unknown" else expected_plan
    assert result[DATA_BATTERY_STEERING_STATES]["bat_1"] == expected_current
    shown = _history(coordinator, 5, _updated_at(5), bat_1="unknown")
    assert shown["bat_1"].status == expected_plan
    assert shown["bat_1"].seen_at == _T0 + timedelta(seconds=expected_receipt_seconds)


_STATUS_LOG_FRAGMENTS = (
    "status not reported, last reported",
    "status reported again, the previous one",
)


def _status_log(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The history debug lines, found by their wording."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "custom_components.frank_energie.coordinator"
        and any(fragment in record.getMessage() for fragment in _STATUS_LOG_FRAGMENTS)
    ]


def test_missing_status_is_logged_with_the_age_of_the_last_report(
    mock_config_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """Each poll without a status says what was last reported and how long ago."""
    coordinator = _battery_coordinator_for(AsyncMock(), mock_config_entry)
    _history(coordinator, 0, bat_1="discharge_smart_home")
    caplog.clear()

    with caplog.at_level(logging.DEBUG, logger="custom_components.frank_energie"):
        _history(coordinator, 45, _updated_at(45), bat_1="unknown")
        _history(coordinator, 50, _updated_at(50), bat_1="unknown")

    assert _status_log(caplog) == [
        "Battery 1: status not reported, last reported discharge_smart_home seen 0:45:00 ago",
        "Battery 1: status not reported, last reported discharge_smart_home seen 0:50:00 ago",
    ]


def test_the_return_of_the_status_is_logged_once(
    mock_config_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """The first status after a gap is logged with how long it was missing."""
    coordinator = _battery_coordinator_for(AsyncMock(), mock_config_entry)
    _history(coordinator, 0, bat_1="discharge_smart_home")
    _history(coordinator, 30, _updated_at(30), bat_1="unknown")
    caplog.clear()

    with caplog.at_level(logging.DEBUG, logger="custom_components.frank_energie"):
        _history(coordinator, 50, _updated_at(50), bat_1="charge_smart_home")
        _history(coordinator, 55, _updated_at(55), bat_1="charge_smart_home")

    assert _status_log(caplog) == [
        "Battery 1: status reported again, the previous one was seen 0:50:00 ago"
    ]


def test_status_log_never_names_the_battery_id(
    mock_config_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """Both debug lines identify a battery by position, not by its ID."""
    coordinator = _battery_coordinator_for(AsyncMock(), mock_config_entry)
    _history(coordinator, 0, secret_battery_id="idle_smart_home")
    caplog.clear()

    with caplog.at_level(logging.DEBUG, logger="custom_components.frank_energie"):
        _history(coordinator, 10, _updated_at(10), secret_battery_id="unknown")
        _history(
            coordinator, 20, _updated_at(20), secret_battery_id="charge_smart_home"
        )

    messages = _status_log(caplog)
    assert len(messages) == 2
    assert not any("secret_battery_id" in message for message in messages)


def test_live_statuses_log_nothing(
    mock_config_entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """With a status on every poll, and with none ever reported, nothing is logged."""
    coordinator = _battery_coordinator_for(AsyncMock(), mock_config_entry)

    with caplog.at_level(logging.DEBUG, logger="custom_components.frank_energie"):
        _history(coordinator, 0, bat_1="unknown")  # nothing was reported yet
        _history(coordinator, 5, _updated_at(5), bat_1="idle_smart_home")
        _history(coordinator, 10, _updated_at(10), bat_1="charge_smart_home")

    assert _status_log(caplog) == []


@pytest.mark.parametrize("today_is_newer", [True, False])
async def test_restored_forward_prices_prefer_newer_fetch(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    today_is_newer: bool,
) -> None:
    """Save and restore differing forward prices with their original precedence."""
    mock_frank_energie.is_authenticated = False
    now = datetime(2026, 7, 20, 12, tzinfo=UTC)
    freezer.move_to(now)
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    today = date(2026, 7, 20)
    tomorrow = today + timedelta(days=1)
    today_prices = _full_day_market_prices(today, market_price=0.1)
    today_prices.electricity.price_data.extend(
        _full_day_market_prices(tomorrow, market_price=0.1).electricity.all[:1]
    )
    tomorrow_prices = _full_day_market_prices(tomorrow, market_price=0.2)
    earlier = now - timedelta(hours=1)
    coordinator.last_fetch_today = now if today_is_newer else earlier
    coordinator.last_fetch_tomorrow = earlier if today_is_newer else now
    await coordinator._save_price_result(
        coordinator._price_request_identity(),
        today_prices,
        tomorrow_prices,
        None,
    )

    restored = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    restored.store.async_load = AsyncMock(
        return_value=coordinator.store.async_save.await_args.args[0]
    )
    assert await restored._async_setup()
    prices = restored.data[DATA_ELECTRICITY]
    assert prices is not None
    start = tomorrow_prices.electricity.all[0].date_from
    first_forward = next(price for price in prices.all if price.date_from == start)
    assert first_forward.market_price == pytest.approx(0.1 if today_is_newer else 0.2)


async def test_today_retry_keeps_newer_tomorrow_prices_for_retained_intervals(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A successful today retry must not make carried forward prices look new."""
    mock_frank_energie.is_authenticated = False
    now = datetime(2026, 7, 20, 12, tzinfo=UTC)
    freezer.move_to(now)
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    today = date(2026, 7, 20)
    tomorrow = today + timedelta(days=1)
    initial = _full_day_market_prices(today, gas=False)
    published = _full_day_market_prices(tomorrow, market_price=0.2)
    initial.electricity.price_data.extend(
        _full_day_market_prices(tomorrow, market_price=0.1).electricity.all[:2]
    )
    later = _full_day_market_prices(tomorrow + timedelta(days=1), market_price=0.1)
    initial.electricity.price_data.extend(later.electricity.all[:1])
    retry = _full_day_market_prices(today)
    revised = copy(published.electricity.all[1])
    revised.market_price = 0.3
    retry.electricity.price_data.append(revised)
    coordinator._fetch_prices_with_fallback = AsyncMock(side_effect=[initial, retry])
    coordinator._fetch_tomorrow_data = AsyncMock(return_value=published)

    first_result = await coordinator._async_update_data()
    freezer.move_to(now + timedelta(minutes=5))
    retry_result = await coordinator._async_update_data()
    freezer.move_to(now + timedelta(minutes=10))
    cached_result = await coordinator._async_update_data()

    start = published.electricity.all[0].date_from
    for result, expected in (
        (first_result, [0.2, 0.2]),
        (retry_result, [0.2, 0.3]),
        (cached_result, [0.2, 0.3]),
    ):
        electricity = result[DATA_ELECTRICITY]
        assert electricity is not None
        forward = [
            price.market_price for price in electricity.all if price.date_from >= start
        ]
        assert forward[:2] == pytest.approx(expected)
        assert electricity.all[-1].date_from == later.electricity.all[0].date_from
        assert electricity.all[-1].market_price == pytest.approx(0.1)
    assert coordinator._fetch_prices_with_fallback.await_count == 2
    coordinator._fetch_tomorrow_data.assert_awaited_once()


@pytest.mark.parametrize(
    ("fresh_tomorrow_update", "partial_tomorrow_cache"),
    [(False, False), (True, False), (True, True)],
)
async def test_fresh_forward_prices_override_older_tomorrow_cache(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    fresh_tomorrow_update: bool,
    partial_tomorrow_cache: bool,
) -> None:
    """Retain live forward prices through cache refresh, restore and promotion."""
    mock_frank_energie.is_authenticated = False
    now_utc = datetime(2026, 7, 20, 12, 15, tzinfo=UTC)
    freezer.move_to(now_utc)
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    today = _full_day_market_prices(date(2026, 7, 20))
    tomorrow = _full_day_market_prices(date(2026, 7, 21), market_price=0.2)
    if partial_tomorrow_cache:
        tomorrow.electricity.price_data = tomorrow.electricity.all[:3]
        tomorrow.gas.price_data = tomorrow.gas.all[:3]

    for series_today, series_tomorrow in (
        (today.electricity, tomorrow.electricity),
        (today.gas, tomorrow.gas),
    ):
        revised = copy(series_tomorrow.all[0])
        revised.market_price = -0.3
        series_today.price_data.append(revised)
        next_revised = copy(series_tomorrow.all[1])
        next_revised.market_price = -0.3
        series_today.price_data.append(next_revised)

    coordinator.cached_prices_tomorrow = tomorrow
    coordinator.last_fetch_tomorrow = (
        None if fresh_tomorrow_update else now_utc - timedelta(hours=1)
    )
    coordinator._fetch_prices_with_fallback = AsyncMock(return_value=today)
    revised_tomorrow = _full_day_market_prices(date(2026, 7, 21), market_price=0.4)
    revised_tomorrow.electricity.price_data = revised_tomorrow.electricity.all[1:2]
    revised_tomorrow.gas.price_data = revised_tomorrow.gas.all[1:2]
    coordinator._fetch_tomorrow_data = AsyncMock(side_effect=[revised_tomorrow, None])
    result = await coordinator._async_update_data()
    first_saved = coordinator.store.async_save.await_args.args[0]

    freezer.move_to(now_utc + timedelta(minutes=5))
    cached_result = await coordinator._async_update_data()
    coordinator._fetch_prices_with_fallback.assert_awaited_once()
    assert coordinator._fetch_tomorrow_data.await_count == (
        2 if partial_tomorrow_cache else int(fresh_tomorrow_update)
    )
    assert (coordinator.last_fetch_tomorrow is None) is partial_tomorrow_cache

    restored = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    restored.store.async_load = AsyncMock(return_value=first_saved)
    assert await restored._async_setup()
    restored_result = restored.data

    freezer.move_to(datetime(2026, 7, 20, 22, tzinfo=UTC))
    restored.promote_tomorrow_prices()
    assert restored.cached_prices_tomorrow is None
    assert restored.last_fetch_tomorrow is None

    expected_second = 0.4 if fresh_tomorrow_update else -0.3
    for snapshot in (result, cached_result, restored_result, restored.data):
        _assert_forward_price_precedence(snapshot, tomorrow, expected_second)

    assert tomorrow.electricity.all[0].market_price == pytest.approx(0.2)
    assert tomorrow.gas.all[0].market_price == pytest.approx(0.2)


def _assert_forward_price_precedence(
    snapshot: FrankEnergieData, original: MarketPrices, expected_second: float
) -> None:
    """Check revised and unaffected electricity and gas prices without duplicates."""
    for commodity, original_series in (
        (DATA_ELECTRICITY, original.electricity),
        (DATA_GAS, original.gas),
    ):
        prices = snapshot[commodity]
        assert prices is not None
        starts = {price.date_from for price in original_series.all[:2]}
        forward = [
            price.market_price for price in prices.all if price.date_from in starts
        ]
        assert forward == pytest.approx([-0.3, expected_second])
        assert prices.all[-1].market_price == pytest.approx(0.2)


def test_persisted_price_winners_preserve_whole_intervals() -> None:
    """Do not split a superseded hour or copy unrelated forward intervals."""
    market_day = date(2026, 7, 21)
    source = _full_day_market_prices(market_day, electricity_minutes=60).electricity
    published = _full_day_market_prices(market_day, market_price=-0.3).electricity
    source.price_data = source.all[:1]
    published.price_data = [published.all[1], published.all[4]]

    resolved = FrankEnergiePriceCoordinator._source_price_winners(source, published)

    assert resolved is not None
    assert resolved.all == published.all[:1]
    assert resolved.resolution_minutes == 15
    assert source.resolution_minutes == 60
    assert len(source.all) == 1
    assert source.all[0].date_till == published.all[1].date_from


@pytest.mark.parametrize(
    "today",
    [date(2026, 1, 1), date(2026, 3, 29), date(2026, 8, 1), date(2026, 10, 25)],
)
@pytest.mark.parametrize(
    ("old_minutes", "new_minutes"), [(15, 15), (60, 60), (15, 60), (60, 15)]
)
@pytest.mark.parametrize("promote", [False, True])
@pytest.mark.parametrize(
    "contracts",
    [None, ["ELECTRICITY"], ["GAS"], ["ELECTRICITY", "GAS"]],
    ids=["public", "electricity-only", "gas-only", "dual"],
)
async def test_previous_hour_prices_survive_midnight_refresh(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    today: date,
    old_minutes: int,
    new_minutes: int,
    promote: bool,
    contracts: list[str] | None,
) -> None:
    """Publish real previous-hour/quarter values through rollover and refetch."""
    mock_frank_energie.is_authenticated = contracts is not None
    entry = MockConfigEntry(
        domain=mock_config_entry.domain,
        data=dict(mock_config_entry.data),
        options={"resolution": f"PT{new_minutes}M"},
    )
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, entry, contracts
    )
    tz = ZoneInfo(TIMEZONE_AMSTERDAM)
    midnight = datetime.combine(today, datetime.min.time(), tz).astimezone(UTC)
    previous = _full_day_market_prices(
        today - timedelta(days=1),
        electricity_minutes=old_minutes,
        market_price=-0.12,
        electricity=contracts is None or "ELECTRICITY" in contracts,
        gas=contracts is None or "GAS" in contracts,
    )
    incoming = _full_day_market_prices(
        today,
        electricity_minutes=new_minutes,
        market_price=0.0,
        electricity=contracts is None or "ELECTRICITY" in contracts,
        gas=contracts is None or "GAS" in contracts,
    )
    coordinator._static_prices_today = previous
    coordinator.cached_prices = {
        DATA_ELECTRICITY: previous.electricity,
        DATA_GAS: previous.gas,
    }
    coordinator.last_fetch_today = midnight - timedelta(hours=2)
    descriptions = {description.key: description for description in SENSOR_TYPES}
    freezer.move_to(midnight - timedelta(minutes=15))
    _assert_pre_midnight_values(
        descriptions, coordinator.cached_prices, previous, midnight, old_minutes
    )
    freezer.move_to(midnight)
    if promote:
        coordinator.cached_prices_tomorrow = incoming
        coordinator.last_fetch_tomorrow = midnight - timedelta(hours=2)
        coordinator.promote_tomorrow_prices()
        assert coordinator.cached_prices_tomorrow is None
        assert coordinator.last_fetch_tomorrow is None

    coordinator._fetch_prices_with_fallback = AsyncMock(return_value=incoming)
    for minutes in (0, 15, 30, 45, 60):
        freezer.move_to(midnight + timedelta(minutes=minutes))
        coordinator.last_fetch_today = None
        result = await coordinator._async_update_data()
        expected_series = previous if minutes < 60 else incoming
        _assert_previous_hour_sensor_values(descriptions, result, expected_series)
        if new_minutes == 15 and (contracts is None or "ELECTRICITY" in contracts):
            quarter_series = previous if minutes == 0 else incoming
            previous_quarter_start = dt_util.utcnow().replace(
                second=0, microsecond=0
            ) - timedelta(minutes=dt_util.utcnow().minute % 15 + 15)
            expected_quarter = next(
                (
                    price
                    for price in quarter_series.electricity.all
                    if price.date_from <= previous_quarter_start < price.date_till
                ),
                None,
            )
            assert expected_quarter is not None
            assert descriptions["elec_previousquarterhour_market"].value_fn(
                result
            ) == pytest.approx(expected_quarter.market_price)
            assert descriptions["elec_previousquarterhour"].value_fn(
                result
            ) == pytest.approx(expected_quarter.total)
    saved = _market_prices_to_dict(coordinator._static_prices_today)
    restored = _market_prices_to_dict(_dict_to_market_prices(saved))
    assert restored["electricity"] == saved["electricity"]
    assert restored["gas"] == saved["gas"]


def _assert_pre_midnight_values(
    descriptions: dict[str, FrankEnergieEntityDescription],
    result: FrankEnergieData,
    previous: MarketPrices,
    midnight: datetime,
    old_minutes: int,
) -> None:
    """Check 23:45 local using exact UTC hour and quarter boundaries."""
    _assert_previous_hour_sensor_values(descriptions, result, previous)
    if not previous.electricity.all:
        return
    hour = next(
        (
            price
            for price in previous.electricity.all
            if price.date_from == midnight - timedelta(hours=2)
        ),
        None,
    )
    assert hour is not None
    assert hour.date_from == midnight - timedelta(hours=2)
    if old_minutes == 15:
        quarter = next(
            (
                price
                for price in previous.electricity.all
                if price.date_from == midnight - timedelta(minutes=30)
            ),
            None,
        )
        assert quarter is not None
        assert quarter.date_from == midnight - timedelta(minutes=30)
        assert descriptions["elec_previousquarterhour_market"].value_fn(
            result
        ) == pytest.approx(quarter.market_price)
        assert descriptions["elec_previousquarterhour"].value_fn(
            result
        ) == pytest.approx(quarter.total)


def _assert_previous_hour_sensor_values(
    descriptions: dict[str, FrankEnergieEntityDescription],
    result: FrankEnergieData,
    expected: MarketPrices,
) -> None:
    """Check sensor values against the fixture's previous UTC hour."""
    previous_start = dt_util.utcnow().replace(
        minute=0, second=0, microsecond=0
    ) - timedelta(hours=1)
    for prefix, series in (("elec", expected.electricity), ("gas", expected.gas)):
        all_in_key = (
            "elec_previoushour" if prefix == "elec" else "gas_previoushour_all_in"
        )
        if not series.all:
            absent = result[DATA_ELECTRICITY if prefix == "elec" else DATA_GAS]
            assert absent is None or not absent.all
            continue
        price = next(
            (
                item
                for item in series.all
                if item.date_from.astimezone(UTC) == previous_start
            ),
            None,
        )
        assert price is not None
        assert descriptions[f"{prefix}_previoushour_market"].value_fn(
            result
        ) == pytest.approx(price.market_price)
        assert descriptions[all_in_key].value_fn(result) == pytest.approx(price.total)


def test_history_merge_replaces_overlaps_and_preserves_nonoverlapping_prices() -> None:
    """Fresh values win without mutating sources or expanding old history."""
    today = date(2026, 7, 21)
    cached = _make_market_prices_with_resolution(
        15,
        "2026-07-19T20:00:00Z",
        "2026-07-20T21:45:00Z",
        "2026-07-20T22:00:00Z",
        "2026-07-20T22:15:00Z",
        "2026-07-20T23:00:00Z",
    ).electricity
    incoming = _make_market_prices_with_resolution(
        60, "2026-07-20T22:00:00Z"
    ).electricity
    incoming.price_data[0].market_price = -0.2
    original = tuple(cached.all)

    merged = FrankEnergieCoordinator._merge_price_history(cached, incoming, today)

    assert merged.all == [original[1], incoming.all[0], original[4]]
    assert merged.all[1].market_price == pytest.approx(-0.2)
    assert tuple(cached.all) == original
    assert len(incoming.all) == 1


def test_price_merge_normalizes_duplicate_and_overlapping_source_intervals() -> None:
    """The last complete incoming period wins without mutating either source."""
    day = date(2026, 7, 21)
    cached = _full_day_price_data(day, "electricity", 60, market_price=0.1)
    cached.price_data = [cached.all[0], cached.all[0], cached.all[1]]
    incoming = _full_day_price_data(day, "electricity", 15, market_price=0.2)
    replacement = _full_day_price_data(day, "electricity", 60, market_price=-0.2)
    incoming.price_data = [incoming.all[0], incoming.all[0], replacement.all[0]]
    original_cached = tuple(cached.all)
    original_incoming = tuple(incoming.all)

    merged = FrankEnergieCoordinator._merge_price_intervals(cached, incoming)

    assert merged is not None
    assert [
        (price.date_from, price.date_till, price.market_price) for price in merged.all
    ] == [
        (replacement.all[0].date_from, replacement.all[0].date_till, -0.2),
        (cached.all[2].date_from, cached.all[2].date_till, 0.1),
    ]
    assert tuple(cached.all) == original_cached
    assert tuple(incoming.all) == original_incoming


async def test_revised_tomorrow_price_supersedes_cached_forward_price(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Publish the latest tomorrow price without changing today's active price."""
    mock_frank_energie.is_authenticated = False
    now_utc = datetime(2026, 7, 20, 12, 15, tzinfo=UTC)
    freezer.move_to(now_utc)
    today = date(2026, 7, 20)
    tomorrow = today + timedelta(days=1)
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    original = _full_day_market_prices(today, market_price=-0.1)
    stale = _full_day_market_prices(tomorrow, market_price=0.1)
    revised = _full_day_market_prices(tomorrow, market_price=0.25)
    coordinator._static_prices_today = MarketPrices(
        electricity=FrankEnergieCoordinator._merge_price_intervals(
            original.electricity, stale.electricity
        ),
        gas=FrankEnergieCoordinator._merge_price_intervals(original.gas, stale.gas),
        energy_country="NL",
    )
    coordinator.last_fetch_today = now_utc
    coordinator.cached_prices_tomorrow = stale
    coordinator._fetch_tomorrow_data = AsyncMock(return_value=revised)

    result = await coordinator._async_update_data()

    coordinator._fetch_tomorrow_data.assert_awaited_once_with(tomorrow)
    assert result[DATA_ELECTRICITY].current.market_price == pytest.approx(-0.1)
    assert result[DATA_ELECTRICITY].all[-1].market_price == pytest.approx(0.25)
    assert result[DATA_GAS].all[-1].market_price == pytest.approx(0.25)
    assert len(result[DATA_ELECTRICITY].all) == 192
    assert len(result[DATA_GAS].all) == 48


@pytest.mark.parametrize(("old_minutes", "new_minutes"), [(15, 60), (60, 15)])
def test_midnight_promotion_discards_incompatible_forward_resolution(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    old_minutes: int,
    new_minutes: int,
) -> None:
    """Keep yesterday but publish only the new day's electricity resolution."""
    mock_frank_energie.is_authenticated = False
    today = date(2026, 7, 21)
    midnight = datetime.combine(
        today, datetime.min.time(), ZoneInfo(TIMEZONE_AMSTERDAM)
    ).astimezone(UTC)
    freezer.move_to(midnight)
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    yesterday = _full_day_market_prices(
        today - timedelta(days=1), electricity_minutes=old_minutes
    )
    stale = _full_day_market_prices(
        today, electricity_minutes=old_minutes, market_price=0.9
    )
    promoted = _full_day_market_prices(
        today, electricity_minutes=new_minutes, market_price=-0.2
    )
    promoted.electricity.price_data = promoted.electricity.all[:2]
    coordinator._static_prices_today = yesterday
    coordinator.cached_prices = {
        DATA_ELECTRICITY: FrankEnergieCoordinator._merge_price_intervals(
            yesterday.electricity, stale.electricity
        ),
        DATA_GAS: yesterday.gas,
    }
    coordinator.cached_prices_tomorrow = promoted
    coordinator.last_fetch_tomorrow = midnight - timedelta(hours=2)

    coordinator.promote_tomorrow_prices()

    electricity = coordinator.data[DATA_ELECTRICITY]
    assert electricity is not None
    assert len(electricity.all) == 24 * 60 // old_minutes + 2
    assert [price for price in electricity.all if price.market_price == 0.9] == []
    assert [
        price for price in electricity.all if price.market_price == -0.2
    ] == promoted.electricity.all
    assert electricity.all[0].date_from == yesterday.electricity.all[0].date_from
    assert coordinator.cached_prices_tomorrow is None
    assert coordinator.last_fetch_tomorrow is None


def test_midnight_promotion_defers_internally_mixed_electricity_intervals(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Keep yesterday and gas while waiting for a valid new-day electricity set."""
    mock_frank_energie.is_authenticated = False
    day = date(2026, 7, 21)
    midnight = datetime.combine(
        day, datetime.min.time(), ZoneInfo(TIMEZONE_AMSTERDAM)
    ).astimezone(UTC)
    freezer.move_to(midnight)
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    previous = _full_day_market_prices(day - timedelta(days=1), market_price=-0.1)
    mixed = _full_day_market_prices(day, electricity_minutes=60, market_price=0.25)
    quarter = _full_day_price_data(day, "electricity", 15, market_price=0.25)
    mixed.electricity.price_data = [*quarter.all[:4], *mixed.electricity.all[1:]]
    coordinator._static_prices_today = previous
    coordinator.cached_prices = {
        DATA_ELECTRICITY: previous.electricity,
        DATA_GAS: previous.gas,
    }
    coordinator.cached_prices_tomorrow = mixed

    coordinator.promote_tomorrow_prices()

    assert coordinator.data[DATA_ELECTRICITY].all == previous.electricity.all
    assert coordinator.data[DATA_ELECTRICITY].current is None
    assert coordinator.data[DATA_GAS].current.market_price == pytest.approx(0.25)
    assert coordinator.last_fetch_tomorrow is None
    assert coordinator.cached_prices_tomorrow is None


@pytest.mark.parametrize(
    ("day", "minutes", "electricity_count", "gas_count", "dst"),
    [
        (date(2026, 3, 29), 15, 92, 23, True),
        (date(2026, 7, 21), 15, 96, 24, False),
        (date(2026, 10, 25), 60, 25, 25, True),
    ],
)
def test_day_count_sensors_exclude_historical_and_forward_prices(
    freezer: FrozenDateTimeFactory,
    day: date,
    minutes: int,
    electricity_count: int,
    gas_count: int,
    dst: bool,
) -> None:
    """Count the actual Amsterdam day, including both sides of DST transitions."""
    freezer.move_to(
        datetime.combine(
            day, datetime.min.time(), ZoneInfo(TIMEZONE_AMSTERDAM)
        ).astimezone(UTC)
    )
    yesterday = _full_day_market_prices(
        day - timedelta(days=1), electricity_minutes=minutes
    )
    current = _full_day_market_prices(day, electricity_minutes=minutes)
    tomorrow = _full_day_market_prices(
        day + timedelta(days=1), electricity_minutes=minutes
    )
    electricity = PriceData([], energy_type="electricity")
    gas = PriceData([], energy_type="gas")
    electricity.price_data = [
        *yesterday.electricity.all,
        *current.electricity.all,
        *tomorrow.electricity.all,
    ]
    gas.price_data = [*yesterday.gas.all, *current.gas.all, *tomorrow.gas.all]
    descriptions = {description.key: description for description in SENSOR_TYPES}
    data = {DATA_ELECTRICITY: electricity, DATA_GAS: gas}

    assert descriptions["elec_hourcount"].value_fn(data) == electricity_count
    assert descriptions["gas_hourcount"].value_fn(data) == gas_count
    assert descriptions["elec_hourcount"].attr_fn(data) == (
        {"DST": True} if dst else {}
    )
    electricity.price_data.pop(len(yesterday.electricity.all))
    assert descriptions["elec_hourcount"].value_fn(data) == electricity_count - 1


@pytest.mark.parametrize("contracts", (["GAS"], ["ELECTRICITY", "GAS"]))
async def test_site_switch_cannot_promote_previous_site_prices(
    hass: HomeAssistant,
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    contracts: list[str],
) -> None:
    """Clear live and forward caches when the selected site changes in one entry."""
    mock_frank_energie.is_authenticated = True
    today = date(2026, 7, 21)
    midnight = datetime.combine(
        today, datetime.min.time(), ZoneInfo(TIMEZONE_AMSTERDAM)
    ).astimezone(UTC)
    freezer.move_to(midnight)
    entry = MockConfigEntry(
        domain=mock_config_entry.domain, data={"site_reference": "site-a"}
    )
    entry.add_to_hass(hass)
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, entry, contracts
    )
    old_site = _full_day_market_prices(today - timedelta(days=1), market_price=0.9)
    old_tomorrow = _full_day_market_prices(today, market_price=0.9)
    coordinator._static_prices_today = old_site
    coordinator.cached_prices = {
        DATA_ELECTRICITY: old_site.electricity,
        DATA_GAS: old_site.gas,
    }
    coordinator.data = coordinator.cached_prices
    coordinator.cached_prices_tomorrow = old_tomorrow
    coordinator.last_fetch_tomorrow = midnight - timedelta(hours=2)
    hass.config_entries.async_update_entry(entry, data={"site_reference": "site-b"})

    coordinator.promote_tomorrow_prices()

    assert coordinator._static_prices_today is None
    assert coordinator.cached_prices_tomorrow is None
    assert coordinator.cached_prices is None
    assert coordinator.data[DATA_ELECTRICITY] is None
    assert coordinator.data[DATA_GAS] is None
    assert coordinator.last_fetch_tomorrow is None

    new_site = _full_day_market_prices(
        today,
        electricity="ELECTRICITY" in contracts,
        gas="GAS" in contracts,
        market_price=0.25,
    )
    coordinator._fetch_prices_with_fallback = AsyncMock(return_value=new_site)
    refreshed = await coordinator._async_update_data()
    commodity = DATA_ELECTRICITY if "ELECTRICITY" in contracts else DATA_GAS
    assert refreshed[commodity].all[0].market_price == pytest.approx(0.25)
    assert all(price.market_price != 0.9 for price in refreshed[commodity].all)
    assert coordinator.store.async_save.call_args.args[0]["site_reference"] == "site-b"


async def test_real_price_store_restarts_with_history_and_isolates_entries(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_frank_energie: AsyncMock,
) -> None:
    """Save to Home Assistant Store and restore it into a new coordinator instance."""
    mock_frank_energie.is_authenticated = False
    day = date(2026, 7, 21)
    midnight = datetime.combine(
        day, datetime.min.time(), ZoneInfo(TIMEZONE_AMSTERDAM)
    ).astimezone(UTC)
    freezer.move_to(midnight + timedelta(minutes=15))
    entry = MockConfigEntry(
        domain="frank_energie",
        data={"site_reference": "site-a"},
        options={"resolution": "PT15M"},
        state=ConfigEntryState.SETUP_IN_PROGRESS,
    )
    entry.add_to_hass(hass)
    initial = _price_coordinator_for_cache_test(mock_frank_energie, entry, None)
    initial.store = price_cache_store(hass, entry.entry_id)
    initial._static_prices_today = _full_day_market_prices(
        day - timedelta(days=1), market_price=-0.1
    )
    current = _full_day_market_prices(day, market_price=0.25)
    initial._fetch_prices_with_fallback = AsyncMock(return_value=current)

    await initial._async_update_data()
    await hass.async_block_till_done()

    restored = _price_coordinator_for_cache_test(mock_frank_energie, entry, None)
    restored.store = price_cache_store(hass, entry.entry_id)
    assert await restored._async_setup()
    assert restored.data[DATA_ELECTRICITY].previous_hour.market_price == pytest.approx(
        -0.1
    )
    assert restored.data[DATA_GAS].previous_hour.market_price == pytest.approx(-0.1)
    assert restored.data[DATA_ELECTRICITY].current.market_price == pytest.approx(0.25)

    different_site = MockConfigEntry(
        domain="frank_energie",
        data={"site_reference": "site-b"},
        options={"resolution": "PT15M"},
        entry_id=entry.entry_id,
    )
    mismatch = _price_coordinator_for_cache_test(
        mock_frank_energie, different_site, None
    )
    mismatch.store = price_cache_store(hass, entry.entry_id)
    assert not await mismatch._async_setup()
    assert mismatch._static_prices_today is None

    sibling = MockConfigEntry(domain="frank_energie", data={"site_reference": "site-a"})
    separate = _price_coordinator_for_cache_test(mock_frank_energie, sibling, None)
    separate.store = price_cache_store(hass, sibling.entry_id)
    assert not await separate._async_setup()


@pytest.mark.parametrize("first_response", ["empty", "electricity-only", "gas-only"])
@pytest.mark.parametrize("promote", [False, True])
async def test_midnight_partial_or_empty_fetch_retains_history_until_recovery(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    first_response: str,
    promote: bool,
) -> None:
    """Keep old values through an incomplete fetch and publish the next live day."""
    mock_frank_energie.is_authenticated = False
    day = date(2026, 7, 21)
    midnight = datetime.combine(
        day, datetime.min.time(), ZoneInfo(TIMEZONE_AMSTERDAM)
    ).astimezone(UTC)
    freezer.move_to(midnight + timedelta(minutes=15))
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    coordinator._static_prices_today = _full_day_market_prices(
        day - timedelta(days=1), market_price=-0.1
    )
    partial = (
        None
        if first_response == "empty"
        else _full_day_market_prices(
            day,
            electricity=first_response == "electricity-only",
            gas=first_response == "gas-only",
            market_price=0.25,
        )
    )
    if promote:
        previous = coordinator._static_prices_today
        coordinator.cached_prices = {
            DATA_ELECTRICITY: previous.electricity,
            DATA_GAS: previous.gas,
        }
        coordinator.cached_prices_tomorrow = partial
        coordinator.last_fetch_tomorrow = midnight - timedelta(hours=2)
        coordinator.promote_tomorrow_prices()
        assert coordinator.cached_prices_tomorrow is None
        assert coordinator.last_fetch_tomorrow is None
    recovered = _full_day_market_prices(day, market_price=0.25)
    coordinator._fetch_price_sources = AsyncMock(
        side_effect=[(partial, None), (recovered, None)]
    )
    descriptions = {description.key: description for description in SENSOR_TYPES}

    first = await coordinator._async_update_data()

    assert coordinator.last_fetch_today is None
    for commodity, prefix in ((DATA_ELECTRICITY, "elec"), (DATA_GAS, "gas")):
        series = first[commodity]
        assert series.previous_hour.market_price == pytest.approx(-0.1)
        assert descriptions[f"{prefix}_previoushour_market"].value_fn(
            first
        ) == pytest.approx(-0.1)
        if first_response == "empty" or first_response != f"{commodity}-only":
            assert series.current is None
            assert descriptions[f"{prefix}_nexthour_market"].value_fn(first) is None

    freezer.move_to(midnight + timedelta(minutes=30))
    second = await coordinator._async_update_data()

    assert coordinator._fetch_price_sources.await_count == 2
    assert coordinator.last_fetch_today == dt_util.utcnow()
    for commodity, prefix in ((DATA_ELECTRICITY, "elec"), (DATA_GAS, "gas")):
        assert second[commodity].previous_hour.market_price == pytest.approx(-0.1)
        assert second[commodity].current.market_price == pytest.approx(0.25)
        assert descriptions[f"{prefix}_previoushour_market"].value_fn(
            second
        ) == pytest.approx(-0.1)
        assert descriptions[f"{prefix}_nexthour_market"].value_fn(
            second
        ) == pytest.approx(0.25)
    assert descriptions["elec_avg_market"].value_fn(second) == pytest.approx(0.25)
    assert descriptions["gas_today_avg_all_in"].value_fn(second) == pytest.approx(
        recovered.gas.all[0].total
    )


@pytest.mark.parametrize(
    "contracts",
    [None, ["ELECTRICITY"], ["GAS"], ["ELECTRICITY", "GAS"]],
    ids=["public", "electricity-only", "gas-only", "dual"],
)
@pytest.mark.parametrize("has_history", [True, False])
async def test_previous_hour_sensor_after_cache_restore(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    contracts: list[str] | None,
    has_history: bool,
) -> None:
    """Restore entry-scoped cache and publish real entity values after midnight."""
    today = date(2026, 8, 1)
    tz = ZoneInfo(TIMEZONE_AMSTERDAM)
    midnight = datetime.combine(today, datetime.min.time(), tz).astimezone(UTC)
    freezer.move_to(midnight + timedelta(minutes=15))
    mock_frank_energie.is_authenticated = contracts is not None
    entry = MockConfigEntry(
        domain=mock_config_entry.domain,
        data=dict(mock_config_entry.data),
        options={"resolution": "PT15M"},
    )
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, entry, contracts
    )
    yesterday = today - timedelta(days=1)
    cached = _full_day_market_prices(
        yesterday,
        electricity=has_history and (contracts is None or "ELECTRICITY" in contracts),
        gas=has_history and (contracts is None or "GAS" in contracts),
        market_price=-0.1,
    )
    incoming = _full_day_market_prices(
        today,
        electricity=contracts is None or "ELECTRICITY" in contracts,
        gas=contracts is None or "GAS" in contracts,
        market_price=0.0,
    )
    coordinator.store.async_load = AsyncMock(
        return_value={
            "site_reference": entry.data.get("site_reference"),
            "connection_id": None,
            "prices_today": _market_prices_to_dict(cached),
            "prices_tomorrow": _market_prices_to_dict(incoming),
            "last_fetch_today": (midnight - timedelta(hours=2)).isoformat(),
            "last_fetch_tomorrow": (midnight - timedelta(hours=2)).isoformat(),
        }
    )
    assert await coordinator._async_setup()
    coordinator._fetch_prices_with_fallback = AsyncMock(return_value=incoming)
    coordinator.data = await coordinator._async_update_data()

    descriptions = {description.key: description for description in SENSOR_TYPES}
    for key, contract in (
        ("elec_previoushour_market", "ELECTRICITY"),
        ("gas_previoushour_market", "GAS"),
    ):
        sensor = FrankEnergieSensor(coordinator, descriptions[key], entry)
        if has_history and (contracts is None or contract in contracts):
            assert sensor.native_value == pytest.approx(-0.1)
        else:
            assert sensor.native_value is None

    coordinator.store.async_save.assert_awaited()
    saved = coordinator.store.async_save.call_args.args[0]
    sibling_entry = MockConfigEntry(
        domain=entry.domain,
        data=dict(entry.data),
        options=dict(entry.options),
        entry_id="other-price-entry",
    )
    sibling = _price_coordinator_for_cache_test(
        mock_frank_energie, sibling_entry, contracts
    )
    sibling.store.async_load = AsyncMock(return_value=None)
    assert not await sibling._async_setup()
    assert sibling._static_prices_today is None
    restored = _dict_to_market_prices(saved["prices_today"])
    assert bool(restored.electricity.previous_hour) == bool(
        cached.electricity.previous_hour
    )
    assert bool(restored.gas.previous_hour) == bool(cached.gas.previous_hour)


@pytest.mark.parametrize("maintenance", [False, True])
async def test_previous_day_history_survives_refresh_failure(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    maintenance: bool,
) -> None:
    """Retain the historical interval during throttling and maintenance."""
    mock_frank_energie.is_authenticated = False
    entry = MockConfigEntry(
        domain=mock_config_entry.domain,
        data=dict(mock_config_entry.data),
        options={"resolution": "PT15M"},
    )
    coordinator = _price_coordinator_for_cache_test(mock_frank_energie, entry, None)
    today = date(2026, 7, 21)
    previous = _full_day_market_prices(today - timedelta(days=1), market_price=-0.2)
    incoming = _full_day_market_prices(today, market_price=0.0)
    tz = ZoneInfo(TIMEZONE_AMSTERDAM)
    midnight = datetime.combine(today, datetime.min.time(), tz).astimezone(UTC)
    freezer.move_to(midnight)
    coordinator._static_prices_today = previous
    coordinator.cached_prices = {
        DATA_ELECTRICITY: previous.electricity,
        DATA_GAS: previous.gas,
    }
    coordinator.cached_prices_tomorrow = incoming
    coordinator.promote_tomorrow_prices()
    coordinator.last_fetch_today = midnight - timedelta(hours=2)
    fetch = AsyncMock(side_effect=RateLimitException("prices", retry_after=120))
    coordinator._fetch_prices_with_fallback = fetch
    # The UTC maintenance window is 02:00 local in July.
    freezer.move_to(midnight + timedelta(minutes=120 if maintenance else 15))
    result = await coordinator._async_update_data()
    assert result[DATA_ELECTRICITY].all[0].market_price == pytest.approx(-0.2)
    assert coordinator.last_fetch_today == midnight - timedelta(hours=2)
    if maintenance:
        fetch.assert_not_awaited()
    else:
        fetch.assert_awaited_once()
        assert result[DATA_ELECTRICITY].previous_hour.market_price == pytest.approx(
            -0.2
        )


@pytest.mark.parametrize(
    "moment",
    [
        datetime(2026, 3, 29, 1, 15, tzinfo=UTC),
        datetime(2026, 10, 25, 0, 15, tzinfo=UTC),
        datetime(2026, 10, 25, 1, 15, tzinfo=UTC),
    ],
)
def test_history_merge_across_dst_hour_boundaries(
    freezer: FrozenDateTimeFactory, moment: datetime
) -> None:
    """Retain actual UTC intervals during skipped and repeated local hours."""
    freezer.move_to(moment)
    today = moment.astimezone(ZoneInfo(TIMEZONE_AMSTERDAM)).date()
    previous = _full_day_price_data(today - timedelta(days=1), "electricity", 60)
    incoming = _full_day_price_data(today, "electricity", 15)
    expected_start = moment.replace(minute=0) - timedelta(hours=1)
    expected_interval = next(
        price for price in incoming.all if price.date_from == expected_start
    )
    expected_interval.market_price = -0.2
    merged = FrankEnergieCoordinator._merge_price_history(previous, incoming, today)
    previous_hour = _previous_hour_price(merged)
    assert previous_hour is not None
    assert previous_hour.date_from == expected_start
    descriptions = {description.key: description for description in SENSOR_TYPES}
    assert descriptions["elec_previoushour_market"].value_fn(
        {DATA_ELECTRICITY: merged}
    ) == pytest.approx(-0.2)
    assert merged.previous_quarter_hour.date_from == moment - timedelta(minutes=15)
    assert len({price.date_from for price in merged.all}) == len(merged.all)


def test_history_only_cache_does_not_invalidate_tomorrow(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """An old historical resolution says nothing about today's query resolution."""
    mock_frank_energie.is_authenticated = False
    entry = MockConfigEntry(
        domain=mock_config_entry.domain,
        data=dict(mock_config_entry.data),
        options={"resolution": "PT60M"},
    )
    coordinator = _price_coordinator_for_cache_test(mock_frank_energie, entry, None)
    today = date(2026, 7, 21)
    freezer.move_to(datetime(2026, 7, 21, 12, tzinfo=UTC))
    coordinator._static_prices_today = _full_day_market_prices(
        today - timedelta(days=1), electricity_minutes=15
    )
    tomorrow = _full_day_market_prices(
        today + timedelta(days=1), electricity_minutes=60
    )
    coordinator.cached_prices_tomorrow = tomorrow
    coordinator.last_fetch_tomorrow = dt_util.utcnow()

    coordinator._invalidate_cache_on_resolution_change()

    assert coordinator.cached_prices_tomorrow is tomorrow
    assert coordinator.last_fetch_tomorrow == dt_util.utcnow()


async def _wait_for_price_refresh_barrier(
    entered: asyncio.Event,
    task: asyncio.Task[FrankEnergieData],
    timeout: float = 5,
) -> None:
    """Bound the barrier and surface a refresh that terminates prematurely."""
    barrier = asyncio.create_task(entered.wait())
    try:
        # The freezer can patch the pytest-asyncio loop's clock before the
        # real_asyncio hook sees it; use the actual monotonic clock here.
        with patch.object(
            asyncio.get_running_loop(), "time", freezegun_api.real_monotonic
        ):
            done, _ = await asyncio.wait(
                {task, barrier}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
        if task in done:
            await task
            raise AssertionError("Price refresh returned before reaching the barrier")
        assert barrier in done, "Price refresh did not reach the barrier"
    finally:
        if not barrier.done():
            barrier.cancel()
        await asyncio.gather(barrier, return_exceptions=True)


@pytest.mark.freeze_time(real_asyncio=True)
async def test_inflight_price_fetch_cannot_overwrite_midnight_promotion(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Discard a pre-midnight response that resumes after the promotion."""
    mock_frank_energie.is_authenticated = False
    entry = MockConfigEntry(
        domain=mock_config_entry.domain,
        data=dict(mock_config_entry.data),
        options={"resolution": "PT15M"},
    )
    coordinator = _price_coordinator_for_cache_test(mock_frank_energie, entry, None)
    today = date(2026, 7, 21)
    tz = ZoneInfo(TIMEZONE_AMSTERDAM)
    midnight = datetime.combine(today, datetime.min.time(), tz).astimezone(UTC)
    previous = _full_day_market_prices(today - timedelta(days=1), market_price=-0.1)
    promoted = _full_day_market_prices(today, market_price=0.1)
    late = _full_day_market_prices(today, market_price=0.9)
    coordinator._static_prices_today = previous
    coordinator.cached_prices = {
        DATA_ELECTRICITY: previous.electricity,
        DATA_GAS: previous.gas,
    }
    coordinator.cached_prices_tomorrow = promoted
    freezer.move_to(midnight - timedelta(minutes=1))
    entered = asyncio.Event()
    release = asyncio.Event()

    async def fetch(*args: object, **kwargs: object) -> MarketPrices:
        """Suspend the response while midnight promotion runs."""
        entered.set()
        await release.wait()
        return late

    coordinator._fetch_prices_with_fallback = AsyncMock(side_effect=fetch)
    task = asyncio.create_task(coordinator._async_update_data())
    try:
        await _wait_for_price_refresh_barrier(entered, task)
        freezer.move_to(midnight)
        coordinator.promote_tomorrow_prices()
        release.set()
        with patch.object(
            asyncio.get_running_loop(), "time", freezegun_api.real_monotonic
        ):
            async with asyncio.timeout(5):
                result = await task
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert result[DATA_ELECTRICITY].current.market_price == pytest.approx(0.1)
    assert result[DATA_ELECTRICITY].previous_hour.market_price == pytest.approx(-0.1)
    assert coordinator.last_fetch_tomorrow is None


@pytest.mark.parametrize(
    ("identity_fields", "restores_history"),
    [
        ({}, False),
        ({"site_reference": None}, False),
        ({"connection_id": None}, False),
        ({"site_reference": None, "connection_id": None}, True),
        ({"site_reference": "site-other", "connection_id": None}, False),
    ],
    ids=["legacy", "missing-connection", "missing-site", "public", "other-site"],
)
async def test_public_cache_requires_explicit_identity_fields(
    hass: HomeAssistant,
    mock_frank_energie: AsyncMock,
    freezer: FrozenDateTimeFactory,
    identity_fields: dict[str, str | None],
    restores_history: bool,
) -> None:
    """Reject unbound history; accept only explicit public null identities."""
    mock_frank_energie.is_authenticated = False
    entry = MockConfigEntry(domain="frank_energie", data={})
    coordinator = _price_coordinator_for_cache_test(mock_frank_energie, entry, None)
    day = date(2026, 7, 21)
    freezer.move_to(datetime(2026, 7, 20, 22, 15, tzinfo=UTC))
    cached = _full_day_market_prices(day - timedelta(days=1), market_price=-0.2)
    incoming = _full_day_market_prices(day, market_price=0.1)
    payload = {"prices_today": _market_prices_to_dict(cached)}
    payload.update(identity_fields)
    coordinator.store.async_load = AsyncMock(return_value=payload)
    assert await coordinator._async_setup() is restores_history
    coordinator._fetch_prices_with_fallback = AsyncMock(return_value=incoming)
    coordinator.data = await coordinator._async_update_data()
    coordinator.last_update_success = True
    coordinator._fetch_prices_with_fallback.assert_awaited_once()
    description = next(
        item for item in SENSOR_TYPES if item.key == "elec_previoushour_market"
    )
    sensor = FrankEnergieSensor(coordinator, description, entry)
    if not restores_history:
        assert sensor.native_value is None
    else:
        assert sensor.native_value == pytest.approx(-0.2)
    entry.add_to_hass(hass)
    platform = MockEntityPlatform(hass, domain="sensor", platform_name="frank_energie")
    platform.config_entry = entry
    await platform.async_add_entities([sensor])
    state = hass.states.get(sensor.entity_id)
    assert state is not None
    if not restores_history:
        assert state.state == "unavailable"
    else:
        assert float(state.state) == pytest.approx(-0.2)


@pytest.mark.parametrize(
    ("today_market", "tomorrow_market", "selected_market", "accepted"),
    [
        ("NL", "NL", "NL", True),
        ("NL", "NL", "BE", False),
        ("BE", "NL", "BE", False),
        ("NL", "BE", "NL", False),
        ("BE", "BE", "BE", True),
    ],
)
async def test_public_price_cache_requires_selected_market(
    mock_frank_energie: AsyncMock,
    freezer: FrozenDateTimeFactory,
    today_market: str,
    tomorrow_market: str,
    selected_market: str,
    accepted: bool,
) -> None:
    """Keep explicit public identities only when both cached markets match."""
    mock_frank_energie.is_authenticated = False
    freezer.move_to(datetime(2026, 7, 20, 22, 15, tzinfo=UTC))
    entry = MockConfigEntry(domain="frank_energie", data={})
    coordinator = _price_coordinator_for_cache_test(mock_frank_energie, entry, None)
    coordinator.country_code = selected_market
    today = _market_prices_to_dict(_full_day_market_prices(date(2026, 7, 21)))
    tomorrow = _market_prices_to_dict(_full_day_market_prices(date(2026, 7, 22)))
    today["energy_country"] = today_market
    tomorrow["energy_country"] = tomorrow_market
    coordinator.store.async_load = AsyncMock(
        return_value={
            "site_reference": None,
            "connection_id": None,
            "prices_today": today,
            "prices_tomorrow": tomorrow,
            "last_fetch_today": "2026-07-20T22:05:00+00:00",
        }
    )

    assert await coordinator._async_setup() is accepted
    assert (coordinator.data[DATA_ELECTRICITY] is not None) is accepted


async def test_stale_resolution_status_preserves_new_connection_change(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """An old status response cannot clear a new connection's pending change."""
    mock_frank_energie.is_authenticated = True
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, ["ELECTRICITY"]
    )
    coordinator._fetch_contract_price_resolution_state = (
        FrankEnergieCoordinator._fetch_contract_price_resolution_state.__get__(
            coordinator
        )
    )
    coordinator.settings_coordinator.data[DATA_USER] = SimpleNamespace(
        connections=[{"connectionId": "connection-a", "segment": "ELECTRICITY"}]
    )
    coordinator._price_request_identity()
    entered = asyncio.Event()
    release = asyncio.Event()
    stale_state = ContractPriceResolutionState(active_option="PT60M")
    current_state = ContractPriceResolutionState(active_option="PT15M")

    async def fetch_status(connection_id: str) -> ContractPriceResolutionState:
        """Hold the old connection's status until the new change is pending."""
        assert connection_id == "connection-a"
        entered.set()
        async with asyncio.timeout(5):
            await release.wait()
        return stale_state

    mock_frank_energie.contract_price_resolution_state = AsyncMock(
        side_effect=fetch_status
    )
    task = asyncio.create_task(coordinator._refresh_current_resolution_state())
    try:
        async with asyncio.timeout(5):
            await entered.wait()
        coordinator.settings_coordinator.data[DATA_USER] = SimpleNamespace(
            connections=[{"connectionId": "connection-b", "segment": "ELECTRICITY"}]
        )
        assert coordinator._price_request_identity()[1] == "connection-b"
        coordinator._api_resolution_state = current_state
        coordinator._static_contract_price_resolution_state = current_state
        coordinator._resolution_state_connection_id = "connection-b"
        coordinator.data[DATA_CONTRACT_PRICE_RESOLUTION_STATE] = current_state
        coordinator._resolution_change_pending = True
        release.set()
        async with asyncio.timeout(5):
            assert await task is None
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert coordinator._resolution_change_pending
    assert coordinator._api_resolution_state is current_state
    assert coordinator._static_contract_price_resolution_state is current_state
    assert coordinator.data[DATA_CONTRACT_PRICE_RESOLUTION_STATE] is current_state
    assert not coordinator._can_change_resolution()


async def test_current_resolution_status_preserves_queued_change(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A status poll cannot release the pending flag of a local mutation."""
    mock_frank_energie.is_authenticated = True
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, ["ELECTRICITY"]
    )
    coordinator._fetch_contract_price_resolution_state = (
        FrankEnergieCoordinator._fetch_contract_price_resolution_state.__get__(
            coordinator
        )
    )
    coordinator.settings_coordinator.data[DATA_USER] = SimpleNamespace(
        connections=[{"connectionId": "connection-b", "segment": "ELECTRICITY"}]
    )
    identity = coordinator._price_request_identity()
    coordinator._resolution_mutation = (identity, object())
    coordinator._resolution_change_pending = True
    state = ContractPriceResolutionState(active_option="PT15M")
    mock_frank_energie.contract_price_resolution_state = AsyncMock(return_value=state)

    assert (
        await coordinator._fetch_contract_price_resolution_state("connection-b")
        is state
    )
    assert coordinator._resolution_change_pending
    assert not coordinator._can_change_resolution()


async def test_promotion_keeps_current_electricity_with_future_only_incoming(
    hass: HomeAssistant,
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Preserve current electricity and merge later incoming electricity."""
    mock_frank_energie.is_authenticated = False
    day = date(2026, 7, 21)
    freezer.move_to(datetime(2026, 7, 20, 22, tzinfo=UTC))
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    cached = _full_day_market_prices(day, market_price=0.1)
    future = _full_day_market_prices(day + timedelta(days=1), market_price=0.2)
    incoming = replace(future, gas=_full_day_market_prices(day).gas)
    overlapping = copy(future.electricity.all[0])
    overlapping.market_price = 0.4
    cached.electricity.price_data.append(overlapping)
    original = tuple(cached.electricity.all)
    coordinator._static_prices_today = cached
    coordinator.cached_prices = {
        DATA_ELECTRICITY: cached.electricity,
        DATA_GAS: cached.gas,
    }
    coordinator.cached_prices_tomorrow = incoming
    coordinator.last_fetch_tomorrow = dt_util.utcnow() - timedelta(hours=2)
    coordinator.promote_tomorrow_prices()
    assert coordinator.data[DATA_ELECTRICITY].all == [
        *original[:-1],
        *future.electricity.all,
    ]
    assert next(
        price
        for price in coordinator.data[DATA_ELECTRICITY].all
        if price.date_from == future.electricity.all[0].date_from
    ).market_price == pytest.approx(0.2)
    assert coordinator.data[DATA_ELECTRICITY].current.market_price == pytest.approx(0.1)
    assert coordinator.data[DATA_GAS].current is not None
    assert coordinator.cached_prices_tomorrow is None
    assert coordinator.last_fetch_tomorrow is None
    assert tuple(cached.electricity.all) == original
    coordinator.last_update_success = True
    description = next(item for item in SENSOR_TYPES if item.key == "elec_markup")
    sensor = FrankEnergieSensor(coordinator, description, mock_config_entry)
    mock_config_entry.add_to_hass(hass)
    platform = MockEntityPlatform(hass, domain="sensor", platform_name="frank_energie")
    platform.config_entry = mock_config_entry
    await platform.async_add_entities([sensor])
    state = hass.states.get(sensor.entity_id)
    assert state is not None
    assert float(state.state) == pytest.approx(cached.electricity.current.total)


def test_tomorrow_prices_from_other_market_never_replace_today(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Reject a mismatched tomorrow feed at cache and promotion boundaries."""
    mock_frank_energie.is_authenticated = False
    day = date(2026, 7, 21)
    midnight = datetime(2026, 7, 20, 22, tzinfo=UTC)
    freezer.move_to(midnight - timedelta(hours=2))
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    previous = _full_day_market_prices(day - timedelta(days=1))
    different_market = replace(_full_day_market_prices(day), energy_country="BE")
    coordinator._static_prices_today = previous
    coordinator.cached_prices = {
        DATA_ELECTRICITY: previous.electricity,
        DATA_GAS: previous.gas,
    }

    coordinator._cache_tomorrow_prices(different_market, day, dt_util.utcnow())
    assert coordinator.cached_prices_tomorrow is None
    assert coordinator.last_fetch_tomorrow is None

    # A restored, incompatible cache also cannot bypass the cache-write guard.
    coordinator.cached_prices_tomorrow = different_market
    freezer.move_to(midnight)
    coordinator.promote_tomorrow_prices()
    assert coordinator.cached_prices[DATA_ELECTRICITY] is previous.electricity
    assert coordinator.cached_prices[DATA_GAS] is previous.gas
    assert coordinator.data[DATA_ELECTRICITY] is None
    assert coordinator.data[DATA_GAS] is None
    assert coordinator.cached_prices_tomorrow is None
    assert coordinator.last_fetch_tomorrow is None


async def test_restored_tomorrow_market_mismatch_forces_refetch(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """An incompatible complete disk cache cannot suppress the next fetch."""
    mock_frank_energie.is_authenticated = False
    today = date(2026, 7, 20)
    tomorrow = today + timedelta(days=1)
    now_utc = datetime(2026, 7, 20, 12, 15, tzinfo=UTC)
    freezer.move_to(now_utc)
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    coordinator._static_prices_today = _full_day_market_prices(today)
    coordinator.last_fetch_today = now_utc
    coordinator.cached_prices_tomorrow = replace(
        _tomorrow_prices_for_gas_window(tomorrow), energy_country="BE"
    )
    coordinator.last_fetch_tomorrow = now_utc
    assert not coordinator._is_cache_fresh(now_utc)

    compatible = _tomorrow_prices_for_gas_window(tomorrow)
    coordinator._fetch_tomorrow_data = AsyncMock(return_value=compatible)
    fetched = await coordinator._refresh_tomorrow_cache(today, tomorrow, now_utc)
    coordinator._fetch_tomorrow_data.assert_awaited_once_with(tomorrow)
    assert fetched is not None
    assert fetched.energy_country == "NL"
    assert fetched.electricity.all == compatible.electricity.all
    assert coordinator.last_fetch_tomorrow == now_utc
    assert coordinator._is_cache_fresh(now_utc)


async def test_price_coordinator_rejects_unsupported_resolution_before_status_fetch(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
) -> None:
    """An authenticated direct call cannot query or select an unsupported interval."""
    mock_frank_energie.is_authenticated = True
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, ["ELECTRICITY"]
    )
    coordinator._connection_id = "connection-a"
    coordinator._refresh_current_resolution_state = AsyncMock()
    with pytest.raises(ValueError, match="choose PT15M or PT60M"):
        await coordinator.async_set_resolution("PT30M")
    coordinator._refresh_current_resolution_state.assert_not_awaited()


@pytest.mark.parametrize("series", [None, PriceData([], energy_type="electricity")])
def test_electricity_period_count_distinguishes_absent_and_empty(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    series: PriceData | None,
) -> None:
    """Missing series is unavailable, unlike an explicitly empty series."""
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    coordinator.data = {DATA_ELECTRICITY: series}
    coordinator.last_update_success = True
    description = next(item for item in SENSOR_TYPES if item.key == "elec_hourcount")
    sensor = FrankEnergieSensor(coordinator, description, mock_config_entry)
    assert sensor.native_value == (None if series is None else 0)
    assert sensor.available is (series is not None)


@pytest.mark.parametrize("auth_error", [True, False])
async def test_midnight_fetch_preserves_typed_failure(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    auth_error: bool,
) -> None:
    """Do not replace authentication or throttling with generic rollover failure."""
    mock_frank_energie.is_authenticated = False
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    midnight = datetime(2026, 7, 20, 22, tzinfo=UTC)
    freezer.move_to(midnight - timedelta(minutes=1))

    async def fetch(*args: object, **kwargs: object) -> MarketPrices:
        """Simulate a provider error arriving on the next local day."""
        freezer.move_to(midnight)
        if auth_error:
            raise RequestException("user-error: authentication required")
        raise RateLimitException("prices", retry_after=120)

    coordinator._fetch_prices_with_fallback = AsyncMock(side_effect=fetch)
    if auth_error:
        with pytest.raises(ConfigEntryAuthFailed):
            await coordinator._async_update_data()
    else:
        with pytest.raises(UpdateFailed) as failure:
            await coordinator._async_update_data()
        assert failure.value.retry_after >= 120


async def test_midnight_recovery_rejects_published_old_resolution(
    mock_frank_energie: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Never return an hourly snapshot after switching to quarter hours."""
    mock_frank_energie.is_authenticated = False
    entry = MockConfigEntry(
        domain="frank_energie", data={}, options={"resolution": "PT15M"}
    )
    coordinator = _price_coordinator_for_cache_test(mock_frank_energie, entry, None)
    midnight = datetime(2026, 7, 20, 22, tzinfo=UTC)
    freezer.move_to(midnight - timedelta(minutes=1))
    old_resolution = _full_day_market_prices(date(2026, 7, 21), electricity_minutes=60)
    coordinator.data = {
        DATA_ELECTRICITY: old_resolution.electricity,
        DATA_GAS: old_resolution.gas,
    }
    coordinator._static_prices_today = old_resolution
    coordinator._clear_incompatible_resolution_prices()
    assert coordinator.cached_prices_tomorrow is None
    assert coordinator.data[DATA_ELECTRICITY] is old_resolution.electricity

    async def fetch(*args: object, **kwargs: object) -> MarketPrices:
        """Return the new resolution after Amsterdam midnight has passed."""
        freezer.move_to(midnight)
        return _full_day_market_prices(date(2026, 7, 21))

    coordinator._fetch_prices_with_fallback = AsyncMock(side_effect=fetch)
    with pytest.raises(UpdateFailed, match="crossed local midnight"):
        await coordinator._async_update_data()
    assert coordinator._published_prices_active() is False


async def test_midnight_during_store_does_not_return_inactive_snapshot(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Validate published data rather than a newer internal price cache."""
    mock_frank_energie.is_authenticated = False
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, None
    )
    day = date(2026, 7, 21)
    midnight = datetime(2026, 7, 20, 22, tzinfo=UTC)
    freezer.move_to(midnight - timedelta(minutes=1))
    yesterday = _full_day_market_prices(day - timedelta(days=1))
    incoming = _full_day_market_prices(day)
    coordinator.data = {
        DATA_ELECTRICITY: yesterday.electricity,
        DATA_GAS: yesterday.gas,
    }
    coordinator._fetch_prices_with_fallback = AsyncMock(return_value=incoming)

    async def save(payload: dict[str, object]) -> None:
        """Advance the clock across midnight during persistence."""
        freezer.move_to(midnight)

    coordinator.store.async_save = AsyncMock(side_effect=save)
    with pytest.raises(UpdateFailed, match="crossed local midnight"):
        await coordinator._async_update_data()


@pytest.mark.parametrize("switch_during_save", [False, True])
@pytest.mark.parametrize("change_connection", [False, True])
async def test_price_refresh_rejects_identity_change(
    hass: HomeAssistant,
    mock_frank_energie: AsyncMock,
    freezer: FrozenDateTimeFactory,
    switch_during_save: bool,
    change_connection: bool,
) -> None:
    """Reject old site or connection results across fetch and persistence awaits."""
    mock_frank_energie.is_authenticated = True
    entry = MockConfigEntry(domain="frank_energie", data={"site_reference": "site-a"})
    entry.add_to_hass(hass)
    contracts = ["ELECTRICITY"] if change_connection else ["GAS"]
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, entry, contracts
    )
    if change_connection:
        coordinator._connection_id = "connection-a"
    day = date(2026, 7, 21)
    freezer.move_to(datetime(2026, 7, 20, 22, 15, tzinfo=UTC))
    incoming = _full_day_market_prices(
        day, electricity=change_connection, gas=not change_connection
    )

    def switch_identity() -> None:
        """Change the configured site or authoritative electricity connection."""
        if change_connection:
            coordinator.settings_coordinator.data[DATA_USER] = SimpleNamespace(
                connections=[{"connectionId": "connection-b", "segment": "ELECTRICITY"}]
            )
        else:
            hass.config_entries.async_update_entry(
                entry, data={"site_reference": "site-b"}
            )

    async def fetch(*args: object, **kwargs: object) -> MarketPrices:
        """Return the old response after a possible identity switch."""
        if not switch_during_save:
            switch_identity()
        return incoming

    async def save(payload: dict[str, object]) -> None:
        """Confirm persistence is bound to the original identity before switching."""
        assert payload["site_reference"] == "site-a"
        assert payload["connection_id"] == (
            "connection-a" if change_connection else None
        )
        switch_identity()

    coordinator._fetch_prices_with_fallback = AsyncMock(side_effect=fetch)
    coordinator.store.async_save = AsyncMock(side_effect=save)
    with pytest.raises(UpdateFailed, match="superseded by a site or connection"):
        await coordinator._async_update_data()
    assert coordinator._static_prices_today is None
    assert coordinator.cached_prices is None
    if not switch_during_save:
        coordinator.store.async_save.assert_not_awaited()


async def test_startup_rechecks_freshness_after_resolution_await(
    mock_frank_energie: AsyncMock,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A previously fresh cache cannot suppress startup after local midnight."""
    mock_frank_energie.is_authenticated = True
    coordinator = _price_coordinator_for_cache_test(
        mock_frank_energie, mock_config_entry, ["ELECTRICITY"]
    )
    coordinator._connection_id = "connection-a"
    midnight = datetime(2026, 7, 20, 22, tzinfo=UTC)
    freezer.move_to(midnight - timedelta(minutes=1))
    yesterday = _full_day_market_prices(date(2026, 7, 20))
    coordinator._static_prices_today = yesterday
    coordinator.last_fetch_today = midnight - timedelta(hours=2)
    coordinator.cached_prices_tomorrow = _tomorrow_prices_for_gas_window(
        date(2026, 7, 21)
    )
    coordinator.last_fetch_tomorrow = midnight - timedelta(hours=2)
    coordinator._async_setup = AsyncMock(return_value=True)
    coordinator._is_cache_resolution_valid = MagicMock(return_value=True)

    async def verify_resolution() -> None:
        """Resume the status request on the new Amsterdam calendar day."""
        freezer.move_to(midnight)

    coordinator._refresh_current_resolution_state = AsyncMock(
        side_effect=verify_resolution
    )
    with patch.object(
        FrankEnergieCoordinator,
        "async_config_entry_first_refresh",
        new_callable=AsyncMock,
    ) as refresh:
        await coordinator.async_config_entry_first_refresh()
    coordinator._refresh_current_resolution_state.assert_awaited_once()
    refresh.assert_awaited_once()


@pytest.mark.parametrize("outcome", ["return", "error", "timeout"])
async def test_price_refresh_barrier_reports_early_completion_or_timeout(
    outcome: str,
) -> None:
    """Exercise barrier failures using an unfrozen monotonic event-loop clock."""
    entered = asyncio.Event()
    release = asyncio.Event()

    async def refresh() -> FrankEnergieData:
        """Finish early, fail early, or wait without reaching the barrier."""
        if outcome == "error":
            raise RuntimeError("Refresh failed")
        if outcome == "timeout":
            await release.wait()
        return {}

    task = asyncio.create_task(refresh())
    try:
        if outcome == "error":
            with pytest.raises(RuntimeError, match="Refresh failed"):
                await _wait_for_price_refresh_barrier(entered, task, 0.1)
        else:
            with pytest.raises(AssertionError, match="barrier"):
                await _wait_for_price_refresh_barrier(entered, task, 0.1)
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
