"""Coordinator implementation for Frank Energie integration.
Fetching the latest data from Frank Energie and updating the states."""

# coordinator.py
# version 2026.10.23

import asyncio
import copy
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from decimal import Decimal
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Final, TypedDict, cast
from zoneinfo import ZoneInfo

from aiohttp import ClientError
from homeassistant.components.persistent_notification import async_create
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers import device_registry as dr
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import (
    UpdateFailed,
)
from homeassistant.util import dt as dt_util
from python_frank_energie import FrankEnergie
from python_frank_energie.domain import SmartBatteryStatus
from python_frank_energie.exceptions import (
    AuthException,
    AuthRequiredException,
    FrankEnergieException,
    NetworkError,
    NoMarketPricesAvailableException,
    RequestException,
    RateLimitException,
    RefreshTokenInvalidException,
)
from python_frank_energie.models import (
    ContractPriceResolutionState,
    DeliverySite,
    EnodeChargers,
    EnodeVehicle,
    EnodeVehicles,
    Invoices,
    MarketPrices,
    MonthInsights,
    MonthSummary,
    PeriodUsageAndCosts,
    Price,
    PriceData,
    Resolution,
    SmartBatteries,
    SmartBattery,
    SmartBatteryDetails,
    SmartBatterySessions,
    SmartBatterySummary,
    SmartPvSystems,
    SmartPvSystemSummary,
    User,
    UserSites,
    UserSmartFeedInStatus,
)

from . import helpers
from .battery_daily import BatteryDailyCoordinator
from .battery_results import BatteryPeriod, amsterdam_today, current_battery_ids
from .insight_period import default_insight_period, validate_insight_period
from .const import (
    CONF_INTERVAL_BATTERIES,
    CONF_INTERVAL_BATTERY_SESSIONS,
    CONF_INTERVAL_CHARGERS,
    CONF_INTERVAL_PV,
    CONF_INTERVAL_SETTINGS,
    CONF_INTERVAL_STATISTICS,
    CONF_INTERVAL_VEHICLES,
    CONF_INSIGHT_PERIOD,
    COUNTRY_USES_SIMPLE_MARKET_PRICES,
    DATA_BATTERIES,
    DATA_BATTERY_DETAILS,
    DATA_BATTERY_SESSIONS,
    DATA_BATTERY_SETTINGS,
    DATA_BATTERY_SETTINGS_FETCHED_AT,
    DATA_BATTERY_STATUS_HISTORY,
    DATA_BATTERY_STEERING_STATES,
    DATA_CONTRACT_PRICE_RESOLUTION_STATE,
    DATA_DELIVERY_SITE,
    DATA_ELECTRICITY,
    DATA_ENODE_CHARGERS,
    DATA_ENODE_VEHICLES,
    DATA_GAS,
    DATA_INVOICES,
    DATA_MONTH_INSIGHTS,
    DATA_MONTH_INSIGHTS_FETCHED_AT,
    DATA_MONTH_INSIGHTS_PERIOD,
    DATA_MONTH_INSIGHTS_RETAINED,
    DATA_MONTH_SUMMARY,
    DATA_MONTH_SUMMARY_FETCHED_AT,
    DATA_PV_SUMMARY,
    DATA_PV_SYSTEMS,
    DATA_REFRESH_TOKEN_EXPIRES_AT,
    DATA_TOKEN_EXPIRES_AT,
    DATA_USAGE,
    DATA_INSIGHT_USAGE,
    DATA_INSIGHT_PERIOD,
    DATA_USER,
    DATA_USER_SITES,
    DATA_USER_SMART_FEED_IN,
    DATA_USER_SMART_FEED_IN_FETCHED,
    DATA_USER_SMART_TRADING,
    DEFAULT_INTERVAL_BATTERIES,
    DEFAULT_INTERVAL_BATTERY_SESSIONS,
    DEFAULT_INTERVAL_CHARGERS,
    DEFAULT_INTERVAL_PRICES,
    DEFAULT_INTERVAL_PV,
    DEFAULT_INTERVAL_SETTINGS,
    DEFAULT_INTERVAL_STATISTICS,
    DEFAULT_INTERVAL_VEHICLES,
    DEFAULT_RESOLUTION,
    EVENT_FRANK_ENERGIE,
    SUPPORTED_COUNTRIES,
    SUPPORTED_RESOLUTIONS,
    TIMEZONE_AMSTERDAM,
    TOMORROW_PUBLICATION_HOUR_LOCAL,
)
from .device_inventory import async_identify_inventory_device, validated_inventory_ids
from .helpers import (
    api_maintenance_active,
    known_site_contracts,
    price_cache_store,
)
from .api_coordinator import AuthenticationRestored, FrankEnergieApiCoordinator
from .rate_limit import AuthenticationUnavailable, rate_limit_update_failed
from .mutation_queue import MutationQueue
from .repairs import async_process_device_inventory
from .smart_trading import SiteTrading
from .usage_history import InsightYear

_LOGGER = logging.getLogger(__name__)

# Battery options and change windows change rarely; refetch them at most this often.
BATTERY_SETTINGS_REFRESH_INTERVAL: Final[timedelta] = timedelta(minutes=30)
# Retry ambiguous empty responses and transient failures without discarding cache.
BATTERY_SETTINGS_FAILURE_RETRY_INTERVAL: Final[timedelta] = timedelta(minutes=15)
_DEFAULT_ENTRY_TITLE: Final[str] = "no title"


def _amsterdam_date(moment: datetime) -> date:
    """Return the Amsterdam-local calendar date of a timestamp.

    ``last_fetch_today`` / ``last_fetch_tomorrow`` are stored as UTC instants,
    but every freshness check compares them against ``today`` / ``tomorrow``,
    which are Amsterdam-local dates. ``moment.date()`` on the raw UTC value is
    a day behind for the ~1-2h after local midnight (Amsterdam is always ahead
    of UTC), which would wrongly treat a just-completed fetch as stale.
    """
    return moment.astimezone(ZoneInfo(TIMEZONE_AMSTERDAM)).date()


def _price_to_dict(price: Price) -> dict[str, Any]:
    """Convert Price to dict."""
    return {
        "from": price.date_from.isoformat() if price.date_from else None,
        "till": price.date_till.isoformat() if price.date_till else None,
        "marketPrice": price.market_price,
        "marketPriceTax": price.market_price_tax,
        "sourcingMarkupPrice": price.sourcing_markup_price,
        "energyTaxPrice": price.energy_tax_price,
        "perUnit": price.per_unit,
    }


def _market_prices_to_dict(market_prices: MarketPrices) -> dict[str, Any]:
    """Convert MarketPrices to serializable dict."""
    return {
        "electricity": [_price_to_dict(p) for p in market_prices.electricity.all]
        if market_prices.electricity
        else [],
        "gas": [_price_to_dict(p) for p in market_prices.gas.all]
        if market_prices.gas
        else [],
        "energy_country": market_prices.energy_country,
        "energy_type": market_prices.energy_type,
        "electricity_resolution_minutes": (
            market_prices.electricity.resolution_minutes
            if market_prices.electricity
            else None
        ),
        "gas_resolution_minutes": (
            market_prices.gas.resolution_minutes if market_prices.gas else None
        ),
    }


def _dict_to_market_prices(data: dict[str, Any]) -> MarketPrices:
    """Reconstruct MarketPrices from serialized dict."""
    elec_prices = data.get("electricity", [])
    gas_prices = data.get("gas", [])
    country = data.get("energy_country", "NL")
    energy_type = data.get("energy_type")

    if elec_prices and data.get("electricity_resolution_minutes") is None:
        _LOGGER.debug(
            "Cached electricity prices have no persisted resolution_minutes "
            "(older cache format); relying on PriceData to derive it from "
            "entry spacing"
        )
    if gas_prices and data.get("gas_resolution_minutes") is None:
        _LOGGER.debug(
            "Cached gas prices have no persisted resolution_minutes "
            "(older cache format); relying on PriceData to derive it from "
            "entry spacing"
        )

    electricity = PriceData(
        prices=elec_prices,
        energy_type="electricity",
        resolution_minutes=data.get("electricity_resolution_minutes") or 60,
    )
    gas = PriceData(
        prices=gas_prices,
        energy_type="gas",
        resolution_minutes=data.get("gas_resolution_minutes") or 60,
    )

    return MarketPrices(
        electricity=electricity,
        gas=gas,
        energy_country=country,
        energy_type=energy_type,
    )


def _price_counts(market_prices: MarketPrices | None) -> tuple[int, int]:
    """Return (electricity_count, gas_count) for a MarketPrices.

    Explicit attribute access rather than getattr(..., energy_type) so a
    typo'd energy type can't silently resolve to 0 instead of failing —
    there's no string parameter here to misuse. Centralized so any future
    logging that needs these counts reuses this instead of duplicating the
    electricity/gas lookup at each call site.
    """
    if market_prices is None:
        return 0, 0
    electricity_count = (
        len(market_prices.electricity.all) if market_prices.electricity else 0
    )
    gas_count = len(market_prices.gas.all) if market_prices.gas else 0
    return electricity_count, gas_count


def _resolution_state_to_dict(state: ContractPriceResolutionState) -> dict[str, Any]:
    """Convert ContractPriceResolutionState to serializable dict."""
    return {
        "activeOption": state.active_option,
        "availableOptions": state.available_options,
        "changeRequestEffectiveDate": (
            state.change_request_effective_date.isoformat()
            if isinstance(state.change_request_effective_date, (date, datetime))
            else state.change_request_effective_date
        ),
        "isChangeRequestPossible": state.is_change_request_possible,
        "upcomingChange": (
            state.upcoming_change.isoformat()
            if isinstance(state.upcoming_change, (date, datetime))
            else state.upcoming_change
        ),
        "upcomingChangeEffectiveDate": (
            state.upcoming_change_effective_date.isoformat()
            if isinstance(state.upcoming_change_effective_date, (date, datetime))
            else state.upcoming_change_effective_date
        ),
    }


def _dict_to_resolution_state(data: dict[str, Any]) -> ContractPriceResolutionState:
    """Reconstruct ContractPriceResolutionState from dict."""
    state = ContractPriceResolutionState.from_dict(data)
    if isinstance(state.upcoming_change, str):
        parsed = dt_util.parse_datetime(state.upcoming_change)
        if parsed:
            state.upcoming_change = parsed
    return state


def _extract_electricity_connection_id(user_data: Any) -> str | None:
    """Extract the ELECTRICITY connection ID from user data."""
    if not user_data or not getattr(user_data, "connections", None):
        return None

    for connection in user_data.connections:
        if isinstance(connection, dict):
            cid = connection.get("connectionId")
            segment = connection.get("segment")
        else:
            cid = getattr(connection, "connectionId", None)
            segment = getattr(connection, "segment", None)

        if cid and segment == "ELECTRICITY":
            return str(cid)

    _LOGGER.debug(
        "No ELECTRICITY segment connection found in user data. "
        "Resolution changes are only supported for electricity."
    )
    return None


ERROR_NO_MARKET_PRICES: Final[str] = "No marketprices found"


def _is_no_market_prices_error(ex: Exception) -> bool:
    """Check if the exception represents a 'No market prices available' error."""
    if isinstance(ex, NoMarketPricesAvailableException):
        return True
    return isinstance(ex, RequestException) and ERROR_NO_MARKET_PRICES in str(ex)


def _whole_seconds(age: timedelta) -> timedelta:
    """Round an age to whole seconds so it reads cleanly in a log line."""
    return timedelta(seconds=round(age.total_seconds()))


@dataclass(frozen=True, slots=True)
class ReportedBatteryStatus:
    """The last status the API reported for a battery, and when it was received."""

    status: SmartBatteryStatus
    """The reported status."""

    seen_at: datetime
    """When Home Assistant received it. This is not an upstream timestamp."""


@dataclass(slots=True)
class _BatterySteering:
    """Track the accepted plan, provider ordering and last known report separately."""

    current: SmartBatteryStatus = SmartBatteryStatus.UNKNOWN
    latest_summary_at: datetime | None = None
    """Latest accepted provider timestamp, including summaries with unknown plans."""

    reported: ReportedBatteryStatus | None = None

    def observe(
        self, summary: SmartBatterySummary, received_at: datetime, position: int
    ) -> None:
        """Accept newer summaries and untimestamped observations in receipt order."""
        updated_at = summary.last_update
        if updated_at is not None:
            if (
                self.latest_summary_at is not None
                and updated_at <= self.latest_summary_at
            ):
                return
            self.latest_summary_at = updated_at

        status = summary.last_known_status
        if status != SmartBatteryStatus.UNKNOWN:
            if self.current == SmartBatteryStatus.UNKNOWN and self.reported is not None:
                _LOGGER.debug(
                    "Battery %d: status reported again, the previous one was seen %s ago",
                    position,
                    _whole_seconds(received_at - self.reported.seen_at),
                )
            self.reported = ReportedBatteryStatus(status, received_at)
        self.current = status


def _typed_battery_inventory(inventory: object) -> SmartBatteries | None:
    """Reject malformed SDK records before fetching details or changing history."""
    if not isinstance(inventory, SmartBatteries) or not isinstance(
        inventory.batteries, list
    ):
        return None
    for battery in inventory.batteries:
        if not isinstance(battery, SmartBattery) or not isinstance(battery.id, str):
            return None
        if battery.summary is not None and not isinstance(
            battery.summary, SmartBatterySummary
        ):
            return None
    return inventory


class FrankEnergieData(TypedDict):
    """Represents data fetched from Frank Energie API."""

    electricity: PriceData | None
    """Electricity price data."""

    gas: PriceData | None
    """Gas price data."""

    month_insights: MonthInsights | None
    """Verified MonthInsights for the Amsterdam-local calendar month."""

    month_insights_period: str | None
    """Verified year-month for the selected site."""

    month_insights_fetched_at: datetime | None
    """Original, timezone-aware UTC fetch time for retained insights."""

    month_insights_retained: bool
    """Whether the latest read reused a previous same-site, same-month result."""

    month_summary: MonthSummary | None
    """Optional summary data for the month."""

    month_summary_fetched_at: datetime | None
    """Time of the last successful, non-null MonthSummary retrieval (UTC)."""

    invoices: Invoices | None
    """Optional invoices data."""

    usage: PeriodUsageAndCosts | None
    """Unmodified provider usage for the previous day and Recorder history."""

    insight_usage: PeriodUsageAndCosts | None
    """Provider totals for the selected Insight reporting period."""

    insight_period: str | None
    """ISO reporting period represented by insight_usage."""

    user: User | None
    """Optional user data."""

    user_sites: UserSites | None
    """Optional user sites."""

    delivery_site: DeliverySite | None
    """Delivery site matching the config entry's site reference."""

    enode_chargers: dict[str, EnodeChargers] | None
    """Optional Enode chargers data."""

    enode_vehicles: EnodeVehicles | None
    """Optional Enode vehicles data."""

    batteries: SmartBatteries | None
    """Optional smart batteries data."""

    battery_details: list[SmartBatteryDetails]
    """Optional smart battery details data."""

    battery_sessions: list[SmartBatterySessions]
    """Optional smart battery sessions data."""

    smart_battery_settings: dict[str, object]
    """Per-battery adjustable settings and options, keyed by battery ID."""

    smart_battery_settings_fetched_at: dict[str, datetime]
    """Successful settings fetch times for unambiguous batteries in this poll."""

    smart_battery_steering_states: dict[str, SmartBatteryStatus]
    """Accepted plans for live, unambiguous battery summaries in this poll."""

    smart_battery_status_history: dict[str, ReportedBatteryStatus]
    """Last reported status of each battery whose current status is missing."""

    smart_pv_systems: SmartPvSystems | None
    """Optional smart PV systems data."""

    smart_pv_summary: dict[str, SmartPvSystemSummary] | None
    """Optional smart PV system summary data."""

    user_smart_feed_in: UserSmartFeedInStatus | None
    """Optional user smart feed-in status."""

    user_smart_feed_in_fetched: bool
    """Whether the user smart feed-in API request succeeded, including a null response."""

    user_smart_trading: SiteTrading | None
    """Site result, including failed reads. None denotes the account-only SDK."""

    contract_price_resolution_state: ContractPriceResolutionState | None
    """Optional contract price resolution state."""


@dataclass(frozen=True)
class PricesTodayCache:
    prices_today: MarketPrices | None
    data_invoices: Invoices | None
    data_user: User | None
    user_sites: UserSites | None
    data_period_usage: PeriodUsageAndCosts | None
    data_enode_chargers: dict[str, EnodeChargers] | None
    data_smart_batteries: SmartBatteries | None
    data_smart_battery_details: list[SmartBatteryDetails]
    data_smart_battery_sessions: list[SmartBatterySessions]
    data_enode_vehicles: EnodeVehicles | None
    data_pv_systems: SmartPvSystems | None
    data_pv_summary: dict[str, SmartPvSystemSummary] | None
    data_user_smart_feed_in: UserSmartFeedInStatus | None
    data_contract_price_resolution_state: ContractPriceResolutionState | None
    data_month_summary: MonthSummary | None = None


def _empty_data() -> FrankEnergieData:
    """Create an empty Frank Energie data structure."""

    return {  # type: ignore[typeddict-unknown-key]
        DATA_ELECTRICITY: None,
        DATA_GAS: None,
        DATA_MONTH_INSIGHTS: None,
        DATA_MONTH_INSIGHTS_PERIOD: None,
        DATA_MONTH_INSIGHTS_FETCHED_AT: None,
        DATA_MONTH_INSIGHTS_RETAINED: False,
        DATA_MONTH_SUMMARY: None,
        DATA_MONTH_SUMMARY_FETCHED_AT: None,
        DATA_INVOICES: None,
        DATA_USAGE: None,
        DATA_INSIGHT_USAGE: None,
        DATA_INSIGHT_PERIOD: None,
        DATA_USER: None,
        DATA_USER_SITES: None,
        DATA_DELIVERY_SITE: None,
        DATA_ENODE_CHARGERS: None,
        DATA_BATTERIES: None,
        DATA_BATTERY_DETAILS: [],
        DATA_BATTERY_SESSIONS: [],
        DATA_BATTERY_SETTINGS: {},
        DATA_BATTERY_SETTINGS_FETCHED_AT: {},
        DATA_BATTERY_STATUS_HISTORY: {},
        DATA_BATTERY_STEERING_STATES: {},
        DATA_ENODE_VEHICLES: None,
        DATA_PV_SYSTEMS: None,
        DATA_PV_SUMMARY: None,
        DATA_USER_SMART_FEED_IN: None,
        DATA_USER_SMART_FEED_IN_FETCHED: False,
        DATA_USER_SMART_TRADING: None,
        DATA_CONTRACT_PRICE_RESOLUTION_STATE: None,
        DATA_REFRESH_TOKEN_EXPIRES_AT: None,
        DATA_TOKEN_EXPIRES_AT: None,
    }


class _PriceRefreshSuperseded(Exception):
    """A price refresh was superseded by an Amsterdam-local day transition."""


class _PriceIdentitySuperseded(Exception):
    """A price refresh belongs to a superseded site or connection."""


class FrankEnergieCoordinator(FrankEnergieApiCoordinator[FrankEnergieData]):
    """Get the latest data and update the states."""

    # Define the hour at which to fetch tomorrow's prices in UTC
    # This is set to 12 UTC, which corresponds to 14:00 UTC+2
    # If you want to change it to 13:00 UTC, uncomment the line
    # FETCH_TOMORROW_HOUR_UTC = 13  # 13:00 UTC
    # This means that if the current time is after 12:00 UTC, the coordinator will fetch tomorrow's prices
    # at 12:00 UTC,
    # which corresponds to 14:00 in UTC+2 timezone (e.g., Central European Summer Time).
    FETCH_TOMORROW_HOUR_UTC: Final[int] = 11
    PRICE_RELEASE_START_UTC: Final[time] = time(11, 0)
    PRICE_RELEASE_END_UTC: Final[time] = time(13, 0)

    def __init__(
        self, hass: HomeAssistant, config_entry: ConfigEntry, api: FrankEnergie
    ) -> None:
        """Initialize the data object."""
        super().__init__(
            hass,
            _LOGGER,
            name="Frank Energie coordinator",
            api=api,
            update_interval=None,
            config_entry=config_entry,
        )
        self._mutation_queue = MutationQueue()
        self._today_prices_logged: bool = False
        self._tomorrow_prices_logged: bool = False
        self._cache: dict[str, object] = {}  # <--- hier cache je prijzen
        # self.site_reference = config_entry.data.get("site_reference", None)
        self._site_reference: str | None = config_entry.data.get("site_reference")
        self.country_code: str | None = (
            self.hass.config.country
        )  # replaced by hass_country_code
        self._country_code: str | None = self.hass.config.country
        self.hass_country_code: str | None = self.hass.config.country
        self._user_country: str | None = self.country_code
        self._connection_id: str | None = (
            None  # cache voor contractPriceResolutionState
        )
        self._api_resolution_state: ContractPriceResolutionState | None = None
        self._resolution_change_pending: bool = False
        self._resolution_mutation: (
            tuple[tuple[str | None, str | None], object] | None
        ) = None
        self.enode_chargers: EnodeChargers | None = None
        self.data: FrankEnergieData = _empty_data()
        self.verified_inventory_ids: set[str] | None = None
        self.update_interval = timedelta(
            minutes=15 if self.resolution == "PT15M" else 60
        )
        self._last_update_success = False
        self.user_electricity_enabled = False
        self.user_gas_enabled = False
        self._price_fetch_used_cache: bool = False
        self._fresh_today_prices: MarketPrices | None = None
        self._fresh_tomorrow_prices: MarketPrices | None = None

        self.cached_prices: FrankEnergieData | None = None
        self.cached_prices_today: PricesTodayCache | None = None
        self.cached_prices_tomorrow: MarketPrices | None = None
        self.last_fetch_today: datetime | None = None
        self._static_prices_today: MarketPrices | None = None
        self._static_month_summary: MonthSummary | None = None
        self._static_invoices: Invoices | None = None
        self._static_user: User | None = None
        self._static_user_sites: UserSites | None = None
        self._static_period_usage: PeriodUsageAndCosts | None = None
        self._static_contract_price_resolution_state: (
            ContractPriceResolutionState | None
        ) = None
        self.last_fetch_tomorrow: datetime | None = None
        self._last_lowest_price_event: date | None = None
        self._last_lowest_4p_event: date | None = None
        self._last_lowest_16p_event: date | None = None
        # None = not yet checked; True/False = confirmed this session.
        # Reset to None daily so PV ownership is re-probed in case of new installation.
        self._has_pv_systems: bool | None = None

    @property
    def old_site_reference(self) -> str | None:
        """Return active site reference."""
        return self.config_entry.options.get("site_reference")

    @property
    def site_reference(self) -> str | None:
        """Return active site reference."""
        if self.config_entry and self.config_entry.data:
            return self.config_entry.data.get("site_reference") or self._site_reference
        return self._site_reference

    def _should_skip_api_calls(
        self,
        now_utc: datetime,
    ) -> bool:
        """Return True when API calls should be skipped."""

        return api_maintenance_active(now_utc)

    def _is_not_in_delivery_site(
        self, data_month_summary, data_invoices, user_sites
    ) -> bool:
        """
        Detect if this is an IN_DELIVERY site based on available data.

        Returns True if the site appears to be in IN_DELIVERY status
        (historical data available).
        """
        # Check for typical IN_DELIVERY indicators
        has_no_user_sites = user_sites is None
        has_no_month_summary = data_month_summary is None
        has_no_invoices = data_invoices is None

        # Additional check: if user_sites exists but has no usage segments
        has_limited_segments = (
            user_sites is not None
            and hasattr(user_sites, "segments")
            and len(user_sites.segments) == 0
        )

        # Site is likely not IN_DELIVERY if it has no historical data
        # Combine conditions explicitly
        if has_no_user_sites:
            return True
        if has_no_month_summary and (has_no_invoices or has_limited_segments):
            return True

        return False

    def _log_not_in_delivery_status(self, is_not_in_delivery: bool) -> None:
        """
        Log a single, clear message about IN_DELIVERY status to keep logs clean.
        """
        if is_not_in_delivery and not hasattr(self, "_not_in_delivery_logged"):
            _LOGGER.info(
                "Frank Energie site appears not to be in IN_DELIVERY status. "
                "Price data is available, but usage and billing data will become "
                "available once your energy delivery begins. This is normal for new customers."
            )
            # Mark that we've logged this to avoid spam
            self._not_in_delivery_logged = True
        elif not is_not_in_delivery and hasattr(self, "_in_delivery_logged"):
            _LOGGER.info(
                "Frank Energie site now has historical data available. "
                "All sensors should be fully functional."
            )
            # Clear the flag so we can log again if status changes back
            delattr(self, "_not_in_delivery_logged")

    @staticmethod
    def _price_series_for_contracts(
        prices: MarketPrices | None, required_contracts: set[str] | None = None
    ) -> list[PriceData | None]:
        """Select required series, or populated series when contracts are unknown."""
        if prices is None:
            return []
        return [
            series
            for kind, series in (
                ("ELECTRICITY", prices.electricity),
                ("GAS", prices.gas),
            )
            if (
                kind in required_contracts
                if required_contracts
                else series is not None and series.all
            )
        ]

    @staticmethod
    def _tomorrow_cache_matches_date(
        cached_prices_tomorrow: MarketPrices | None, tomorrow: date
    ) -> bool:
        """Check that cached_prices_tomorrow's entries are all dated tomorrow or later.

        Guards against trusting `last_fetch_tomorrow`'s timestamp alone: a cache
        poisoned by a since-fixed bug (e.g. today's prices mistakenly cached as
        tomorrow's) would otherwise look like a legitimate same-day fetch forever,
        since nothing else ever re-validates its contents against reality.

        Checks every entry, not just the first, so a partially-poisoned or
        unsorted series can't slip a today-dated entry past validation.

        Entries dated *after* tomorrow are accepted too (`>=`, not `==`): the
        API can return multi-day windows. Rollover preserves those entries in
        combined price history while clearing the separate tomorrow cache.
        Rejecting anything past tomorrow would discard valid multi-day data.
        """
        price_series = FrankEnergieCoordinator._price_series_for_contracts(
            cached_prices_tomorrow
        )
        if not price_series:
            return False

        tz_amsterdam = ZoneInfo(TIMEZONE_AMSTERDAM)
        return all(
            price.date_from.astimezone(tz_amsterdam).date() >= tomorrow
            for series in price_series
            if series is not None
            for price in series.all
        )

    def _price_contracts(self) -> set[str]:
        """Require both public commodities, or the authenticated site's contracts."""
        if not self.api.is_authenticated:
            # Public prices include electricity and gas, regardless of any
            # partial or historical data already stored in the disk cache.
            return {"ELECTRICITY", "GAS"}
        settings = getattr(self, "settings_coordinator", self)
        settings_data = settings.data
        site = settings_data.get(DATA_DELIVERY_SITE) if settings_data else None
        contracts = known_site_contracts(site)
        if contracts is not None:
            return contracts
        return {
            kind
            for kind, enabled in (
                ("ELECTRICITY", self.user_electricity_enabled),
                ("GAS", self.user_gas_enabled),
            )
            if enabled
        }

    @staticmethod
    def _prices_cover_date(
        prices: MarketPrices | None,
        day: date,
        *,
        required_contracts: set[str] | None = None,
        tomorrow_gas_window: bool = False,
    ) -> bool:
        """Check uninterrupted coverage for the selected Amsterdam-local day.

        Today's series cover the whole calendar day. For the tomorrow cache,
        gas is published only through 06:00 local time, while electricity
        must cover the entire day. Independent local-time boundaries ensure
        that DST transitions use the actual UTC duration of each window.
        """
        if prices is None:
            return False

        price_series_list = FrankEnergieCoordinator._price_series_for_contracts(
            prices, required_contracts
        )
        if not price_series_list:
            return False

        return all(
            helpers.prices_covering_window(
                series,
                *helpers.price_date_window(
                    day, tomorrow_gas=tomorrow_gas_window and series is prices.gas
                ),
            )
            for series in price_series_list
        )

    def _tomorrow_prices_complete(
        self, prices: MarketPrices | None, tomorrow: date
    ) -> bool:
        """Require full electricity and gas through 06:00 for tomorrow."""
        if (
            prices is not None
            and self._static_prices_today is not None
            and not self._compatible_price_markets(self._static_prices_today, prices)
        ):
            return False
        return self._tomorrow_cache_matches_date(
            prices, tomorrow
        ) and self._prices_cover_date(
            prices,
            tomorrow,
            required_contracts=self._price_contracts(),
            tomorrow_gas_window=True,
        )

    @staticmethod
    def _filter_tomorrow_prices(
        prices: MarketPrices | None, tomorrow: date
    ) -> MarketPrices | None:
        """Discard stale commodities independently, retaining published prices."""
        if prices is None:
            return None
        tz_amsterdam = ZoneInfo(TIMEZONE_AMSTERDAM)

        def valid_series(series: PriceData | None) -> PriceData | None:
            """Reject a commodity if any entry precedes tomorrow's local date."""
            if series is None or all(
                price.date_from.astimezone(tz_amsterdam).date() >= tomorrow
                for price in series.all
            ):
                return series
            return None

        electricity = valid_series(prices.electricity)
        gas = valid_series(prices.gas)
        if not (
            (electricity is not None and electricity.all)
            or (gas is not None and gas.all)
        ):
            return None
        if electricity is prices.electricity and gas is prices.gas:
            return prices
        return replace(prices, electricity=electricity, gas=gas)

    def _cached_prices_active(
        self, prices: MarketPrices | None, moment: datetime
    ) -> bool:
        """Require an active interval for each contracted commodity, in UTC."""
        series = self._price_series_for_contracts(prices, self._price_contracts())
        return bool(series) and all(
            item is not None and any(price.contains_time(moment) for price in item.all)
            for item in series
        )

    def _price_request_identity(self) -> tuple[str | None, str | None]:
        """Capture the site and electricity connection for a price request."""
        return self.site_reference, self._connection_id

    def _ensure_price_request_identity(
        self, identity: tuple[str | None, str | None]
    ) -> None:
        """Reject a response if its selected price identity changed."""
        if self._price_request_identity() != identity:
            raise _PriceIdentitySuperseded

    def _ensure_price_refresh_day(self, day: date) -> None:
        """Prevent an older day's suspended refresh from installing price data."""
        if _amsterdam_date(dt_util.utcnow()) != day:
            self._cached_prices = self._static_prices_today
            raise _PriceRefreshSuperseded

    async def _refresh_tomorrow_cache(
        self,
        today: date,
        tomorrow: date,
        now_utc: datetime,
    ) -> MarketPrices | None:
        """Fetch and cache tomorrow's prices if the release window has passed."""
        tz_amsterdam = ZoneInfo(TIMEZONE_AMSTERDAM)
        now_local = now_utc.astimezone(tz_amsterdam)

        if now_local.hour < 13:
            _LOGGER.debug(
                "Not fetching tomorrow's prices yet (%02d:00 local time, threshold: 13:00 local time).",
                now_local.hour,
            )
            return None

        if (
            self.cached_prices_tomorrow is not None
            and self._static_prices_today is not None
            and not self._compatible_price_markets(
                self._static_prices_today, self.cached_prices_tomorrow
            )
        ):
            _LOGGER.warning(
                "Discarding cached tomorrow prices for a different energy market"
            )
            self.cached_prices_tomorrow = None
            self.last_fetch_tomorrow = None

        # Invalidate stale cache from the previous day before re-fetching.
        # If we skip this and the API returns empty (prices not yet published),
        # cached_prices_tomorrow still holds yesterday's D+1 data, which
        # _aggregate_data would concatenate with today's prices — doubling
        # price periods on sensors between 11:00 and ~14:00 UTC every morning.
        # Not gated on cached_prices_tomorrow being set: promotion can leave
        # last_fetch_tomorrow behind on its own (e.g. cleared to None because
        # there was nothing left to carry over), and a stale timestamp with
        # no cache to match it is exactly the kind of inconsistent state this
        # method exists to clean up before trusting anything.
        if (
            self.last_fetch_tomorrow is not None
            and _amsterdam_date(self.last_fetch_tomorrow) != today
        ):
            _LOGGER.debug(
                "Invalidating stale tomorrow-price cache (was fetched on %s)",
                _amsterdam_date(self.last_fetch_tomorrow),
            )
            self.cached_prices_tomorrow = None
            self.last_fetch_tomorrow = None

        if (
            self.cached_prices_tomorrow is not None
            and not self._tomorrow_cache_matches_date(
                self.cached_prices_tomorrow, tomorrow
            )
        ):
            # A live fetch now validates itself before caching (see the
            # freshly-fetched check below), so reaching this branch means the
            # bad data came from disk — e.g. state persisted by an older
            # build. Kept at warning: that's a genuine anomaly, not routine.
            _LOGGER.warning(
                "Cached tomorrow prices claim to be fetched today but are not "
                "actually dated for %s — discarding stale/incorrect commodities and "
                "fetching fresh data",
                tomorrow,
            )
            self.cached_prices_tomorrow = self._filter_tomorrow_prices(
                self.cached_prices_tomorrow, tomorrow
            )
            self.last_fetch_tomorrow = None

        if (
            self.last_fetch_tomorrow is not None
            and _amsterdam_date(self.last_fetch_tomorrow) == today
        ):
            if self._tomorrow_prices_complete(self.cached_prices_tomorrow, tomorrow):
                _LOGGER.debug(
                    "Tomorrow prices already cached (fetched %s), skipping API call",
                    self.last_fetch_tomorrow,
                )
                return self.cached_prices_tomorrow

            # A timestamp from disk is not proof of a complete fetch. Invalidate
            # it before the retry, including when the API returns no new data.
            _LOGGER.debug(
                "Clearing tomorrow fetch marker: cached prices are incomplete for %s",
                tomorrow,
            )
            self.last_fetch_tomorrow = None

        _LOGGER.debug(
            "Tomorrow cache status: cached=%s last_fetch=%s",
            self.cached_prices_tomorrow is not None,
            self.last_fetch_tomorrow,
        )
        _LOGGER.debug(
            "Fetching tomorrow prices for %s",
            tomorrow,
        )

        # The provider can echo today's gas while electricity is already
        # published for tomorrow, or vice versa. Keep the valid commodity and
        # retry the other rather than discarding the complete response.
        request_day = _amsterdam_date(dt_util.utcnow())
        identity = self._price_request_identity()
        fetched = await self._fetch_tomorrow_data(tomorrow)
        self._ensure_price_request_identity(identity)
        self._ensure_price_refresh_day(request_day)
        prices_tomorrow = self._filter_tomorrow_prices(fetched, tomorrow)

        has_electricity = bool(
            prices_tomorrow
            and prices_tomorrow.electricity
            and prices_tomorrow.electricity.all
        )

        has_gas = bool(
            prices_tomorrow and prices_tomorrow.gas and prices_tomorrow.gas.all
        )

        _LOGGER.debug(
            "Tomorrow prices fetched: electricity=%s gas=%s",
            has_electricity,
            has_gas,
        )

        if has_electricity or has_gas:
            self._cache_tomorrow_prices(prices_tomorrow, tomorrow, now_utc)
            if self.cached_prices_tomorrow is not None and (
                self._static_prices_today is None
                or self._compatible_price_markets(
                    self._static_prices_today, prices_tomorrow
                )
            ):
                self._fresh_tomorrow_prices = prices_tomorrow
        else:
            _LOGGER.debug("Tomorrow prices not yet available, retrying on next refresh")

        if self.cached_prices_today is not None:
            entry_id = self.config_entry.entry_id if self.config_entry else "Unknown"
            _LOGGER.debug(
                "[%s] Tomorrow electricity periods: %s",
                entry_id,
                (
                    len(prices_tomorrow.electricity.all)
                    if prices_tomorrow and prices_tomorrow.electricity
                    else 0
                ),
            )
            _LOGGER.debug(
                "Listeners: %s",
                len(self._listeners),
            )
            _LOGGER.debug(
                "Coordinator electricity periods: %s",
                (
                    len(self.data[DATA_ELECTRICITY].all)
                    if self.data[DATA_ELECTRICITY]
                    else 0
                ),
            )

        return self.cached_prices_tomorrow

    def _merge_tomorrow_price_data(
        self, previous: PriceData | None, incoming: PriceData | None
    ) -> PriceData | None:
        """Replace overlapping cached tomorrow intervals with newer API entries.

        This merge is exclusive to the tomorrow cache. The regular historical
        merge must retain today's active intervals during resolution changes.
        """
        if incoming is None or not incoming.all:
            return previous
        if previous is None or not previous.all:
            return incoming

        incoming_windows = [
            (price.date_from.astimezone(UTC), price.date_till.astimezone(UTC))
            for price in incoming.all
        ]
        retained = [
            price
            for price in previous.all
            if not any(
                price.date_from.astimezone(UTC) < end
                and start < price.date_till.astimezone(UTC)
                for start, end in incoming_windows
            )
        ]
        if not retained:
            return incoming

        preserved = copy.copy(previous)
        preserved.price_data = retained
        return self._combine_price_data(preserved, incoming)

    def _cache_tomorrow_prices(
        self, prices: MarketPrices, tomorrow: date, fetched_at: datetime
    ) -> None:
        """Keep partial commodities available while retrying missing contracts."""
        if self._static_prices_today is not None and not self._compatible_price_markets(
            self._static_prices_today, prices
        ):
            _LOGGER.warning("Ignoring tomorrow prices for a different energy market")
            return
        resolved = prices
        previous = self.cached_prices_tomorrow
        if previous is not None and not self._compatible_price_markets(
            previous, prices
        ):
            previous = None
        if previous is not None:
            # Keep non-overlapping cached intervals, but let fresh API
            # intervals supersede overlapping records at any resolution.
            resolved = replace(
                prices,
                electricity=self._merge_tomorrow_price_data(
                    previous.electricity, prices.electricity
                ),
                gas=self._merge_tomorrow_price_data(previous.gas, prices.gas),
            )
        self.cached_prices_tomorrow = resolved
        if not self._tomorrow_prices_complete(resolved, tomorrow):
            self.last_fetch_tomorrow = None
            _LOGGER.debug(
                "Tomorrow's prices are partial; waiting for remaining contracts"
            )
            return

        self.last_fetch_tomorrow = fetched_at
        _LOGGER.info("Retrieved Frank Energie tomorrow prices for %s", tomorrow)
        if self.config_entry is not None:
            self.hass.bus.async_fire(
                EVENT_FRANK_ENERGIE,
                {
                    "entry_id": self.config_entry.entry_id,
                    "entry_title": self.config_entry.title or _DEFAULT_ENTRY_TITLE,
                    "action": "tomorrow_prices_available",
                    "date": tomorrow.isoformat(),
                    "resolution": self.resolution,
                },
            )

    def _maybe_fire_lowest_price_event(
        self, prices_today: MarketPrices | None, today: date, now_utc: datetime
    ) -> None:
        """Fire the lowest-price event if within the cheapest price slot."""
        if not self._should_fire_lowest_price_event(today):
            return

        lowest = (
            prices_today.electricity.today_min
            if prices_today and prices_today.electricity
            else None
        )
        if lowest is None:
            return

        start = self._ensure_utc(lowest.date_from)
        end = self._ensure_utc(lowest.date_till)

        if not (start <= now_utc < end):
            return

        entry_title = self.config_entry.title or _DEFAULT_ENTRY_TITLE
        self.hass.bus.async_fire(
            EVENT_FRANK_ENERGIE,
            {
                "entry_id": self.config_entry.entry_id,
                "entry_title": entry_title,
                "action": "lowest_price",
                "resolution": int((end - start).total_seconds() / 60),
                "price": lowest.total,
                "unit": "€/kWh",
                "start": start.isoformat(),
                "end": end.isoformat(),
            },
        )
        _LOGGER.debug(
            "Fired frank_energie_event (lowest_price): %s → %s @ %s",
            start,
            end,
            lowest.total,
        )
        self._mark_lowest_price_event_fired(today)

    def _maybe_fire_lowest_4p_event(
        self, prices_today: MarketPrices | None, today: date, now_utc: datetime
    ) -> None:
        """Fire the lowest-4h-window event if within the cheapest consecutive block."""
        if not self._should_fire_lowest_4p_event(today):
            return

        prices = (
            prices_today.electricity.today
            if prices_today and prices_today.electricity
            else None
        )
        if not prices:
            return

        result = self._find_lowest_consecutive_hours(prices, window=4)
        if result is None:
            return

        average_price, start_price, end_price = result

        resolution = (
            int((prices[1].date_from - prices[0].date_from).total_seconds() / 60)
            if len(prices) >= 2
            else 60
        )

        start = self._ensure_utc(start_price.date_from)
        end = self._ensure_utc(end_price.date_till)

        if not (start <= now_utc < end):
            return

        entry_title = self.config_entry.title or _DEFAULT_ENTRY_TITLE
        self.hass.bus.async_fire(
            EVENT_FRANK_ENERGIE,
            {
                "entry_id": self.config_entry.entry_id,
                "entry_title": entry_title,
                "action": "lowest_4p_price",
                "periods": 4,
                "resolution": resolution,
                "average_price": round(average_price, 3),
                "unit": "€/kWh",
                "start": start.isoformat(),
                "end": end.isoformat(),
            },
        )
        _LOGGER.debug(
            "Fired frank_energie_event (lowest_4p_price): %s → %s @ avg %s",
            start,
            end,
            round(average_price, 3),
        )
        self._mark_lowest_4p_event_fired(today)

    def _maybe_fire_lowest_16p_event(
        self, prices_today: MarketPrices | None, today: date, now_utc: datetime
    ) -> None:
        """Fire the lowest-16p-window event if within the cheapest consecutive block."""
        if not self._should_fire_lowest_16p_event(today):
            return

        prices = (
            prices_today.electricity.today
            if prices_today and prices_today.electricity
            else None
        )
        if not prices:
            return

        result = self._find_lowest_consecutive_hours(prices, window=16)
        if result is None:
            return

        average_price, start_price, end_price = result

        # calculate the resolution by looking at the first two price points. Default to 60 if 2 points are not available
        resolution = (
            int((prices[1].date_from - prices[0].date_from).total_seconds() / 60)
            if len(prices) >= 2
            else 60
        )

        # Only fire if the resolution is 15 minutes, else it would fire for 16 hour period.
        if not resolution == 15:
            return

        start = self._ensure_utc(start_price.date_from)
        end = self._ensure_utc(end_price.date_till)

        if not (start <= now_utc < end):
            return

        entry_title = self.config_entry.title or _DEFAULT_ENTRY_TITLE
        self.hass.bus.async_fire(
            EVENT_FRANK_ENERGIE,
            {
                "entry_id": self.config_entry.entry_id,
                "entry_title": entry_title,
                "action": "lowest_16p_price",
                "periods": 16,
                "resolution": resolution,
                "average_price": round(average_price, 3),
                "unit": "€/kWh",
                "start": start.isoformat(),
                "end": end.isoformat(),
            },
        )
        _LOGGER.debug(
            "Fired frank_energie_event (lowest_16p_price): %s → %s @ avg %s",
            start,
            end,
            round(average_price, 3),
        )
        self._mark_lowest_16p_event_fired(today)

    async def _fetch_user_sites(self) -> UserSites | None:
        """Fetch sites, recovering a lost account while preserving public mode."""
        if not self.account_configured:
            return None
        return await self.async_api_call("UserSites", self.api.UserSites)

    async def _fetch_month_summary(self) -> MonthSummary | None:
        """Fetch month summary from the API."""
        if not self.account_configured:
            _LOGGER.debug(
                "Skipping month summary fetch because the client is not authenticated"
            )
            return None

        if not self.site_reference:
            _LOGGER.warning("Site reference is missing, cannot fetch month summary.")
            return None

        try:
            return await self.async_api_call(
                "month_summary", self.api.month_summary, self.site_reference
            )

        except AuthException as ex:
            await self._try_renew_token(
                login=isinstance(ex, RefreshTokenInvalidException)
            )
            return None

        except RateLimitException:
            raise
        except (FrankEnergieException, ClientError, UpdateFailed) as ex:
            _LOGGER.debug("Month summary unavailable (%s)", type(ex).__name__)
            return None

    async def _fetch_month_insights(self, period: str) -> MonthInsights | None:
        """Fetch month insights only for authenticated sites with known contracts."""
        if not self.account_configured or not self.site_reference:
            return None

        settings_data = self.settings_coordinator.data
        contracts = helpers.known_site_contracts(
            settings_data.get(DATA_DELIVERY_SITE) if settings_data else None
        )
        if not contracts:
            return None

        try:
            insights = await self.async_api_call(
                "month_insights", self.api.month_insights, self.site_reference, period
            )
        except (
            AuthException,
            RateLimitException,
            RequestException,
            FrankEnergieException,
            ClientError,
            TimeoutError,
            UpdateFailed,
        ) as exc:
            _LOGGER.debug("MonthInsights unavailable (%s)", type(exc).__name__)
            return None

        if insights is None:
            return None
        identifier = getattr(insights, "_id", None)
        if not isinstance(identifier, str):
            return None
        prefix, separator, source_period = identifier.rpartition("|")
        if not prefix or not separator or source_period != period:
            _LOGGER.debug("MonthInsights response period did not match request")
            return None
        return insights

    async def _fetch_invoices(self) -> Invoices | None:
        """Fetch invoices from the API."""
        if not self.account_configured:
            _LOGGER.debug(
                "Skipping invoices fetch because the client is not authenticated"
            )
            return None
        if not self.site_reference:
            _LOGGER.warning("Site reference is missing, cannot fetch invoices.")
            return None
        # An API exception is a failed refresh, never a successful empty invoice.
        # The invoice coordinator translates failures into unavailable state
        # while retaining the last successful result in its data cache.
        return await self.async_api_call(
            "invoices", self.api.invoices, self.site_reference
        )

    async def _fetch_period_usage(
        self, start_date: date | str
    ) -> PeriodUsageAndCosts | None:
        """Fetch period usage without logging provider messages or account details."""
        if not self.account_configured:
            _LOGGER.debug(
                "Skipping period usage fetch because the client is not authenticated"
            )
            return None
        if not self.site_reference:
            _LOGGER.warning("Site reference is missing, cannot fetch period usage.")
            return None
        try:
            return await self.async_api_call(
                "period_usage_and_costs",
                self.api.period_usage_and_costs,
                self.site_reference,
                start_date.isoformat() if isinstance(start_date, date) else start_date,
            )
        except RateLimitException:
            raise
        except AuthException as ex:
            _LOGGER.warning(
                "Period usage authentication failed (%s)", type(ex).__name__
            )
            return None
        except (FrankEnergieException, ClientError, UpdateFailed) as ex:
            _LOGGER.debug("Period usage unavailable (%s)", type(ex).__name__)
            return None

    async def _fetch_user_smart_hvac(self, user_data: User) -> None:
        """Populate optional UserSmartHvac without invalidating other user data."""
        # Me.user_smart_hvac is a root-level GraphQL field on python-frank-energie main.
        previous_user = self.data.get(DATA_USER) if self.data else None
        user_data.smartHvac = None
        try:
            me_data = await self.async_api_call("me", self.api.me, self.site_reference)
        except RateLimitException:
            # Smart HVAC is optional; a throttle must not discard valid user data.
            user_data.smartHvac = getattr(previous_user, "smartHvac", None)
        except AuthRequiredException:
            raise
        except (
            AuthException,
            RequestException,
            FrankEnergieException,
            ClientError,
            TimeoutError,
            UpdateFailed,
        ):
            _LOGGER.debug("UserSmartHvac status is unavailable for this site")
        else:
            user_data.smartHvac = getattr(me_data, "user_smart_hvac", None)

    def _update_user_metadata(self, user_data: User | None) -> None:
        """Update country and connection metadata from the user response."""
        if not self._country_code and user_data:
            country_code_raw = user_data.countryCode
            if isinstance(country_code_raw, str) and country_code_raw:
                country_code = country_code_raw.upper()
                if country_code in SUPPORTED_COUNTRIES:
                    self._country_code = country_code
        if user_data is not None:
            selected_connection_id = _extract_electricity_connection_id(user_data)
            if selected_connection_id != self._connection_id:
                self._connection_id = selected_connection_id
                _LOGGER.debug(
                    "Electricity connection for the selected site %s",
                    "available" if selected_connection_id else "missing",
                )

    async def _fetch_user_data(self) -> User | None:
        """Fetch account settings without silently switching to public mode."""
        if not self.account_configured:
            return None
        if not self.site_reference:
            _LOGGER.warning("Site reference is missing, cannot fetch user data.")
            return None
        try:
            user_data = await self.async_api_call(
                "user", self.api.user, self.site_reference
            )
            if user_data is not None:
                await self._fetch_user_smart_hvac(user_data)
            self._update_user_metadata(user_data)
            return user_data
        except AuthRequiredException:
            raise ConfigEntryAuthFailed(
                "Frank Energie authentication is required"
            ) from None
        except (AuthException, RateLimitException):
            raise
        except (RequestException, FrankEnergieException, ClientError) as ex:
            _LOGGER.warning("No user data available (%s)", type(ex).__name__)
            return None

    async def _fetch_contract_price_resolution_state(
        self, connection_id: str | None
    ) -> ContractPriceResolutionState | None:
        """Fetch the contract status for the selected electricity connection."""
        if self._price_contracts() == {"GAS"}:
            return None
        if not self.account_configured:
            _LOGGER.debug(
                "Skipping contract price resolution state fetch: user is not authenticated"
            )
            return None
        if connection_id is None:
            _LOGGER.debug(
                "Skipping contract price resolution state fetch: connection ID is missing"
            )
            return None
        try:
            _LOGGER.debug(
                "Fetching contract price resolution state for connection ID: %s",
                connection_id,
            )
            request_identity = self._price_request_identity()
            resolution_state = await self.async_api_call(
                "contract_price_resolution_state",
                self.api.contract_price_resolution_state,
                connection_id,
            )
            return self._accept_contract_price_resolution_state(
                connection_id, request_identity, resolution_state
            )

        except RateLimitException as err:
            _LOGGER.debug("Contract price resolution state rate limited: %s", err)
            return self._api_resolution_state
        except ConfigEntryAuthFailed:
            # Price polling can still publish public data. Core deduplicates
            # reauth flows for this entry, including simultaneous price reads.
            self.config_entry.async_start_reauth(self.hass)
            return None
        except AuthenticationUnavailable:
            return self._api_resolution_state
        except Exception as err:
            _LOGGER.warning(
                "Contract price resolution unavailable (%s)", type(err).__name__
            )
            return None

    def _accept_contract_price_resolution_state(
        self,
        connection_id: str,
        request_identity: tuple[str | None, str | None],
        resolution_state: ContractPriceResolutionState,
    ) -> ContractPriceResolutionState | None:
        """Update status only while its site, connection, and mutation still match."""
        if (
            request_identity[1] != connection_id
            or self._price_request_identity() != request_identity
        ):
            return None

        self._api_resolution_state = resolution_state
        if self._resolution_mutation is None or (
            self._resolution_mutation[0] != request_identity
        ):
            self._resolution_change_pending = False

        # A status poll does not overwrite explicit configuration choices.
        if self.config_entry.options.get("resolution") != resolution_state.activeOption:
            _LOGGER.debug(
                "API resolution differs from configured option (api=%s, option=%s)",
                resolution_state.activeOption,
                self.config_entry.options.get("resolution"),
            )

        _LOGGER.debug("Good ContractPriceResolutionState: %s", resolution_state)
        return resolution_state

    def _handle_dynamic_fetch_error(self, method_name: str, err: Exception) -> None:
        """Handle errors during dynamic fetches, propagating network errors on initial refresh."""
        if isinstance(
            err,
            (
                AuthException,
                AuthRequiredException,
                ConfigEntryAuthFailed,
                UpdateFailed,
                RateLimitException,
                asyncio.CancelledError,
            ),
        ):
            raise err
        if isinstance(
            err,
            (
                NetworkError,
                RequestException,
                ClientError,
                ConnectionError,
                asyncio.TimeoutError,
            ),
        ):
            _LOGGER.debug(
                "Network error fetching %s (%s)", method_name, type(err).__name__
            )
            if self.last_fetch_today is None:
                raise err
            return

        _LOGGER.debug("Failed to fetch %s (%s)", method_name, type(err).__name__)

    async def _fetch_enode_chargers(
        self, start_date: date, is_smart_charging: bool
    ) -> dict[str, EnodeChargers] | None:
        """Fetch Enode chargers from the API."""
        if not self.account_configured:
            return None
        if not is_smart_charging:
            _LOGGER.debug("Skipping Enode chargers fetch: smart charging is disabled")
            return None
        if not self.site_reference:
            _LOGGER.warning("Site reference is missing, cannot fetch Enode chargers.")
            return None
        try:
            return await self.async_api_call(
                "enode_chargers",
                self.api.enode_chargers,
                self.site_reference,
                start_date,
            )
        except Exception as err:
            self._handle_dynamic_fetch_error("enode chargers", err)
            return None

    async def _fetch_smart_batteries(
        self, is_smart_trading: bool, *, site_reference: str | None = None
    ) -> SmartBatteries | None:
        """Use the same scope as the enrollment that authorized this inventory."""
        if not self.account_configured:
            return None
        if not is_smart_trading:
            _LOGGER.debug("Skipping smart batteries fetch: smart trading is disabled")
            return None
        scope = {"site_reference": site_reference} if site_reference is not None else {}
        try:
            return await self.async_api_call(
                "smart_batteries",
                self.api.smart_batteries,
                **scope,
            )
        except (
            AuthException,
            AuthRequiredException,
            ConfigEntryAuthFailed,
            UpdateFailed,
            RateLimitException,
        ):
            raise
        except Exception as err:
            if site_reference is None:
                # The account-only SDK's established refresh-failure semantics
                # preserve its previous snapshot, including Repairs evidence.
                if not isinstance(
                    err,
                    (FrankEnergieException, ClientError, TimeoutError, ConnectionError),
                ):
                    raise
                self._handle_dynamic_fetch_error("smart batteries", err)
                return None
            # The new site-scoped inventory is optional. Preserve independent
            # settings on provider decoding/transport failures.
            await self._handle_fetch_exceptions(err)
            _LOGGER.debug(
                "Smart battery inventory unavailable (%s)", type(err).__name__
            )
            return None

    async def _fetch_enode_vehicles(
        self, is_smart_charging: bool
    ) -> EnodeVehicles | None:
        """Fetch Enode vehicles from the API."""
        if not self.account_configured:
            return None
        if not is_smart_charging:
            _LOGGER.debug("Skipping Enode vehicles fetch: smart charging is disabled")
            return None
        if not self.site_reference:
            _LOGGER.warning("Site reference is missing, cannot fetch Enode vehicles.")
            return None
        try:
            vehicles = await self.async_api_call(
                "enode_vehicles", self.api.enode_vehicles
            )
            _LOGGER.debug("Fetched Enode vehicles")
            return vehicles
        except Exception as err:
            self._handle_dynamic_fetch_error("enode vehicles", err)
            return None

    def _process_device_inventory(self, kind: str, inventory: object) -> None:
        """Record only validated live inventories without breaking hardware polling."""
        if inventory is None:
            return
        try:
            self.verified_inventory_ids = async_process_device_inventory(
                self.hass, self.config_entry, kind, inventory
            )
        except Exception:  # noqa: BLE001 - Repairs must not break polling
            self.verified_inventory_ids = None
            _LOGGER.exception("Failed to process the %s inventory for Repairs", kind)

    async def _fetch_smart_pv_systems(self) -> SmartPvSystems | None:
        """Fetch Smart PV systems; skips call when no systems were found this session.

        No pre-flight feature flag exists for PV ownership, so we probe on
        the first call and cache the result.  An empty response sets
        ``_has_pv_systems = False`` to avoid repeated unnecessary calls;
        the flag resets to ``None`` daily to re-probe in case of new installs.
        Failures leave the flag unchanged so the next cycle retries.
        """
        if not self.account_configured:
            _LOGGER.debug(
                "Skipping smart PV systems fetch because the client is not authenticated"
            )
            return None
        if self._has_pv_systems is False and not any(
            async_identify_inventory_device(
                self.hass, self.config_entry, device, expected_kind="pv"
            )
            for device in dr.async_entries_for_config_entry(
                dr.async_get(self.hass), self.config_entry.entry_id
            )
        ):
            return None
        try:
            result = await self.async_api_call(
                "smart_pv_systems", self.api.smart_pv_systems
            )
            self._has_pv_systems = bool(result and result.systems)
            return result
        except Exception as err:
            self._handle_dynamic_fetch_error("smart PV systems", err)
            return None

    async def _fetch_smart_pv_summary(
        self, device_id: str
    ) -> SmartPvSystemSummary | None:
        """Fetch Smart PV system summary from the API."""
        if not self.account_configured:
            return None
        if not device_id:
            _LOGGER.warning(
                "Device ID is missing, cannot fetch smart PV system summary."
            )
            return None
        try:
            return await self.async_api_call(
                "smart_pv_system_summary", self.api.smart_pv_system_summary, device_id
            )
        except Exception as err:
            self._handle_dynamic_fetch_error(
                f"smart PV system summary for {device_id}", err
            )
            return None

    async def _fetch_user_smart_feed_in(
        self,
    ) -> tuple[UserSmartFeedInStatus | None, bool]:
        """Fetch feed-in status and record whether a null response is authoritative."""
        if not self.account_configured:
            _LOGGER.debug(
                "Skipping user smart feed-in fetch because the client is not authenticated"
            )
            return None, False
        try:
            status = await self.async_api_call(
                "user_smart_feed_in", self.api.user_smart_feed_in
            )
            return status, True
        except RateLimitException:
            # Preserve independent PV data while the feed-in request cools down.
            return None, False
        except Exception as err:
            self._handle_dynamic_fetch_error("user smart feed-in status", err)
            return None, False

    async def _fetch_battery_details(
        self, battery: SmartBattery
    ) -> SmartBatteryDetails | None:
        """Fetch details for a single smart battery."""
        if not self.account_configured:
            return None
        if not self.site_reference:
            _LOGGER.warning("Site reference is missing, cannot fetch battery details.")
            return None
        if not battery or not battery.id:
            _LOGGER.warning(
                "Battery or battery ID is missing, cannot fetch battery details."
            )
            return None
        try:
            details = await self.async_api_call(
                "smart_battery_details", self.api.smart_battery_details, battery.id
            )
            if details:
                # Merge settings from detailed response into battery object
                if details.smart_battery and details.smart_battery.settings:
                    battery.settings = details.smart_battery.settings

                # Merge SUMMARY
                if details.smart_battery_summary:
                    battery.summary = details.smart_battery_summary
                _LOGGER.debug("Merged smart battery settings and summary")
            return details
        except Exception as err:
            self._handle_dynamic_fetch_error("battery details", err)
            return None

    async def _fetch_battery_sessions(
        self, battery: SmartBattery, start_date: date, tomorrow: date
    ) -> SmartBatterySessions | None:
        """Fetch sessions for a single smart battery."""
        if not self.site_reference:
            _LOGGER.warning("Site reference is missing, cannot fetch battery sessions.")
            return None
        if not battery or not battery.id:
            _LOGGER.warning(
                "Battery or battery ID is missing, cannot fetch battery sessions."
            )
            return None

        try:
            # Keep yesterday in the polling window at the start of a new month.
            today = datetime.now(ZoneInfo(TIMEZONE_AMSTERDAM)).date()
            mtd_start = min(today.replace(day=1), today - timedelta(days=1))
            sessions = await self.async_api_call(
                "smart_battery_sessions",
                self.api.smart_battery_sessions,
                battery.id,
                mtd_start,
                tomorrow,
            )
            if sessions is not None and isinstance(sessions.sessions, list):
                _LOGGER.debug("Fetched %d battery session(s)", len(sessions.sessions))
                return sessions
            else:
                _LOGGER.warning("No valid sessions list found in SmartBatterySessions")
                return None
        except Exception as err:
            self._handle_dynamic_fetch_error("battery sessions", err)
            return None

    async def _fetch_tomorrow_data(
        self,
        tomorrow: date,
    ) -> MarketPrices | None:
        """Fetch tomorrow's data after 13:00 UTC."""
        try:
            _LOGGER.debug("Fetching Frank Energie data for tomorrow")

            return await self._fetch_prices_with_fallback(
                tomorrow,
                tomorrow + timedelta(days=1),
                use_fallback=False,
            )

        # NoMarketPricesAvailableException not needed here?
        except NoMarketPricesAvailableException:
            _LOGGER.debug(
                "Tomorrow prices are not available yet for %s",
                tomorrow,
            )
            return None

        except RateLimitException as err:
            _LOGGER.debug("Tomorrow prices rate limited: %s", err)
            return None

        except UpdateFailed as err:
            _LOGGER.debug(
                "Error fetching Frank Energie data for tomorrow (%s)",
                err,
            )
            return None

        except AuthException as err:
            await self._try_renew_token(
                login=isinstance(err, RefreshTokenInvalidException)
            )
            raise UpdateFailed("Authentication restored. Retry the request.") from None

    def _combine_price_data(self, today_data: Any, tomorrow_data: Any) -> Any:
        """Combine price data without mutating cached API model instances."""
        if today_data is None:
            return tomorrow_data
        if tomorrow_data is None:
            return today_data

        try:
            combined = copy.copy(today_data)
            combined += tomorrow_data
            return combined
        except TypeError:
            _LOGGER.debug(
                "In-place merge of %s failed, falling back to __add__",
                type(today_data).__name__,
            )
            try:
                return today_data + tomorrow_data
            except ValueError as err:
                return self._resolve_price_data_merge_conflict(
                    today_data, tomorrow_data, err
                )
        except ValueError as err:
            return self._resolve_price_data_merge_conflict(
                today_data, tomorrow_data, err
            )

    @staticmethod
    def _resolve_price_data_merge_conflict(
        today_data: Any, tomorrow_data: Any, err: ValueError
    ) -> Any:
        """Fall back when today's and tomorrow's price data can't be merged.

        A resolution or energy-type mismatch here is expected on a genuine
        contract price resolution change (e.g. PT15M -> PT60M) rather than a
        bug, so this must not crash the whole coordinator update.

        Unlike the midnight-rollover promotion (where tomorrow legitimately
        *becomes* the new today), this runs while today is still today:
        today_data holds the real, currently-active prices, so it must never
        be dropped in favor of tomorrow's forward-looking entries — doing so
        previously made "today" sensors go unavailable the moment a
        resolution-change window began. Each Price entry is self-describing
        via date_from/date_till (see PriceData.current/.today/.tomorrow), so
        a mixed-resolution series is still valid for display; only
        PriceData.__add__'s strict equality guard rejects it. Merge the
        entries directly instead of picking a side.
        """
        _LOGGER.warning(
            "Today's and tomorrow's %s price data have mismatched metadata "
            "(%s); merging entries directly instead of failing the update",
            type(today_data).__name__,
            err,
        )
        merged = copy.copy(today_data)
        unique_prices = {price.date_from: price for price in today_data.price_data}
        unique_prices.update(
            {price.date_from: price for price in tomorrow_data.price_data}
        )
        merged.price_data = sorted(unique_prices.values(), key=lambda p: p.date_from)

        # `merged` is a shallow copy, so resolution_minutes still reflects
        # today_data's entry spacing, not the mixed-resolution price_data we
        # just built. Recompute it the same way PriceData.__post_init__
        # does (smallest positive interval wins) so downstream consumers
        # like _is_cache_resolution_valid() don't see stale metadata.
        intervals = [
            int((price.date_till - price.date_from).total_seconds() // 60)
            for price in merged.price_data
            if price.date_from and price.date_till
        ]
        positive_intervals = [minutes for minutes in intervals if minutes > 0]
        if positive_intervals:
            merged.resolution_minutes = min(positive_intervals)

        return merged

    def _aggregate_data(
        self,
        cache: PricesTodayCache,
        prices_tomorrow: MarketPrices | None,
        *,
        prefer_today: bool = False,
        fresh_tomorrow: MarketPrices | None = None,
        fresh_today: MarketPrices | None = None,
    ) -> FrankEnergieData:
        """Combine price sources while preserving the newest overlapping value."""
        result: FrankEnergieData = {  # type: ignore[typeddict-unknown-key]
            DATA_TOKEN_EXPIRES_AT: self.api.token_expires_at,
            DATA_REFRESH_TOKEN_EXPIRES_AT: self.api.refresh_token_expires_at,
            DATA_MONTH_SUMMARY: cache.data_month_summary,
            DATA_INVOICES: cache.data_invoices,
            DATA_USAGE: cache.data_period_usage,
            DATA_USER: cache.data_user,
            DATA_USER_SITES: cache.user_sites,
            DATA_ENODE_CHARGERS: cache.data_enode_chargers,
            DATA_ENODE_VEHICLES: cache.data_enode_vehicles,
            DATA_BATTERIES: cache.data_smart_batteries,
            DATA_BATTERY_DETAILS: cache.data_smart_battery_details,
            DATA_BATTERY_SESSIONS: cache.data_smart_battery_sessions,
            DATA_PV_SYSTEMS: cache.data_pv_systems,
            DATA_PV_SUMMARY: cache.data_pv_summary,
            DATA_USER_SMART_FEED_IN: cache.data_user_smart_feed_in,
            DATA_CONTRACT_PRICE_RESOLUTION_STATE: cache.data_contract_price_resolution_state,
            DATA_ELECTRICITY: None,
            DATA_GAS: None,
        }

        if cache.prices_today is not None:
            if cache.prices_today.electricity is not None:
                result[DATA_ELECTRICITY] = cache.prices_today.electricity
            if cache.prices_today.gas is not None:
                result[DATA_GAS] = cache.prices_today.gas

        self._merge_aggregate_prices(
            result,
            cache.prices_today,
            prices_tomorrow,
            fresh_tomorrow,
            prefer_today,
            fresh_today,
        )

        return result

    def _merge_aggregate_prices(
        self,
        result: FrankEnergieData,
        prices_today: MarketPrices | None,
        prices_tomorrow: MarketPrices | None,
        fresh_tomorrow: MarketPrices | None,
        prefer_today: bool,
        fresh_today: MarketPrices | None,
    ) -> None:
        """Merge only compatible markets into the aggregate price fields."""
        if prices_tomorrow is None:
            return
        if prices_today is not None and not self._compatible_price_markets(
            prices_today, prices_tomorrow
        ):
            _LOGGER.warning(
                "Ignoring cached tomorrow prices for a different energy market"
            )
            return

        result[DATA_ELECTRICITY] = self._merge_price_sources(
            result[DATA_ELECTRICITY],
            prices_tomorrow.electricity,
            fresh_tomorrow.electricity if fresh_tomorrow else None,
            prefer_today,
            fresh_today.electricity if fresh_today else None,
        )
        result[DATA_GAS] = self._merge_price_sources(
            result[DATA_GAS],
            prices_tomorrow.gas,
            fresh_tomorrow.gas if fresh_tomorrow else None,
            prefer_today,
            fresh_today.gas if fresh_today else None,
        )

    @classmethod
    def _merge_price_sources(
        cls,
        today: PriceData | None,
        tomorrow: PriceData | None,
        fresh_tomorrow: PriceData | None,
        prefer_today: bool,
        fresh_today: PriceData | None,
    ) -> PriceData | None:
        """Merge cached sources first, then today and tomorrow live intervals."""
        older, newer = (tomorrow, today) if prefer_today else (today, tomorrow)
        combined = cls._merge_price_intervals(older, newer)
        combined = cls._merge_price_intervals(combined, fresh_today)
        return cls._merge_price_intervals(combined, fresh_tomorrow)

    def _is_smart_charging_enabled(self, data_user) -> bool:
        """Check if smart charging is enabled for the user."""
        if not data_user:
            return False
        smart_charging = data_user.smartCharging
        if isinstance(smart_charging, dict):
            return smart_charging.get("isActivated", False) is True
        return getattr(smart_charging, "isActivated", False) is True

    def _is_smart_trading_enabled(self, data_user) -> bool:
        """Check if smart trading is enabled for the user."""
        if not data_user:
            return False
        smart_trading = data_user.smartTrading
        if isinstance(smart_trading, dict):
            return smart_trading.get("isActivated", False) is True
        return getattr(smart_trading, "isActivated", False) is True

    def _update_today_prices(self, prices: MarketPrices) -> None:
        """Update all internal cache fields representing today's prices."""
        self._static_prices_today = prices
        self._cached_prices = prices
        if self.cached_prices_today is not None:
            self.cached_prices_today = replace(
                self.cached_prices_today, prices_today=prices
            )

    @staticmethod
    def _price_data_after(
        price_data: PriceData | None, cutoff: date
    ) -> PriceData | None:
        """Return a PriceData with entries starting after the given local date."""
        if price_data is None:
            return None

        tz_amsterdam = ZoneInfo(TIMEZONE_AMSTERDAM)
        remaining = [
            price
            for price in price_data.all
            if price.date_from.astimezone(tz_amsterdam).date() > cutoff
        ]
        if not remaining:
            return None
        if len(remaining) == len(price_data.all):
            return price_data

        # `price_data` (the parsed Price list) is set in __post_init__, not a
        # dataclass field, so replace(..., price_data=...) would raise
        # TypeError. Clear `prices` via replace() to keep the other metadata
        # (energy_type, resolution_minutes, ...), then inject the
        # already-filtered, already-parsed entries directly.
        filtered = replace(price_data, prices=[])
        filtered.price_data = remaining
        return filtered

    @staticmethod
    def _normalize_price_intervals(series: PriceData | None) -> PriceData | None:
        """Keep the last complete interval on duplicate or overlapping input."""
        if series is None or not series.all:
            return series

        selected: list[Price] = []
        for price in series.all:
            start = price.date_from.astimezone(UTC)
            end = price.date_till.astimezone(UTC)
            selected = [
                previous
                for previous in selected
                if previous.date_till.astimezone(UTC) <= start
                or end <= previous.date_from.astimezone(UTC)
            ]
            selected.append(price)
        if len(selected) == len(series.all) and all(
            item is original for item, original in zip(selected, series.all)
        ):
            return series
        normalized = copy.copy(series)
        normalized.price_data = sorted(
            selected, key=lambda price: price.date_from.astimezone(UTC)
        )
        return normalized

    @staticmethod
    def _merge_price_intervals(
        cached: PriceData | None, incoming: PriceData | None
    ) -> PriceData | None:
        """Prefer complete incoming intervals without changing either source."""
        cached = FrankEnergieCoordinator._normalize_price_intervals(cached)
        incoming = FrankEnergieCoordinator._normalize_price_intervals(incoming)
        if (
            cached is not None
            and incoming is not None
            and (
                cached.energy_type
                and incoming.energy_type
                and cached.energy_type != incoming.energy_type
            )
        ):
            cached = None
        if incoming is None or not incoming.all:
            return cached if cached is not None else incoming
        if cached is None:
            return incoming

        retained = FrankEnergieCoordinator._without_price_overlaps(cached, incoming)
        if retained is None or not retained.all:
            return incoming
        merged = copy.copy(incoming)
        merged.price_data = sorted(
            [*retained.all, *incoming.all],
            key=lambda price: price.date_from.astimezone(UTC),
        )
        return merged

    @staticmethod
    def _without_price_overlaps(
        cached: PriceData | None, incoming: PriceData | None
    ) -> PriceData | None:
        """Keep only whole cached intervals that do not overlap incoming prices."""
        if cached is None or incoming is None or not incoming.all:
            return cached
        incoming_windows = [
            (price.date_from.astimezone(UTC), price.date_till.astimezone(UTC))
            for price in incoming.all
        ]
        retained = [
            price
            for price in cached.all
            if not any(
                price.date_from.astimezone(UTC) < end
                and start < price.date_till.astimezone(UTC)
                for start, end in incoming_windows
            )
        ]
        if len(retained) == len(cached.all):
            return cached
        filtered = copy.copy(cached)
        filtered.price_data = retained
        return filtered

    @staticmethod
    def _merge_price_history(
        cached: PriceData | None, incoming: PriceData | None, today: date
    ) -> PriceData | None:
        """Keep bounded history and let fresh compatible intervals replace overlaps."""
        cutoff = today - timedelta(days=2)
        cached = FrankEnergieCoordinator._price_data_after(cached, cutoff)
        if incoming is None or not incoming.all:
            return FrankEnergieCoordinator._merge_price_intervals(cached, incoming)
        incoming = FrankEnergieCoordinator._price_data_after(incoming, cutoff)
        # An original interval cannot be cut into newly priced subintervals.
        return FrankEnergieCoordinator._merge_price_intervals(cached, incoming)

    def _clear_incompatible_resolution_prices(self) -> None:
        """Invalidate incompatible electricity intervals, retaining yesterday and gas."""
        prices = self._static_prices_today
        today = _amsterdam_date(dt_util.utcnow())
        retained = None
        expected_duration = timedelta(minutes=15 if self.resolution == "PT15M" else 60)
        if prices is not None:
            electricity = self._price_data_after(
                prices.electricity, today - timedelta(days=2)
            )
            if electricity is not None:
                electricity = copy.copy(electricity)
                electricity.price_data = [
                    price
                    for price in electricity.all
                    if _amsterdam_date(price.date_from) < today
                    or (
                        price.date_till.astimezone(UTC)
                        - price.date_from.astimezone(UTC)
                        == expected_duration
                    )
                ]
            gas = self._price_data_after(prices.gas, today - timedelta(days=2))
            if (electricity is not None and electricity.all) or (
                gas is not None and gas.all
            ):
                retained = replace(prices, electricity=electricity, gas=gas)
        self._static_prices_today = retained
        self._cached_prices = retained
        self.last_fetch_today = None
        self.cached_prices_tomorrow = None
        self.last_fetch_tomorrow = None

    @staticmethod
    def _compatible_price_markets(cached: MarketPrices, incoming: MarketPrices) -> bool:
        """Reject known incompatible market identities before retaining history."""
        return cached.energy_country == incoming.energy_country and (
            not cached.energy_type
            or not incoming.energy_type
            or cached.energy_type == incoming.energy_type
        )

    @staticmethod
    def _electricity_for_promotion(
        cached: PriceData | None, incoming: PriceData | None, today: date
    ) -> PriceData | None:
        """Keep yesterday and discard incompatible retained new-day intervals."""
        if incoming is None or not incoming.all:
            return FrankEnergieCoordinator._merge_price_history(cached, incoming, today)
        tz_amsterdam = ZoneInfo(TIMEZONE_AMSTERDAM)
        resolutions = {
            price.date_till.astimezone(UTC) - price.date_from.astimezone(UTC)
            for price in incoming.all
            if price.date_from.astimezone(tz_amsterdam).date() == today
        }
        if not resolutions:
            return FrankEnergieCoordinator._merge_price_history(cached, incoming, today)
        if len(resolutions) > 1:
            _LOGGER.warning(
                "Midnight electricity prices have inconsistent current-day intervals; "
                "waiting for a live refresh"
            )
            historical = copy.copy(cached) if cached is not None else None
            if historical is not None:
                historical.price_data = [
                    price
                    for price in cached.all
                    if price.date_from.astimezone(tz_amsterdam).date() < today
                ]
            return FrankEnergieCoordinator._merge_price_history(historical, None, today)
        if cached is None:
            return FrankEnergieCoordinator._merge_price_history(None, incoming, today)
        expected = next(iter(resolutions))
        retained = copy.copy(cached)
        retained.price_data = [
            price
            for price in cached.all
            if price.date_from.astimezone(tz_amsterdam).date() != today
            or price.date_till.astimezone(UTC) - price.date_from.astimezone(UTC)
            == expected
        ]
        return FrankEnergieCoordinator._merge_price_history(retained, incoming, today)

    def promote_tomorrow_prices(self) -> None:
        """Promote tomorrow prices at Amsterdam midnight and clear tomorrow cache.

        Keep any multi-day entries in the combined price history, but clear the
        dedicated tomorrow cache and fetch timestamp so the next day's cache
        can only become valid after a new fetch.
        """
        prices_tomorrow = self.cached_prices_tomorrow
        if prices_tomorrow is None:
            _LOGGER.debug(
                "Midnight rollover: no cached tomorrow prices to promote "
                "(last_fetch_tomorrow=%s), today's prices will be refetched live",
                self.last_fetch_tomorrow,
            )
            self.last_fetch_tomorrow = None
            return

        new_today = dt_util.now(ZoneInfo(TIMEZONE_AMSTERDAM)).date()

        # Everything else in this file re-validates cached_prices_tomorrow
        # against the date it's meant to represent before trusting it (see
        # _refresh_tomorrow_cache and _adjust_update_interval); promotion is
        # the one remaining place that didn't. It normally can't reach here
        # holding stale data — _refresh_tomorrow_cache clears anything not
        # fetched today before every 13:00+ run — but if a day is ever
        # skipped entirely (HA down across a whole day), or a future bug
        # reintroduces unvalidated writes, this stops days-old prices from
        # getting merged straight into "today" with no warning.
        if not self._tomorrow_cache_matches_date(prices_tomorrow, new_today):
            _LOGGER.warning(
                "Midnight rollover: cached tomorrow prices are not actually "
                "dated for %s — discarding instead of promoting, today's "
                "prices will be refetched live",
                new_today,
            )
            self.cached_prices_tomorrow = None
            self.last_fetch_tomorrow = None
            return

        source_data = self.cached_prices or self.data
        if source_data is None:
            _LOGGER.warning(
                "Cannot promote tomorrow prices: no cached data available; "
                "clearing tomorrow cache for the new local day"
            )
            self.cached_prices_tomorrow = None
            self.last_fetch_tomorrow = None
            return

        # A promoted series may already contain the new day. Preserve
        # non-overlapping historical intervals even across resolution changes.
        previous = self._static_prices_today
        compatible = previous is None or self._compatible_price_markets(
            previous, prices_tomorrow
        )
        if not compatible:
            _LOGGER.warning(
                "Midnight rollover: tomorrow prices belong to a different energy "
                "market; discarding them and fetching today's prices live"
            )
            self.cached_prices_tomorrow = None
            self.last_fetch_tomorrow = None
            return
        combined_electricity = self._electricity_for_promotion(
            source_data.get(DATA_ELECTRICITY),
            prices_tomorrow.electricity,
            new_today,
        )
        combined_gas = self._merge_price_history(
            source_data.get(DATA_GAS),
            prices_tomorrow.gas,
            new_today,
        )

        updated_data = source_data.copy()
        updated_data[DATA_ELECTRICITY] = combined_electricity
        updated_data[DATA_GAS] = combined_gas

        combined_market_prices = MarketPrices(
            electricity=combined_electricity,
            gas=combined_gas,
            energy_country=prices_tomorrow.energy_country,
            energy_type=prices_tomorrow.energy_type,
        )

        # Multi-day prices remain in updated_data, but the dedicated tomorrow
        # cache is for the previous calendar day and must reset at midnight.
        self.cached_prices_tomorrow = None
        self.last_fetch_tomorrow = None

        self.cached_prices = updated_data
        self.data = updated_data
        self._update_today_prices(combined_market_prices)

        self.async_update_listeners()

        promoted_elec = (
            len(prices_tomorrow.electricity.all) if prices_tomorrow.electricity else 0
        )
        promoted_gas = len(prices_tomorrow.gas.all) if prices_tomorrow.gas else 0
        _LOGGER.debug(
            "Promoted %s electricity and %s gas price entries to today; "
            "cleared the dedicated tomorrow cache",
            promoted_elec,
            promoted_gas,
        )

    def get_pv_system_metadata(self, system_id: str) -> dict[str, Any]:
        """Get PV system metadata (brand, model, display_name, serial_number)."""
        systems_obj = self.data.get(DATA_PV_SYSTEMS)
        pv_system = None
        if systems_obj and systems_obj.systems:
            pv_system = next(
                (s for s in systems_obj.systems if s.id == system_id), None
            )

        brand = pv_system.brand if (pv_system and pv_system.brand) else "Frank Energie"
        model = pv_system.model if (pv_system and pv_system.model) else None
        display_name = (
            pv_system.display_name
            if (pv_system and pv_system.display_name)
            else " ".join(filter(None, [brand, model])) or "Smart PV"
        )
        serial_number = (
            pv_system.inverter_serial_numbers[0]
            if pv_system and pv_system.inverter_serial_numbers
            else None
        )

        return {
            "brand": brand,
            "model": model,
            "display_name": display_name,
            "serial_number": serial_number,
        }

    async def _fetch_public_prices_unauthenticated(
        self, start_date: date, end_date: date, country_code: str
    ) -> MarketPrices | None:
        """Recover public prices without triggering token renewal.

        An authenticated client's implicit renewal may be rate-limited while
        the provider's public price endpoints remain accessible.
        """
        async with FrankEnergie(
            clientsession=async_get_clientsession(self.hass)
        ) as public_api:
            if COUNTRY_USES_SIMPLE_MARKET_PRICES.get(country_code, False):
                return await self.rate_limits.async_call(
                    "country_prices",
                    lambda: public_api.country_prices(
                        country_code, start_date, end_date, self.resolution
                    ),
                    authenticated=False,
                )
            return await self.rate_limits.async_call(
                "prices",
                lambda: public_api.prices(start_date, resolution=self.resolution),
                authenticated=False,
            )

    async def _fetch_public_prices_for_range(
        self, start_date: date, end_date: date, country_code: str
    ) -> MarketPrices | None:
        """Fetch public prices for a given date range."""
        _LOGGER.debug(
            "Fetching public prices for country=%s resolution=%s",
            country_code,
            self.resolution,
        )

        try:
            if COUNTRY_USES_SIMPLE_MARKET_PRICES.get(country_code, False):
                return await self.async_api_call(
                    "country_prices",
                    self.api.country_prices,
                    country_code,
                    start_date,
                    end_date,
                    self.resolution,
                )

            return await self.async_api_call(
                "prices",
                self.api.prices,
                start_date,
                resolution=self.resolution,
            )

        except (ConfigEntryAuthFailed, UpdateFailed) as err:
            if isinstance(err, ConfigEntryAuthFailed):
                self.config_entry.async_start_reauth(self.hass)
            return await self._fetch_public_prices_unauthenticated(
                start_date, end_date, country_code
            )
        except RateLimitException as err:
            if err.operation_name not in (
                FrankEnergie.RENEW_TOKEN_OPERATIONNAME,
                FrankEnergie.LOGIN_OPERATION_NAME,
            ):
                raise
            return await self._fetch_public_prices_unauthenticated(
                start_date, end_date, country_code
            )
        except RequestException as ex:
            if not _is_no_market_prices_error(ex):
                raise
            _LOGGER.debug(
                "No market prices available yet for %s (%s - %s)",
                country_code,
                start_date,
                end_date,
            )
            return None

        except NetworkError as err:
            _LOGGER.warning("Failed to fetch public prices: %s", err)
            return None

    async def _fetch_user_prices_for_range(
        self,
        start_date: date,
        end_date: date,
        default_country: str,
    ) -> MarketPrices | None:
        """Fetch user-specific prices for a given date range."""
        if not self.api.is_authenticated:
            _LOGGER.debug(
                "Skipping user prices fetch because the client is not authenticated"
            )
            return None

        site_reference = self.site_reference
        if site_reference is None:
            _LOGGER.debug(
                "Skipping user prices fetch because site_reference is not set"
            )
            return None

        user_country = self._user_country or default_country

        _LOGGER.debug(
            "Fetching user prices for country=%s resolution=%s",
            user_country,
            self.resolution,
        )

        try:
            return await self.async_api_call(
                "user_prices",
                self.api.user_prices,
                site_reference,
                user_country,
                start_date,
                end_date,
            )

        except ConfigEntryAuthFailed:
            self.config_entry.async_start_reauth(self.hass)
            return None
        except UpdateFailed:
            return None
        except RequestException as ex:
            if not _is_no_market_prices_error(ex):
                raise
            _LOGGER.debug(
                "No user market prices available yet for %s (%s - %s)",
                user_country,
                start_date,
                end_date,
            )
            return None

        except NetworkError as err:
            _LOGGER.warning("Failed to fetch user prices: %s", err)
            return None

    @staticmethod
    async def _price_source_or_throttle(
        source: Callable[[], Awaitable[MarketPrices | None]],
    ) -> tuple[MarketPrices | None, RateLimitException | None]:
        """Create the source coroutine inside its task and capture throttles only."""
        try:
            return await source(), None
        except RateLimitException as error:
            return None, error

    @staticmethod
    def _has_price_entries(prices: MarketPrices | None) -> bool:
        """Reject empty market responses, even when the wrapper exists."""
        return bool(
            prices is not None
            and (
                (prices.electricity and prices.electricity.all)
                or (prices.gas and prices.gas.all)
            )
        )

    async def _fetch_price_sources(
        self, start_date: date, end_date: date, country_code: str
    ) -> tuple[MarketPrices | None, MarketPrices | None]:
        """Fetch independent price sources and drain both tasks on failure."""
        tasks = (
            asyncio.create_task(
                self._price_source_or_throttle(
                    lambda: self._fetch_public_prices_for_range(
                        start_date, end_date, country_code
                    )
                )
            ),
            asyncio.create_task(
                self._price_source_or_throttle(
                    lambda: self._fetch_user_prices_for_range(
                        start_date, end_date, country_code
                    )
                )
            ),
        )
        try:
            public_result, user_result = await asyncio.gather(*tasks)
        finally:
            # gather does not cancel a sibling when one source raises.
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        public_prices, public_error = public_result
        user_prices, user_error = user_result
        if not self._has_price_entries(public_prices) and not self._has_price_entries(
            user_prices
        ):
            if rate_limit_error := public_error or user_error:
                raise rate_limit_error
        return public_prices, user_prices

    async def _fetch_prices_with_fallback(
        self, start_date: date, end_date: date, use_fallback: bool = True
    ) -> MarketPrices | None:
        """Fetch prices with fallback to public prices and cached data.

        When use_fallback=False (e.g. tomorrow's prices), empty user prices are
        returned as-is without substituting public prices.
        This method attempts to fetch user-specific prices first, and if they are not available,
        it falls back to public prices.
        """
        self._price_fetch_used_cache = False
        # Ensure country_code is always a str (fallback to "NL" if None)
        country_code = (
            (self.hass.config.country or "NL")
            if self.hass and self.hass.config
            else "NL"
        )

        _LOGGER.debug("Fetching prices concurrently (use_fallback=%s)", use_fallback)
        identity = self._price_request_identity()
        public_prices, user_prices = await self._fetch_price_sources(
            start_date, end_date, country_code
        )
        self._ensure_price_request_identity(identity)
        public_is_live = public_prices is not None

        if public_prices is None:
            if not use_fallback and not self.api.is_authenticated:
                # e.g. tomorrow's prices not published yet — don't substitute
                # today's cached prices, or _refresh_tomorrow_cache will treat
                # today's data as a successful tomorrow fetch and stop retrying.
                _LOGGER.debug(
                    "No public prices available yet, skipping fallback to cached prices"
                )
                return None
            public_prices = (
                getattr(self, "_cached_prices", None)
                or self._static_prices_today
                or MarketPrices(
                    electricity=PriceData([], "electricity"),
                    gas=PriceData([], "gas"),
                    energy_country=country_code or "NL",
                )
            )

        if not self.api.is_authenticated:
            self._price_fetch_used_cache = not public_is_live
            return public_prices

        if user_prices is None:
            if not use_fallback:
                _LOGGER.debug("No user prices for tomorrow, skipping fallback")
                return None
            _LOGGER.warning(
                "Failed to fetch user prices, falling back to public prices"
            )
            self._price_fetch_used_cache = not public_is_live
            return public_prices

        # Use user prices if both gas and electricity have data
        has_electricity = user_prices.electricity is not None and getattr(
            user_prices.electricity, "all", None
        )
        has_gas = user_prices.gas is not None and getattr(user_prices.gas, "all", None)

        if has_electricity and has_gas:
            self._cached_prices = user_prices
            return user_prices

        # No fallback for tomorrow — return what we have
        if not use_fallback:
            _LOGGER.debug(
                "No complete user prices for tomorrow (electricity=%s gas=%s), skipping fallback",
                bool(has_electricity),
                bool(has_gas),
            )
            return user_prices

        # Fallback logic for today
        contracts = self._price_contracts()
        if not has_gas:
            _LOGGER.info("No gas prices for user, falling back to public prices")
            user_prices.gas = (
                public_prices.gas if "GAS" in contracts else PriceData([], "gas")
            )

        if not has_electricity:
            _LOGGER.info(
                "No electricity prices for user, falling back to public prices"
            )
            user_prices.electricity = (
                public_prices.electricity
                if "ELECTRICITY" in contracts
                else PriceData([], "electricity")
            )

        self._price_fetch_used_cache = not public_is_live and (
            (not has_gas and "GAS" in contracts)
            or (not has_electricity and "ELECTRICITY" in contracts)
        )
        self._cached_prices = user_prices
        return user_prices

    async def _handle_fetch_exceptions(self, ex: Exception) -> None:
        """Normalize fetch exceptions for DataUpdateCoordinator callers."""
        if isinstance(ex, ConfigEntryAuthFailed):
            raise ex
        if isinstance(ex, RateLimitException):
            raise rate_limit_update_failed(ex, self.update_interval) from ex
        if isinstance(ex, UpdateFailed):
            raise ex
        if (
            isinstance(ex, RequestException)
            and str(ex) == "user-error: authentication required"
        ):
            raise ConfigEntryAuthFailed("Authentication is required") from None
        if isinstance(ex, (AuthException, AuthRequiredException)):
            try:
                await self._try_renew_token(
                    login=isinstance(ex, RefreshTokenInvalidException)
                )
            except RateLimitException as err:
                raise rate_limit_update_failed(err, self.update_interval) from err
            raise UpdateFailed("Authentication restored. Retry the request.") from None

    async def _fetch_authenticated[T](
        self,
        method: Callable[..., Awaitable[T]],
        *args: object,
    ) -> T | None:
        """Execute an authenticated API call while redacting private response data."""
        operation = getattr(method, "__name__", type(method).__name__)
        if not self.account_configured:
            _LOGGER.debug("Skipping account request in public mode: %s", operation)
            return None
        try:
            result = await self.async_api_call(operation, method, *args)
            _LOGGER.debug("Fetched data from %s", operation)
            return result
        except (
            AuthException,
            AuthRequiredException,
            RateLimitException,
            ConfigEntryAuthFailed,
            UpdateFailed,
        ):
            raise
        except Exception as err:
            helpers.log_api_exception(
                _LOGGER, "Failed to fetch data using %s", err, operation
            )
            return None

    def _ensure_utc(self, value: datetime) -> datetime:
        """Ensure datetime is timezone-aware UTC."""
        if value.tzinfo is None:
            return value.replace(tzinfo=ZoneInfo("UTC"))
        return value

    @staticmethod
    def _slide_price_window_totals(
        incoming: float,
        outgoing: float,
        current_sum: float,
        invalid_count: int,
        exact_sum: Decimal | None,
    ) -> tuple[float, int, Decimal | None]:
        """Advance the float and optional decimal totals by one price slot."""
        if math.isfinite(incoming):
            current_sum += incoming
            if exact_sum is not None:
                exact_sum += Decimal(str(incoming))
        else:
            invalid_count += 1

        if math.isfinite(outgoing):
            current_sum -= outgoing
            if exact_sum is not None:
                exact_sum -= Decimal(str(outgoing))
        else:
            invalid_count -= 1

        return current_sum, invalid_count, exact_sum

    @staticmethod
    def _decimal_price_window_total(
        prices: list[Price],
        start_index: int,
        window: int,
    ) -> Decimal:
        """Sum a finite price window exactly as decimal price values."""
        return sum(
            (
                Decimal(str(prices[index].total))
                for index in range(start_index, start_index + window)
            ),
            Decimal(0),
        )

    @staticmethod
    def _compare_close_price_windows(
        prices: list[Price],
        window: int,
        candidate_index: int,
        lowest_index: int,
        candidate_exact: Decimal | None,
        lowest_exact: Decimal | None,
    ) -> tuple[bool, Decimal, Decimal]:
        """Resolve close float totals without moving an exactly tied window."""
        if candidate_exact is None:
            candidate_exact = FrankEnergieCoordinator._decimal_price_window_total(
                prices, candidate_index, window
            )
        if lowest_exact is None:
            lowest_exact = FrankEnergieCoordinator._decimal_price_window_total(
                prices, lowest_index, window
            )
        return candidate_exact < lowest_exact, candidate_exact, lowest_exact

    def _find_lowest_consecutive_hours(
        self,
        prices: list[Price],
        window: int,
    ) -> tuple[float, Price, Price] | None:
        """Find the earliest cheapest finite price window in linear time.

        Maintain a sliding total without allocating window slices. Resolve
        nearly equal totals with decimal comparisons to avoid floating-point
        drift. Skip non-finite price windows and resume when they become valid.
        """
        if window <= 0 or len(prices) < window:
            return None

        current_sum = 0.0
        invalid_count = 0
        for index in range(window):
            value = prices[index].total
            if math.isfinite(value):
                current_sum += value
            else:
                invalid_count += 1

        lowest_sum: float | None = current_sum if invalid_count == 0 else None
        lowest_index: int | None = 0 if invalid_count == 0 else None
        exact_sum: Decimal | None = None
        lowest_exact: Decimal | None = None

        for index in range(window, len(prices)):
            current_sum, invalid_count, exact_sum = self._slide_price_window_totals(
                prices[index].total,
                prices[index - window].total,
                current_sum,
                invalid_count,
                exact_sum,
            )
            if invalid_count:
                continue

            start_index = index - window + 1
            if lowest_sum is None:
                lowest_sum = current_sum
                lowest_index = start_index
                lowest_exact = exact_sum
                continue

            assert lowest_index is not None
            if math.isclose(current_sum, lowest_sum, rel_tol=1e-12, abs_tol=1e-12):
                better, exact_sum, lowest_exact = self._compare_close_price_windows(
                    prices, window, start_index, lowest_index, exact_sum, lowest_exact
                )
            else:
                better = current_sum < lowest_sum

            if better:
                lowest_sum = current_sum
                lowest_index = start_index
                lowest_exact = exact_sum

        if lowest_index is None:
            return None

        lowest_avg = (
            math.fsum(
                prices[position].total
                for position in range(lowest_index, lowest_index + window)
            )
            / window
        )
        return (
            lowest_avg,
            prices[lowest_index],
            prices[lowest_index + window - 1],
        )

    def _should_fire_lowest_price_event(self, today: date) -> bool:
        """Return True if the lowest-price event was not fired today."""
        return self._last_lowest_price_event != today

    def _mark_lowest_price_event_fired(self, today: date) -> None:
        """Mark the lowest-price event as fired for today."""
        self._last_lowest_price_event = today

    def _should_fire_lowest_4p_event(self, today: date) -> bool:
        """Return True if the lowest-4p event has not yet fired today."""
        return self._last_lowest_4p_event != today

    def _mark_lowest_4p_event_fired(self, today: date) -> None:
        """Mark the lowest-4p event as fired for today."""
        self._last_lowest_4p_event = today

    def _should_fire_lowest_16p_event(self, today: date) -> bool:
        """Return True if the lowest-16p event has not yet fired today."""
        return self._last_lowest_16p_event != today

    def _mark_lowest_16p_event_fired(self, today: date) -> None:
        """Mark the lowest-16p event as fired for today."""
        self._last_lowest_16p_event = today

    def _reconcile_resolution(self) -> None:
        """Ensure config and API state are consistent after refresh."""

        if not self._api_resolution_state:
            return

        if self.config_entry is None:
            return

        api_value = self._api_resolution_state.activeOption
        config_value = self.config_entry.options.get("resolution")

        # Only log drift — do NOT overwrite config automatically
        if api_value and config_value and api_value != config_value:
            upcoming_change = self._api_resolution_state.upcomingChange
            if upcoming_change == config_value:
                _LOGGER.debug(
                    "Resolution drift detected but expected due to pending change (config=%s api=%s upcoming=%s)",
                    config_value,
                    api_value,
                    upcoming_change,
                )
            else:
                _LOGGER.warning(
                    "Resolution drift detected (config=%s api=%s)",
                    config_value,
                    api_value,
                )

    def _selected_electricity_connection_id(self) -> str | None:
        """Read the selected connection from authoritative settings when available."""
        settings = getattr(self, "settings_coordinator", self)
        settings_data = settings.data
        user = settings_data.get(DATA_USER) if settings_data else None
        if user is not None:
            return _extract_electricity_connection_id(user)
        return self._connection_id

    async def _refresh_resolution_state_after_change(self, connection_id: str) -> None:
        """Update the published status after a successful resolution request."""
        state = await self._fetch_contract_price_resolution_state(connection_id)
        if (
            state is not None
            and self._selected_electricity_connection_id() == connection_id
        ):
            self._static_contract_price_resolution_state = state
            self.data[DATA_CONTRACT_PRICE_RESOLUTION_STATE] = state

    def _can_change_resolution(self) -> bool:
        """Check the selected connection and known change restrictions."""
        if not self._connection_id or self._price_contracts() == {"GAS"}:
            _LOGGER.error(
                "Cannot set resolution via API: electricity connection_id not available"
            )
            return False
        if self._resolution_change_pending:
            _LOGGER.warning("Cannot set resolution: a change is already pending")
            return False
        if (
            self._api_resolution_state is not None
            and not self._api_resolution_state.isChangeRequestPossible
        ):
            _LOGGER.warning(
                "Cannot set resolution via API: isChangeRequestPossible=False"
            )
            return False
        return True

    async def async_set_resolution(self, value: str) -> None:
        """Update resolution safely via mutation queue."""
        self._validate_resolution(value)
        if not self.api.is_authenticated:
            if self.config_entry is not None:
                self.hass.config_entries.async_update_entry(
                    self.config_entry,
                    options={**self.config_entry.options, "resolution": value},
                )
                _LOGGER.debug(
                    "Resolution saved to options (unauthenticated API): %s",
                    value,
                )
                # Retain compatible history while fetching the new resolution.
                self._clear_incompatible_resolution_prices()
                await self.async_request_refresh()
            return

        if not self._can_change_resolution():
            return

        requested_connection_id = self._connection_id
        requested_identity = self._price_request_identity()
        mutation_owner = (requested_identity, object())
        self._resolution_mutation = mutation_owner
        self._resolution_change_pending = True

        async def _mutation() -> None:
            try:
                if (
                    self._selected_electricity_connection_id()
                    != requested_connection_id
                ):
                    raise UpdateFailed(
                        "Electricity connection changed before the resolution request; retry"
                    )
                result = await self.async_api_call(
                    "contract_price_resolution_request_change",
                    self.api.contract_price_resolution_request_change,
                    requested_connection_id,
                    cast(Resolution, value),
                )
                if (
                    self._selected_electricity_connection_id()
                    != requested_connection_id
                ):
                    _LOGGER.warning(
                        "Electricity connection changed while a resolution request was "
                        "in flight; not applying the previous connection's response"
                    )
                    return

                if result is None:
                    raise UpdateFailed("Resolution change request failed: no response")

                if not result.success:
                    if result.reason == "CHANGE_NOT_POSSIBLE":
                        _LOGGER.warning(
                            "Resolution change not possible at this time "
                            "(contract does not allow changes or cooling-off period active)"
                        )
                        async_create(
                            self.hass,
                            message=(
                                "Resolution change is not possible at this time. "
                                "Your contract may not allow changes or a cooling-off period is active. "
                                f"Upcoming change: {self._api_resolution_state.upcomingChange if self._api_resolution_state else 'unknown'} "
                                f"(effective: {self._api_resolution_state.upcomingChangeEffectiveDate if self._api_resolution_state else 'unknown'})"
                            ),
                            title="Frank Energie - Resolution Change Failed",
                            notification_id="frank_energie_resolution_change_failed",
                        )
                        return  # not an error, just not allowed right now
                    raise UpdateFailed(
                        "Resolution change request failed: %s" % (result.reason)
                    )

                _LOGGER.info(
                    "Resolution change accepted (effective: %s)",
                    result.data.effectiveDate if result.data else "unknown",
                )

                if self.config_entry is None:
                    return

                if self.config_entry.options.get("resolution") != value:
                    self.hass.config_entries.async_update_entry(
                        self.config_entry,
                        options={**self.config_entry.options, "resolution": value},
                    )

                # Publish only a status verified for the current connection.
                try:
                    await self._refresh_resolution_state_after_change(
                        requested_connection_id
                    )
                except Exception as err:
                    _LOGGER.debug(
                        "Failed to re-fetch resolution state after successful change: %s",
                        err,
                    )

            finally:
                if self._resolution_mutation is mutation_owner:
                    self._resolution_mutation = None
                    self._resolution_change_pending = False

        await self._mutation_queue.add(_mutation)
        await self.async_request_refresh()

    @staticmethod
    def _validate_resolution(value: str) -> None:
        """Accept only the two contract price resolutions supported by Frank."""
        if value not in SUPPORTED_RESOLUTIONS:
            raise ValueError("Unsupported price resolution; choose PT15M or PT60M")

    @property
    def resolution(self) -> str:
        """Prefer a valid API resolution, then configuration, then the default.

        Normalize API values to uppercase for query and cache selection.
        Authentication and pending changes do not override an active API value.
        """
        settings_data = getattr(self, "settings_coordinator", self).data
        site = settings_data.get(DATA_DELIVERY_SITE) if settings_data else None
        if self.api.is_authenticated and known_site_contracts(site) == {"GAS"}:
            return "PT60M"
        if self.config_entry is None:
            return DEFAULT_RESOLUTION

        configured = self.config_entry.options.get("resolution", DEFAULT_RESOLUTION)

        if self._api_resolution_state is not None:
            active = self._api_resolution_state.activeOption
            if isinstance(active, str):
                normalized_active = active.upper()
                if normalized_active in SUPPORTED_RESOLUTIONS:
                    return normalized_active
            _LOGGER.debug(
                "Ignoring unsupported contract price resolution %r; using %s",
                active,
                configured,
            )

        if configured in SUPPORTED_RESOLUTIONS:
            return configured

        _LOGGER.debug(
            "Unsupported configured price resolution %r; falling back to %s",
            configured,
            DEFAULT_RESOLUTION,
        )
        return DEFAULT_RESOLUTION

    @property
    def api_resolution(self) -> str | None:
        """Resolution reported by API (read-only)."""
        return (
            self._api_resolution_state.activeOption
            if self._api_resolution_state
            else None
        )

    def _parse_vehicles(self, data: list[dict]) -> EnodeVehicles:
        vehicles_list = [EnodeVehicle(**vehicle_dict) for vehicle_dict in data]
        return EnodeVehicles(vehicles=vehicles_list)

    async def async_update_enode_charge_settings(
        self, device_id: str, is_vehicle: bool, mutations: dict[str, Any]
    ) -> bool:
        """Serialize charge settings mutations to avoid race conditions.

        The API requires all 13 fields to be present in the mutation payload.
        By serializing updates through the mutation queue, we ensure that
        concurrent interactions (e.g. from sliders and selects) read fresh
        local state and don't overwrite each other with stale values.
        """
        success = False

        async def _update() -> None:
            nonlocal success
            from .helpers import build_charge_settings_input

            # Fetch freshest local state
            if is_vehicle:
                enode_data = self.data.get(DATA_ENODE_VEHICLES)
                item = (
                    next((v for v in enode_data.vehicles if v.id == device_id), None)
                    if enode_data
                    else None
                )
            else:
                enode_data = self.data.get(DATA_ENODE_CHARGERS)
                item = (
                    next((c for c in enode_data.chargers if c.id == device_id), None)
                    if enode_data
                    else None
                )

            if not item or not item.charge_settings:
                _LOGGER.error(
                    "Cannot update charge settings: item %s not found or missing settings",
                    device_id,
                )
                return

            # Construct full payload from fresh state
            input_data = build_charge_settings_input(item.charge_settings)

            # Apply mutations
            for k, v in mutations.items():
                input_data[k] = v

            # Send to API
            try:
                if is_vehicle:
                    success = await self.async_api_call(
                        "enode_update_vehicle_charge_settings",
                        self.api.enode_update_vehicle_charge_settings,
                        input_data,
                    )
                else:
                    success = await self.async_api_call(
                        "enode_update_charger_charge_settings",
                        self.api.enode_update_charger_charge_settings,
                        input_data,
                    )
            except Exception:
                _LOGGER.exception("Failed to update charge settings for %s", device_id)
                success = False

            if success:
                # Update local cache memory optimistically
                key_map = {
                    "deadline": "deadline",
                    "isSmartChargingEnabled": "is_smart_charging_enabled",
                    "isSolarChargingEnabled": "is_solar_charging_enabled",
                    "minChargeLimit": "min_charge_limit",
                    "maxChargeLimit": "max_charge_limit",
                    "initialCharge": "initial_charge",
                    "hourMonday": "hour_monday",
                    "hourTuesday": "hour_tuesday",
                    "hourWednesday": "hour_wednesday",
                    "hourThursday": "hour_thursday",
                    "hourFriday": "hour_friday",
                    "hourSaturday": "hour_saturday",
                    "hourSunday": "hour_sunday",
                }
                for k, v in mutations.items():
                    if attr := key_map.get(k):
                        if attr == "deadline" and isinstance(v, str):
                            v = datetime.fromisoformat(v)
                        setattr(item.charge_settings, attr, v)

        await self._mutation_queue.add(_update)
        return success


class FrankEnergieSettingsCoordinator(FrankEnergieCoordinator):
    """Coordinator for user configuration and site settings."""

    def __init__(
        self, hass: HomeAssistant, config_entry: ConfigEntry, api: FrankEnergie
    ) -> None:
        """Initialize the settings coordinator."""
        super().__init__(hass, config_entry, api)
        self.site_trading_generation = 0
        self.site_trading_refresh_pending = False
        self.name = "Frank Energie settings coordinator"
        _LOGGER.debug("Initializing %s (country_code=%s)", self.name, self.country_code)
        self.update_interval = timedelta(
            hours=config_entry.options.get(
                CONF_INTERVAL_SETTINGS, DEFAULT_INTERVAL_SETTINGS
            )
        )

    async def _fetch_site_trading(self) -> SiteTrading | None:
        """Read optional enrollment once without discarding independent settings."""
        read = getattr(self.api, "user_smart_trading", None)
        if not callable(read):
            # The pinned 2026.12.16 SDK only supplies Me.smartTrading.
            return None
        site = self.site_reference
        if (
            not self.account_configured
            or not isinstance(site, str)
            or not site.strip()
            or self._should_skip_api_calls(datetime.now(UTC))
        ):
            return SiteTrading(site)
        try:
            async with asyncio.timeout(10):
                result = await self.async_api_call(
                    "user_smart_trading", read, site_reference=site
                )
            if site == self.site_reference:
                return SiteTrading.from_result(site, result)
        except AuthenticationRestored:
            return SiteTrading(site)
        except (AuthException, AuthRequiredException):
            raise
        except RateLimitException as err:
            if err.operation_name != "UserSmartTrading":
                raise
        except Exception as err:
            # Treat optional SDK transport/decoding failures as unavailable,
            # while the common handler preserves authentication and backoff.
            await self._handle_fetch_exceptions(err)
            _LOGGER.debug("Smart Trading status unavailable (%s)", type(err).__name__)
        return SiteTrading(site)

    async def _async_update_data(self) -> FrankEnergieData:
        """Fetch settings data."""
        now_utc = datetime.now(ZoneInfo("UTC"))
        if self._should_skip_api_calls(now_utc):
            _LOGGER.debug("Skipping settings fetch during maintenance window")
            if self.last_update_success:
                return self.data
            raise UpdateFailed("Maintenance window active")

        # Invalidate the previous enrollment before any provider await. A
        # failed or cancelled refresh cannot authorize a new site inventory.
        self.site_trading_generation += 1
        self.site_trading_refresh_pending = True
        try:
            user_sites, data_user = await asyncio.gather(
                self._fetch_user_sites(),
                self._fetch_user_data(),
            )
            result = _empty_data()
            result[DATA_USER] = data_user
            result[DATA_USER_SITES] = user_sites
            result[DATA_USER_SMART_TRADING] = await self._fetch_site_trading()
            if user_sites is not None and (site_reference := self.site_reference):
                result[DATA_DELIVERY_SITE] = next(
                    (
                        site
                        for site in user_sites.deliverySites
                        if isinstance(site, DeliverySite)
                        and site.reference == site_reference
                    ),
                    None,
                )
            contracts = known_site_contracts(result[DATA_DELIVERY_SITE]) or set()
            self.user_electricity_enabled = "ELECTRICITY" in contracts
            self.user_gas_enabled = "GAS" in contracts
            result[DATA_TOKEN_EXPIRES_AT] = self.api.token_expires_at
            result[DATA_REFRESH_TOKEN_EXPIRES_AT] = self.api.refresh_token_expires_at
            self.site_trading_refresh_pending = False
            return result
        except Exception as err:
            await self._handle_fetch_exceptions(err)
            raise UpdateFailed("Failed to fetch Frank Energie settings") from None


class FrankEnergiePriceCoordinator(FrankEnergieCoordinator):
    """Coordinator for energy prices and resolution state."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: FrankEnergie,
        settings_coordinator: FrankEnergieSettingsCoordinator,
    ) -> None:
        """Initialize the price coordinator."""
        super().__init__(hass, config_entry, api)
        self.name = "Frank Energie price coordinator"
        _LOGGER.debug("Initializing %s (country_code=%s)", self.name, self.country_code)
        self.settings_coordinator = settings_coordinator
        self.update_interval = None
        self.store = price_cache_store(hass, config_entry.entry_id)

        self._resolution_state_connection_id: str | None = None
        self._price_site_reference: str | None = self.site_reference

    def _discard_prices_for_identity_change(self) -> None:
        """Clear every reference to prices from a different selected site."""
        self._static_prices_today = None
        self._cached_prices = None
        self.cached_prices = None
        self.cached_prices_today = None
        if self.data is not None:
            self.data[DATA_ELECTRICITY] = None
            self.data[DATA_GAS] = None
        self.last_fetch_today = None
        self.cached_prices_tomorrow = None
        self.last_fetch_tomorrow = None

    def _clear_resolution_state(self) -> None:
        """Discard status that is not verified for the selected connection."""
        self._resolution_state_connection_id = None
        self._api_resolution_state = None
        self._static_contract_price_resolution_state = None
        self._resolution_change_pending = False
        self._resolution_mutation = None
        if self.data is not None:
            self.data[DATA_CONTRACT_PRICE_RESOLUTION_STATE] = None

    def _sync_connection_id(self) -> None:
        """Synchronize from selected-site settings without clearing on outages."""
        if self.site_reference != self._price_site_reference:
            self._price_site_reference = self.site_reference
            self._clear_resolution_state()
            self._discard_prices_for_identity_change()
        settings_data = self.settings_coordinator.data
        user_data = settings_data.get(DATA_USER) if settings_data else None
        if user_data is None:
            return

        connection_id = _extract_electricity_connection_id(user_data)
        if connection_id != self._connection_id:
            previous_connection_id = self._connection_id
            self._connection_id = connection_id
            self._clear_resolution_state()
            if previous_connection_id is not None:
                self._discard_prices_for_identity_change()

    def promote_tomorrow_prices(self) -> None:
        """Reject prices for a superseded site before midnight promotion."""
        self._sync_connection_id()
        super().promote_tomorrow_prices()

    def _price_request_identity(self) -> tuple[str | None, str | None]:
        """Synchronize account settings before comparing the price identity."""
        self._sync_connection_id()
        return super()._price_request_identity()

    def _cache_matches_selected_site(self, cached_data: dict[str, Any]) -> bool:
        """Accept disk prices bound to the selected site and energy market."""
        return (
            "site_reference" in cached_data
            and "connection_id" in cached_data
            and cached_data["site_reference"] == self.site_reference
            and cached_data["connection_id"] == self._connection_id
            and all(
                prices is None
                or (
                    isinstance(prices, dict)
                    and prices.get("energy_country", "NL")
                    == (self.country_code or "NL")
                )
                for prices in (
                    cached_data.get("prices_today"),
                    cached_data.get("prices_tomorrow"),
                )
            )
        )

    async def _refresh_resolution_state_after_change(self, connection_id: str) -> None:
        """Refresh published change status only for the selected connection."""
        self._sync_connection_id()
        if self._connection_id == connection_id:
            await self._refresh_current_resolution_state()

    async def _refresh_current_resolution_state(
        self,
    ) -> ContractPriceResolutionState | None:
        """Fetch current connection status and avoid reusing another site's state."""
        identity = self._price_request_identity()
        connection_id = identity[1]
        if connection_id is None:
            self._clear_resolution_state()
            return None

        state = await self._fetch_contract_price_resolution_state(connection_id)
        # Account settings may change while the API request is in flight.
        if self._price_request_identity() != identity:
            return None
        if state is None:
            # A failed fetch says nothing about the connection: keep a state
            # already verified for it, so the effective resolution can't flip.
            if self._resolution_state_connection_id != connection_id:
                self._clear_resolution_state()
            return None

        self._resolution_state_connection_id = connection_id
        self._static_contract_price_resolution_state = state
        if self.data is not None:
            self.data[DATA_CONTRACT_PRICE_RESOLUTION_STATE] = state
        return state

    async def async_set_resolution(self, value: str) -> None:
        """Validate change eligibility against this connection's current state."""
        self._validate_resolution(value)
        self._sync_connection_id()
        if (
            self.api.is_authenticated
            and self._connection_id is not None
            and self._price_contracts() != {"GAS"}
            and not self._resolution_change_pending
            and self._resolution_state_connection_id != self._connection_id
            and await self._refresh_current_resolution_state() is None
        ):
            raise UpdateFailed(
                "Cannot verify resolution change eligibility for the "
                "selected electricity connection; retry after the next refresh"
            )
        await super().async_set_resolution(value)

    def _parse_cached_data(self, cached_data: dict[str, Any]) -> None:
        """Parse cached data dictionary into coordinator state."""
        if prices_today_dict := cached_data.get("prices_today"):
            self._static_prices_today = _dict_to_market_prices(prices_today_dict)

        if prices_tomorrow_dict := cached_data.get("prices_tomorrow"):
            self.cached_prices_tomorrow = _dict_to_market_prices(prices_tomorrow_dict)

        if resolution_state_dict := cached_data.get("contract_price_resolution_state"):
            # A disk cache does not prove the connection still has these rights.
            self._resolution_state_connection_id = None
            data_contract_price_resolution_state = _dict_to_resolution_state(
                resolution_state_dict
            )
            self._static_contract_price_resolution_state = (
                data_contract_price_resolution_state
            )
            self._api_resolution_state = data_contract_price_resolution_state
            self._resolution_change_pending = (
                bool(data_contract_price_resolution_state.upcomingChange)
                if data_contract_price_resolution_state
                else False
            )

        if last_fetch_today_str := cached_data.get("last_fetch_today"):
            self.last_fetch_today = dt_util.parse_datetime(last_fetch_today_str)

        if last_fetch_tomorrow_str := cached_data.get("last_fetch_tomorrow"):
            self.last_fetch_tomorrow = dt_util.parse_datetime(last_fetch_tomorrow_str)

    async def _async_setup(self) -> bool:
        """Load cached prices into data before first refresh."""
        try:
            cached_data = await self.store.async_load()
            self._sync_connection_id()
            if not cached_data:
                return False

            if not self._cache_matches_selected_site(cached_data):
                _LOGGER.debug("Ignoring prices cached for another or unknown site")
                return False

            _LOGGER.debug("Loading cached prices from disk into coordinator data")

            self._parse_cached_data(cached_data)

            today_elec_count, today_gas_count = _price_counts(self._static_prices_today)
            tomorrow_elec_count, tomorrow_gas_count = _price_counts(
                self.cached_prices_tomorrow
            )
            _LOGGER.debug(
                "Loaded from disk: today electricity=%s gas=%s, "
                "tomorrow electricity=%s gas=%s",
                today_elec_count,
                today_gas_count,
                tomorrow_elec_count,
                tomorrow_gas_count,
            )

            cache = PricesTodayCache(
                prices_today=self._static_prices_today,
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
                data_contract_price_resolution_state=self._static_contract_price_resolution_state,
            )

            self.data = self._aggregate_data(
                cache,
                self.cached_prices_tomorrow,
                prefer_today=self._prefer_cached_today(),
            )
            self.cached_prices = self.data

            if not self._is_cache_resolution_valid():
                self._clear_incompatible_resolution_prices()
                return False

            return True

        except Exception as err:
            _LOGGER.warning(
                "Failed to load cached prices from disk: %s", err, exc_info=True
            )
        return False

    def _is_cache_resolution_valid(self) -> bool:
        """Check cached price intervals against the effective query resolution."""
        if not self._static_prices_today or not self.config_entry:
            return True

        price_series = self._static_prices_today.electricity
        if (
            self._price_contracts() == {"GAS"}
            or price_series is None
            or not price_series.all
        ):
            return True

        today = _amsterdam_date(dt_util.utcnow())
        start, end = helpers.price_date_window(today)
        current_resolutions = {
            int(
                (
                    price.date_till.astimezone(UTC) - price.date_from.astimezone(UTC)
                ).total_seconds()
                // 60
            )
            for price in price_series.all
            if start <= price.date_from.astimezone(UTC) < end
        }
        expected_res = 15 if self.resolution == "PT15M" else 60
        # Historical-only intervals cannot establish today's resolution.
        if current_resolutions and current_resolutions != {expected_res}:
            _LOGGER.debug(
                "Cache resolution (%s) differs from effective resolution (%s), invalidating cache",
                current_resolutions,
                expected_res,
            )
            return False

        return True

    def _is_cache_fresh(self, now_utc: datetime) -> bool:
        """Check if the loaded disk cache is fresh enough to skip API fetches."""
        if not self.last_fetch_today:
            return False

        if not self._is_cache_resolution_valid():
            return False

        now_local = now_utc.astimezone(ZoneInfo(TIMEZONE_AMSTERDAM))
        today = now_local.date()
        if _amsterdam_date(self.last_fetch_today) != today:
            return False

        if not self._prices_cover_date(
            self._static_prices_today,
            today,
            required_contracts=self._price_contracts(),
        ):
            _LOGGER.debug(
                "Cached today prices claim to be fetched today but hold no "
                "entries for %s — cache is not fresh",
                today,
            )
            return False

        if (
            self.last_fetch_tomorrow
            and _amsterdam_date(self.last_fetch_tomorrow) == today
        ):
            tomorrow = today + timedelta(days=1)
            if self._tomorrow_prices_complete(self.cached_prices_tomorrow, tomorrow):
                _LOGGER.debug(
                    "Cached tomorrow prices (fetched today) validated as "
                    "genuinely dated for %s — cache is fresh",
                    tomorrow,
                )
                return True
            _LOGGER.debug(
                "Cached tomorrow prices claim to be fetched today but are not "
                "actually dated for %s — cache is not fresh",
                tomorrow,
            )
            return False

        return now_local.time() < time(TOMORROW_PUBLICATION_HOUR_LOCAL, 0)

    async def async_config_entry_first_refresh(self) -> None:
        """Restore valid prices, then verify the selected connection's status."""
        self._sync_connection_id()
        cached_data_loaded = await self._async_setup()
        now_utc = dt_util.utcnow()

        if cached_data_loaded:
            cache_is_fresh = self._is_cache_fresh(now_utc)
            if (
                cache_is_fresh
                and self.api.is_authenticated
                and self._connection_id is not None
                and self._price_contracts() != {"GAS"}
                and not self._should_skip_api_calls(now_utc)
            ):
                await self._refresh_current_resolution_state()
            else:
                self._clear_resolution_state()

            if not self._is_cache_resolution_valid():
                self._clear_incompatible_resolution_prices()
                cached_data_loaded = False

        if not cached_data_loaded or not self._is_cache_fresh(dt_util.utcnow()):
            _LOGGER.debug("No fresh cache found, performing initial API fetch")
            await super().async_config_entry_first_refresh()
        else:
            _LOGGER.debug("Fresh cache loaded, skipping initial API fetch")

    def _adjust_update_interval(self, now_utc: datetime) -> None:
        """Adjust the coordinator update interval based on cache and publication state."""
        now_local = now_utc.astimezone(ZoneInfo(TIMEZONE_AMSTERDAM))
        today = now_local.date()
        tomorrow = today + timedelta(days=1)

        tomorrow_cache_valid = (
            self.cached_prices_tomorrow is not None
            and self.last_fetch_tomorrow is not None
            and _amsterdam_date(self.last_fetch_tomorrow) == today
            and self._tomorrow_prices_complete(
                self.cached_prices_tomorrow,
                tomorrow,
            )
        )

        if tomorrow_cache_valid:
            # Keep the coordinator alive as a safety fallback. The aligned
            # scheduler remains responsible for exact slot-boundary updates.
            new_interval = timedelta(minutes=15 if self.resolution == "PT15M" else 60)
        elif now_local.time() < time(TOMORROW_PUBLICATION_HOUR_LOCAL):
            # Keep a low-frequency fallback alive before publication.
            new_interval = timedelta(hours=1)
        elif now_local.time() < time(15, 0):
            # Poll frequently while tomorrow's prices are expected to become
            # available.
            new_interval = timedelta(minutes=5)
        elif now_local.time() < time(18, 0):
            new_interval = timedelta(minutes=15)
        else:
            new_interval = timedelta(minutes=DEFAULT_INTERVAL_PRICES)

        if self.update_interval == new_interval:
            return

        _LOGGER.debug(
            "Price coordinator update interval changed to %s",
            new_interval,
        )
        self.update_interval = new_interval

    def _prefer_cached_today(self) -> bool:
        """Prefer today when its recorded fetch is newer than tomorrow's."""
        return self.last_fetch_today is not None and (
            self.last_fetch_tomorrow is None
            or self.last_fetch_today > self.last_fetch_tomorrow
        )

    def _retained_today_history(
        self, previous: MarketPrices, today: date
    ) -> MarketPrices:
        """Leave intervals superseded by the newer tomorrow cache in that cache."""
        if self._price_fetch_used_cache or self._prefer_cached_today():
            return previous
        if self.last_fetch_tomorrow is not None and (
            _amsterdam_date(self.last_fetch_tomorrow) != today
        ):
            return previous
        tomorrow_prices = self._filter_tomorrow_prices(
            self.cached_prices_tomorrow, today + timedelta(days=1)
        )
        if tomorrow_prices is None or not self._compatible_price_markets(
            previous, tomorrow_prices
        ):
            return previous

        # A successful today fetch advances the timestamp for the whole cache.
        # Do not allow stale duplicates to gain priority on this or later polls.
        return replace(
            previous,
            electricity=self._without_price_overlaps(
                previous.electricity, tomorrow_prices.electricity
            ),
            gas=self._without_price_overlaps(previous.gas, tomorrow_prices.gas),
        )

    def _carry_forward_previous_day(
        self, new_prices: MarketPrices | None, today: date
    ) -> MarketPrices | None:
        """Keep bounded compatible history on every successful price refresh."""
        previous = self._static_prices_today
        if new_prices is None:
            return new_prices
        if previous is not None and not self._compatible_price_markets(
            previous, new_prices
        ):
            previous = None

        if previous is not None:
            previous = self._retained_today_history(previous, today)

        merged_electricity = self._merge_price_history(
            previous.electricity if previous else None, new_prices.electricity, today
        )
        merged_gas = self._merge_price_history(
            previous.gas if previous else None, new_prices.gas, today
        )
        if (
            merged_electricity is new_prices.electricity
            and merged_gas is new_prices.gas
        ):
            return new_prices
        return replace(new_prices, electricity=merged_electricity, gas=merged_gas)

    async def _use_cached_prices_on_fetch_failure(
        self, error: Exception, day: date, identity: tuple[str | None, str | None]
    ) -> MarketPrices:
        """Normalize typed failures before selecting a fresh compatible cache."""
        if not isinstance(error, RateLimitException):
            await self._handle_fetch_exceptions(error)
        elif _amsterdam_date(dt_util.utcnow()) != day:
            raise rate_limit_update_failed(error, self.update_interval) from error
        self._ensure_price_request_identity(identity)
        self._ensure_price_refresh_day(day)
        cached = self._static_prices_today
        if cached is not None and self._cached_prices_active(cached, dt_util.utcnow()):
            _LOGGER.warning(
                "Failed to fetch today prices, falling back to cached data: %s",
                error,
            )
            return cached
        if isinstance(error, RateLimitException):
            raise rate_limit_update_failed(error, self.update_interval) from error
        raise UpdateFailed(f"Failed to fetch today prices: {error}") from error

    def _invalidate_cache_on_resolution_change(self) -> None:
        """Drop cached price data only when its effective resolution changed."""
        if self._is_cache_resolution_valid():
            return
        _LOGGER.debug("Invalidating cached prices after an effective resolution change")
        self._clear_incompatible_resolution_prices()

    async def _get_today_prices(
        self,
        today: date,
        tomorrow: date,
        now_utc: datetime,
        required_contracts: set[str],
    ) -> MarketPrices | None:
        """Fetch today's prices if necessary, preserving live cache on failures."""
        cached = self._static_prices_today
        if (
            cached is not None
            and self.last_fetch_today is not None
            and _amsterdam_date(self.last_fetch_today) == today
            and self._prices_cover_date(
                cached, today, required_contracts=required_contracts
            )
        ):
            return cached

        identity = self._price_request_identity()
        try:
            fetched = await self._fetch_prices_with_fallback(
                today, tomorrow, use_fallback=True
            )
            self._ensure_price_request_identity(identity)
            self._ensure_price_refresh_day(today)
            prices_today = self._carry_forward_previous_day(fetched, today)
            self._update_today_prices(prices_today)
            if fetched is not None and not self._price_fetch_used_cache:
                self._fresh_today_prices = replace(
                    fetched,
                    electricity=self._price_data_after(fetched.electricity, today),
                    gas=self._price_data_after(fetched.gas, today),
                )
            if not self._price_fetch_used_cache and self._prices_cover_date(
                fetched, today, required_contracts=required_contracts
            ):
                self.last_fetch_today = now_utc
                self._today_prices_logged = True
            else:
                self.last_fetch_today = None
                self._today_prices_logged = False
                _LOGGER.warning(
                    "Today's prices for %s are incomplete or came from cache; "
                    "retrying on next refresh",
                    today,
                )
            return prices_today
        except (_PriceRefreshSuperseded, _PriceIdentitySuperseded):
            raise
        except Exception as err:
            return await self._use_cached_prices_on_fetch_failure(err, today, identity)

    async def _async_update_data(self) -> FrankEnergieData:
        """Fetch prices without publishing data superseded by midnight."""
        try:
            return await self._refresh_price_data()
        except _PriceIdentitySuperseded:
            self._discard_prices_for_identity_change()
            raise UpdateFailed(
                "Price refresh superseded by a site or connection change"
            ) from None
        except _PriceRefreshSuperseded:
            self.promote_tomorrow_prices()
            if self.data is not None and self._published_prices_active():
                return self.data
            raise UpdateFailed("Price refresh crossed local midnight") from None

    def _published_prices_active(self) -> bool:
        """Validate the published snapshot's active prices and resolution."""
        if self.data is None:
            return False
        now_utc = dt_util.utcnow()
        snapshot = MarketPrices(
            electricity=self.data.get(DATA_ELECTRICITY),
            gas=self.data.get(DATA_GAS),
            energy_country=self.country_code or "NL",
        )
        if not self._cached_prices_active(snapshot, now_utc):
            return False
        if "ELECTRICITY" not in self._price_contracts():
            return True
        electricity = snapshot.electricity
        if electricity is None:
            return False
        expected = timedelta(minutes=15 if self.resolution == "PT15M" else 60)
        return all(
            price.date_till.astimezone(UTC) - price.date_from.astimezone(UTC)
            == expected
            for price in electricity.all
            if price.contains_time(now_utc)
        )

    async def _refresh_price_data(self) -> FrankEnergieData:
        """Refresh the current Amsterdam-local day's price data."""
        self._fresh_today_prices = None
        self._fresh_tomorrow_prices = None
        now_utc = datetime.now(ZoneInfo("UTC"))
        today = now_utc.astimezone(ZoneInfo(TIMEZONE_AMSTERDAM)).date()
        tomorrow = today + timedelta(days=1)

        skip_api_calls = self._should_skip_api_calls(now_utc)
        identity = self._price_request_identity()
        required_contracts = self._price_contracts()
        self._reconcile_resolution()
        self._adjust_update_interval(now_utc)

        # Reset daily flags on new day
        if (
            self.last_fetch_today is None
            or _amsterdam_date(self.last_fetch_today) != today
        ):
            self._today_prices_logged = False

        if (
            self.last_fetch_tomorrow is None
            or _amsterdam_date(self.last_fetch_tomorrow) != today
        ):
            self._tomorrow_prices_logged = False

        if skip_api_calls:
            _LOGGER.debug("Skipping price API calls during maintenance window")
            if not self.last_update_success:
                raise UpdateFailed("Maintenance window active")
            prices_today = self._static_prices_today
            data_contract_price_resolution_state = (
                self._static_contract_price_resolution_state
            )
            prices_tomorrow = self.cached_prices_tomorrow
        else:
            # Verify the account's interval before reusing prices from the cache.
            # On transient errors, retain state verified for this connection.
            fetched_resolution_state = await self._refresh_current_resolution_state()
            self._ensure_price_request_identity(identity)
            self._ensure_price_refresh_day(today)
            data_contract_price_resolution_state = (
                fetched_resolution_state
                if fetched_resolution_state is not None
                else self._static_contract_price_resolution_state
            )
            self._invalidate_cache_on_resolution_change()

            prices_today = await self._get_today_prices(
                today, tomorrow, now_utc, required_contracts
            )
            self._ensure_price_request_identity(identity)
            self._ensure_price_refresh_day(today)

            prices_tomorrow = await self._refresh_tomorrow_cache(
                today, tomorrow, now_utc
            )
            self._ensure_price_request_identity(identity)
            self._ensure_price_refresh_day(today)

        result = self._assemble_price_result(
            prices_today, prices_tomorrow, data_contract_price_resolution_state
        )
        self._ensure_price_request_identity(identity)
        prices_today, prices_tomorrow = self._persist_live_price_precedence(
            prices_today, prices_tomorrow, result, tomorrow
        )
        self.cached_prices = result
        self._maybe_fire_lowest_price_event(prices_today, today, now_utc)
        self._maybe_fire_lowest_4p_event(prices_today, today, now_utc)
        self._maybe_fire_lowest_16p_event(prices_today, today, now_utc)
        if not skip_api_calls:
            await self._save_price_result(
                identity,
                prices_today,
                prices_tomorrow,
                data_contract_price_resolution_state,
            )
        self._ensure_price_request_identity(identity)
        self._ensure_price_refresh_day(today)
        return result

    def _assemble_price_result(
        self,
        prices_today: MarketPrices | None,
        prices_tomorrow: MarketPrices | None,
        data_contract_price_resolution_state: ContractPriceResolutionState | None,
    ) -> FrankEnergieData:
        """Assemble price data and settings for publication."""
        result = _empty_data()
        result[DATA_CONTRACT_PRICE_RESOLUTION_STATE] = (
            data_contract_price_resolution_state
        )

        cache = PricesTodayCache(
            prices_today=prices_today,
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
            data_contract_price_resolution_state=data_contract_price_resolution_state,
        )

        aggregated = self._aggregate_data(
            cache,
            prices_tomorrow,
            prefer_today=self._prefer_cached_today(),
            fresh_today=self._fresh_today_prices,
            fresh_tomorrow=self._fresh_tomorrow_prices,
        )
        result[DATA_ELECTRICITY] = aggregated.get(DATA_ELECTRICITY)
        result[DATA_GAS] = aggregated.get(DATA_GAS)

        if self.settings_coordinator.data:
            result[DATA_USER] = self.settings_coordinator.data.get(DATA_USER)
            result[DATA_USER_SITES] = self.settings_coordinator.data.get(
                DATA_USER_SITES
            )
            result[DATA_TOKEN_EXPIRES_AT] = self.settings_coordinator.data.get(
                DATA_TOKEN_EXPIRES_AT
            )
            result[DATA_REFRESH_TOKEN_EXPIRES_AT] = self.settings_coordinator.data.get(
                DATA_REFRESH_TOKEN_EXPIRES_AT
            )

        return result

    @classmethod
    def _source_price_winners(
        cls, source: PriceData | None, published: PriceData | None
    ) -> PriceData | None:
        """Keep whole published winners overlapping the original source."""
        if source is None or published is None or not source.all:
            return source

        source_ids = {id(price) for price in source.all}
        published_ids = {id(price) for price in published.all}
        if len(source_ids) == len(source.all) and source_ids <= published_ids:
            return source

        non_overlapping = cls._without_price_overlaps(published, source)
        unrelated_ids = (
            {id(price) for price in non_overlapping.all}
            if non_overlapping is not None
            else set()
        )
        reconciled = copy.copy(source)
        reconciled.price_data = [
            price for price in published.all if id(price) not in unrelated_ids
        ]
        durations = [
            int(
                (
                    price.date_till.astimezone(UTC) - price.date_from.astimezone(UTC)
                ).total_seconds()
                // 60
            )
            for price in reconciled.price_data
        ]
        positive_durations = [duration for duration in durations if duration > 0]
        if positive_durations and source.resolution_minutes not in positive_durations:
            reconciled.resolution_minutes = min(positive_durations)
        return reconciled

    @classmethod
    def _reconcile_price_source(
        cls, source: MarketPrices, published: FrankEnergieData
    ) -> MarketPrices:
        """Replace source overlaps with winners, without adding unrelated intervals."""
        electricity = cls._source_price_winners(
            source.electricity, published[DATA_ELECTRICITY]
        )
        gas = cls._source_price_winners(source.gas, published[DATA_GAS])
        if electricity is source.electricity and gas is source.gas:
            return source
        return replace(source, electricity=electricity, gas=gas)

    def _persist_live_price_precedence(
        self,
        prices_today: MarketPrices | None,
        prices_tomorrow: MarketPrices | None,
        published: FrankEnergieData,
        tomorrow: date,
    ) -> tuple[MarketPrices | None, MarketPrices | None]:
        """Retain the published interval winners in both compatible source caches."""
        if (
            (self._fresh_today_prices is None and self._fresh_tomorrow_prices is None)
            or prices_today is None
            or prices_tomorrow is None
            or not self._compatible_price_markets(prices_today, prices_tomorrow)
        ):
            return prices_today, prices_tomorrow

        resolved_today = self._reconcile_price_source(prices_today, published)
        resolved_tomorrow = self._reconcile_price_source(prices_tomorrow, published)
        if resolved_today is not prices_today:
            self._update_today_prices(resolved_today)
        if resolved_tomorrow is not prices_tomorrow:
            self.cached_prices_tomorrow = resolved_tomorrow
            if not self._tomorrow_prices_complete(resolved_tomorrow, tomorrow):
                self.last_fetch_tomorrow = None
        return resolved_today, resolved_tomorrow

    async def _save_price_result(
        self,
        identity: tuple[str | None, str | None],
        prices_today: MarketPrices | None,
        prices_tomorrow: MarketPrices | None,
        data_contract_price_resolution_state: ContractPriceResolutionState | None,
    ) -> None:
        """Persist the price result under the identity that fetched it."""
        self._ensure_price_request_identity(identity)
        try:
            await self.store.async_save(
                {
                    "site_reference": identity[0],
                    "connection_id": identity[1],
                    "prices_today": _market_prices_to_dict(prices_today)
                    if prices_today
                    else None,
                    "prices_tomorrow": _market_prices_to_dict(prices_tomorrow)
                    if prices_tomorrow
                    else None,
                    "contract_price_resolution_state": _resolution_state_to_dict(
                        data_contract_price_resolution_state
                    )
                    if data_contract_price_resolution_state
                    else None,
                    "last_fetch_today": self.last_fetch_today.isoformat()
                    if self.last_fetch_today
                    else None,
                    "last_fetch_tomorrow": self.last_fetch_tomorrow.isoformat()
                    if self.last_fetch_tomorrow
                    else None,
                }
            )
        except Exception as err:
            _LOGGER.warning(
                "Failed to save prices to disk cache: %s", err, exc_info=True
            )


class FrankEnergieBatteryCoordinator(FrankEnergieCoordinator):
    """Coordinator for smart battery data."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: FrankEnergie,
        settings_coordinator: FrankEnergieSettingsCoordinator,
    ) -> None:
        """Initialize the battery coordinator."""
        super().__init__(hass, config_entry, api)
        self.name = "Frank Energie battery coordinator"
        _LOGGER.debug("Initializing %s (country_code=%s)", self.name, self.country_code)
        self.settings_coordinator = settings_coordinator
        self.update_interval = timedelta(
            minutes=config_entry.options.get(
                CONF_INTERVAL_BATTERIES, DEFAULT_INTERVAL_BATTERIES
            )
        )
        # Last known ``smartBatterySettings`` per battery, when each was fetched,
        # when a failed or empty request may be retried, and how often each was
        # invalidated, so a request that overlaps a change is not marked fresh.
        self._battery_settings: dict[str, object] = {}
        self._battery_settings_fetched_at: dict[str, datetime] = {}
        self._battery_settings_retry_after: dict[str, datetime] = {}
        self._battery_settings_generation: dict[str, int] = {}
        # Per-battery request numbers: the last one issued and the last one
        # recorded, so an older response can never overwrite a newer one.
        self._battery_settings_requested: dict[str, int] = {}
        self._battery_settings_recorded: dict[str, int] = {}
        self._battery_steering: dict[str, _BatterySteering] = {}

    async def async_update_battery_settings(
        self, battery_id: str, settings: dict[str, object]
    ) -> bool:
        """Send a smart battery setting change through the mutation queue.

        Changes are serialized, so overlapping changes are applied in the order
        they were requested and the last requested value wins. A successful
        change invalidates the battery's settings before the next queued change
        starts, then requests a refresh to show the pending change.
        """
        outcome: list[bool] = []

        async def _update() -> None:
            """Send this queued change once and invalidate its cached settings."""
            applied = bool(
                await self.async_api_call(
                    "smart_battery_update_settings",
                    self.api.smart_battery_update_settings,
                    battery_id,
                    settings,
                )
            )
            if applied:
                self.invalidate_battery_settings(battery_id)
            outcome.append(applied)

        await self._mutation_queue.add(_update)
        success = bool(outcome and outcome[0])
        if success:
            await self.async_request_refresh()
        return success

    def invalidate_battery_settings(self, battery_id: str) -> None:
        """Withdraw stale estimates immediately and refetch settings next poll."""
        self._battery_settings_fetched_at.pop(battery_id, None)
        self._battery_settings_retry_after.pop(battery_id, None)
        self._battery_settings_generation[battery_id] = (
            self._battery_settings_generation.get(battery_id, 0) + 1
        )
        # A debounced refresh or the maintenance window can keep the published
        # snapshot alive. Invalidate only the changed battery's freshness.
        published = self.data.get(DATA_BATTERY_SETTINGS_FETCHED_AT)
        if published and battery_id in published:
            timestamps = published.copy()
            del timestamps[battery_id]
            updated = self.data.copy()
            updated[DATA_BATTERY_SETTINGS_FETCHED_AT] = timestamps
            self.data = updated
            self.async_update_listeners()

    def _battery_settings_are_fresh(self, battery_id: str, now: datetime) -> bool:
        """Skip requests while settings are fresh or a retry cooldown is active."""
        retry_after = self._battery_settings_retry_after.get(battery_id)
        if retry_after is not None:
            return now < retry_after

        fetched_at = self._battery_settings_fetched_at.get(battery_id)
        return (
            battery_id in self._battery_settings
            and fetched_at is not None
            and now - fetched_at < BATTERY_SETTINGS_REFRESH_INTERVAL
        )

    async def _fetch_battery_settings(
        self, battery: SmartBattery, now: datetime
    ) -> tuple[bool, object | None, timedelta | None]:
        """Fetch the adjustable settings and allowed options of one smart battery.

        Returns ``(fetched, settings, retry_delay)``. ``fetched`` is False when
        the settings are still fresh (see ``BATTERY_SETTINGS_REFRESH_INTERVAL``
        and ``invalidate_battery_settings``), when the request failed, and on
        library releases without ``smart_battery_settings``, where the battery
        entities keep their static option lists. ``retry_delay`` is set when
        the request did not produce settings. The library returns None both
        for a battery without settings and for GraphQL errors or malformed
        responses, so None keeps the known settings and is retried at the
        normal refresh interval. Only authentication failures propagate: the
        settings only refine which options the entities offer, so they must
        never fail the battery update.
        """
        if not hasattr(self.api, "smart_battery_settings"):
            return False, None, None
        if self._battery_settings_are_fresh(battery.id, now):
            return False, None, None

        try:
            settings = await self.async_api_call(
                "smart_battery_settings", self.api.smart_battery_settings, battery.id
            )
        except (
            AuthException,
            AuthRequiredException,
            ConfigEntryAuthFailed,
            UpdateFailed,
        ):
            raise
        except Exception as err:
            if isinstance(err, RequestException) and str(err) in {
                "user-error:auth-not-authorised",
                "user-error:auth-required",
            }:
                raise
            # Deliberately not ``_handle_dynamic_fetch_error``: it re-raises
            # network errors on the first refresh, and settings must never fail
            # the update.
            retry_delay = BATTERY_SETTINGS_FAILURE_RETRY_INTERVAL
            retry_after = getattr(err, "retry_after", None)
            if (
                isinstance(err, RequestException)
                and isinstance(retry_after, int | float)
                and not isinstance(retry_after, bool)
                and math.isfinite(retry_after)
                and retry_after > 0
            ):
                # New clients have a rate-limit error; older pinned clients do
                # not export that class. Respect a bounded Retry-After hint.
                retry_delay = max(
                    retry_delay, timedelta(seconds=min(retry_after, 86400))
                )

            # Upstream error messages can contain private account data.
            _LOGGER.debug(
                "Failed to fetch battery settings (%s)",
                type(err).__name__,
            )
            return False, None, retry_delay

        if settings is None:
            return False, None, BATTERY_SETTINGS_REFRESH_INTERVAL
        return True, settings, None

    async def _fetch_battery_details_and_observe(
        self, battery: SmartBattery, position: int | None
    ) -> SmartBatteryDetails | None:
        """Observe a detail summary at receipt, independently of sibling requests."""
        details = await self._fetch_battery_details(battery)
        summary = details.smart_battery_summary if details is not None else None
        if position is not None and isinstance(summary, SmartBatterySummary):
            self._observe_battery_summary(
                battery.id, summary, datetime.now(UTC), position
            )
        return details

    async def _fetch_battery_data(
        self,
        battery: SmartBattery,
        start_date: date,
        tomorrow: date,
        now: datetime,
        position: int | None,
    ) -> tuple[
        SmartBatteryDetails | None,
        SmartBatterySessions | None,
        tuple[bool, object | None, timedelta | None],
    ]:
        """Fetch details, sessions and settings for one smart battery concurrently."""
        tasks = (
            asyncio.create_task(
                self._fetch_battery_details_and_observe(battery, position)
            ),
            asyncio.create_task(
                self._fetch_battery_sessions(battery, start_date, tomorrow)
            ),
            asyncio.create_task(self._fetch_battery_settings(battery, now)),
        )
        try:
            return await asyncio.gather(*tasks)
        finally:
            await self._drain_battery_tasks(tasks)

    @staticmethod
    async def _drain_battery_tasks(tasks: tuple[asyncio.Task[object], ...]) -> None:
        """Cancel and await siblings before restoring any failed poll state."""
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _record_battery_settings(
        self,
        battery_id: str,
        fetched: bool,
        settings: object | None,
        request: tuple[int, int],
        now: datetime,
        retry_delay: timedelta | None,
    ) -> object | None:
        """Keep valid settings and guard both success and retry timestamps.

        Generation and request ordering prevent an older response from changing
        the cache or its cooldown after an overlapping mutation or newer fetch.
        A request without settings keeps the last known settings and schedules
        a retry after ``retry_delay``.
        """
        generation, request_number = request
        current = self._battery_settings_generation.get(battery_id, 0) == generation
        newest = request_number > self._battery_settings_recorded.get(battery_id, 0)
        if current and newest:
            if retry_delay is not None:
                self._battery_settings_retry_after[battery_id] = now + retry_delay
                self._battery_settings_recorded[battery_id] = request_number
            elif fetched:
                self._battery_settings[battery_id] = settings
                self._battery_settings_recorded[battery_id] = request_number
                self._battery_settings_fetched_at[battery_id] = now
                self._battery_settings_retry_after.pop(battery_id, None)

        return self._battery_settings.get(battery_id)

    def _start_battery_settings_request(self, battery_id: str) -> tuple[int, int]:
        """Return the battery's generation and a new, increasing request number."""
        request_number = self._battery_settings_requested.get(battery_id, 0) + 1
        self._battery_settings_requested[battery_id] = request_number
        return (self._battery_settings_generation.get(battery_id, 0), request_number)

    async def _get_battery_data(
        self,
        data_smart_batteries: SmartBatteries | None,
        start_date: date,
        tomorrow: date,
        positions: dict[str, int],
        inventory_is_current: Callable[[], bool] | None = None,
    ) -> tuple[
        list[SmartBatteryDetails], list[SmartBatterySessions], dict[str, object]
    ]:
        """Fetch details, sessions and settings for all smart batteries concurrently.

        Fetched settings and their timestamps are only recorded once every
        battery's requests completed and inventory authorization is current.
        A result is only marked fresh when the battery was not invalidated
        while it was in flight. Batteries whose
        settings were not refetched keep their last known settings, including
        batteries that were briefly missing from the battery list.
        """
        details_list: list[SmartBatteryDetails] = []
        sessions_list: list[SmartBatterySessions] = []
        settings_by_battery: dict[str, object] = {}

        batteries = [
            battery
            for battery in (
                data_smart_batteries.batteries if data_smart_batteries else []
            )
            if battery and battery.id
        ]
        if not batteries:
            _LOGGER.debug("No smart batteries found")
            return details_list, sessions_list, settings_by_battery

        now = datetime.now(UTC)
        requests = {
            battery.id: self._start_battery_settings_request(battery.id)
            for battery in batteries
        }
        tasks = tuple(
            asyncio.create_task(
                self._fetch_battery_data(
                    battery, start_date, tomorrow, now, positions.get(battery.id)
                )
            )
            for battery in batteries
        )
        try:
            results = await asyncio.gather(*tasks)
        finally:
            await self._drain_battery_tasks(tasks)

        # No await between checking authorization and recording the settings,
        # so rejected inventory cannot refresh shared cache entries or cooldowns.
        if inventory_is_current is not None and not inventory_is_current():
            raise UpdateFailed(
                "Smart Trading enrollment changed during battery refresh"
            )
        for battery, (details, sessions, (fetched, settings, retry_delay)) in zip(
            batteries, results
        ):
            if details:
                details_list.append(details)
            if sessions is not None:
                sessions_list.append(sessions)
            known = self._record_battery_settings(
                battery.id, fetched, settings, requests[battery.id], now, retry_delay
            )
            if known is not None:
                settings_by_battery[battery.id] = known

        return details_list, sessions_list, settings_by_battery

    def _observe_battery_summary(
        self,
        battery_id: str,
        summary: SmartBatterySummary,
        received_at: datetime,
        position: int,
    ) -> None:
        """Apply provider ordering to a summary received from either endpoint."""
        steering = self._battery_steering.setdefault(battery_id, _BatterySteering())
        steering.observe(summary, received_at, position)
        if (
            steering.current == SmartBatteryStatus.UNKNOWN
            and steering.reported is not None
            and summary.last_known_status == SmartBatteryStatus.UNKNOWN
        ):
            _LOGGER.debug(
                "Battery %d: status not reported, last reported %s seen %s ago",
                position,
                steering.reported.status,
                _whole_seconds(received_at - steering.reported.seen_at),
            )

    def _observe_battery_inventory(
        self, inventory: SmartBatteries | None, received_at: datetime
    ) -> dict[str, int]:
        """Observe the verified inventory before detail requests can replace summaries."""
        present = validated_inventory_ids("batteries", inventory)
        if inventory is None or present is None:
            return {}
        for removed in self._battery_steering.keys() - present:
            del self._battery_steering[removed]

        positions = {}
        for position, battery in enumerate(inventory.batteries, 1):
            positions[battery.id] = position
            if battery.summary is not None:
                self._observe_battery_summary(
                    battery.id, battery.summary, received_at, position
                )
        return positions

    def _resolve_battery_statuses(
        self, inventory: SmartBatteries | None, positions: dict[str, int]
    ) -> tuple[dict[str, SmartBatteryStatus], dict[str, ReportedBatteryStatus]]:
        """Build this poll's states and visible history from accepted observations."""
        if inventory is None or not positions:
            return {}, {}

        states: dict[str, SmartBatteryStatus] = {}
        history: dict[str, ReportedBatteryStatus] = {}
        for battery in inventory.batteries:
            if not isinstance(battery.summary, SmartBatterySummary):
                continue
            steering = self._battery_steering[battery.id]
            states[battery.id] = steering.current
            if (
                steering.current == SmartBatteryStatus.UNKNOWN
                and steering.reported is not None
            ):
                history[battery.id] = steering.reported
        return states, history

    def _site_trading_is_current(
        self, site: str | None, trading: SiteTrading, generation: int
    ) -> bool:
        """Check that the enrollment authorizing an inventory has not changed."""
        settings = self.settings_coordinator
        return (
            site == self.site_reference
            and settings.last_update_success
            and not settings.site_trading_refresh_pending
            and settings.site_trading_generation == generation
            and (settings.data or {}).get(DATA_USER_SMART_TRADING) == trading
        )

    async def _fetch_enrolled_batteries(
        self, site: str | None, trading: SiteTrading | None, generation: int
    ) -> SmartBatteries | None:
        """Preserve legacy independence; require current site activation otherwise."""
        settings = self.settings_coordinator
        if trading is None:
            if callable(getattr(self.api, "user_smart_trading", None)):
                return None
            enabled = self._is_smart_trading_enabled(
                (settings.data or {}).get(DATA_USER)
            )
            return await self._fetch_smart_batteries(enabled)
        if not site or trading.site_reference != site or trading.activated is not True:
            return None
        if not self._site_trading_is_current(site, trading, generation):
            return None
        inventory = await self._fetch_smart_batteries(True, site_reference=site)
        return (
            inventory
            if self._site_trading_is_current(site, trading, generation)
            else None
        )

    async def _async_update_data(self) -> FrankEnergieData:
        """Fetch live battery resources and publish the accepted steering observations."""
        self.verified_inventory_ids = None
        now_utc = datetime.now(ZoneInfo("UTC"))
        if self._should_skip_api_calls(now_utc):
            if self.last_update_success:
                return self.data
            raise UpdateFailed("Maintenance window active")

        today = now_utc.astimezone(ZoneInfo(TIMEZONE_AMSTERDAM)).date()
        tomorrow = today + timedelta(days=1)
        start_date = today - timedelta(days=1)

        previous_steering = {
            key: replace(value) for key, value in self._battery_steering.items()
        }
        published = False
        try:
            site = self.site_reference
            settings = self.settings_coordinator
            trading = (settings.data or {}).get(DATA_USER_SMART_TRADING)
            generation = settings.site_trading_generation
            fetched = await self._fetch_enrolled_batteries(site, trading, generation)
            status_seen_at = datetime.now(ZoneInfo("UTC"))
            data_smart_batteries = _typed_battery_inventory(fetched)
            positions = self._observe_battery_inventory(
                data_smart_batteries, status_seen_at
            )

            (
                data_smart_battery_details,
                data_smart_battery_sessions,
                data_smart_battery_settings,
            ) = await self._get_battery_data(
                data_smart_batteries,
                start_date,
                tomorrow,
                positions,
                (
                    lambda: (
                        self._site_trading_is_current(site, trading, generation)
                        if trading is not None
                        else True
                    )
                ),
            )

            if data_smart_batteries and data_smart_batteries.batteries:
                self.update_interval = timedelta(
                    minutes=self.config_entry.options.get(
                        CONF_INTERVAL_BATTERIES, DEFAULT_INTERVAL_BATTERIES
                    )
                )
            else:
                self.update_interval = timedelta(
                    minutes=self.config_entry.options.get(CONF_INTERVAL_BATTERIES, 15)
                )

            result = _empty_data()
            if self.settings_coordinator.data:
                result[DATA_USER] = self.settings_coordinator.data.get(DATA_USER)
                result[DATA_USER_SITES] = self.settings_coordinator.data.get(
                    DATA_USER_SITES
                )
            result[DATA_BATTERIES] = data_smart_batteries
            result[DATA_BATTERY_DETAILS] = data_smart_battery_details
            result[DATA_BATTERY_SESSIONS] = data_smart_battery_sessions
            result[DATA_BATTERY_SETTINGS] = data_smart_battery_settings
            result[DATA_BATTERY_SETTINGS_FETCHED_AT] = {
                battery_id: self._battery_settings_fetched_at[battery_id]
                for battery_id in positions
                if battery_id in self._battery_settings_fetched_at
                and battery_id in data_smart_battery_settings
            }
            (
                result[DATA_BATTERY_STEERING_STATES],
                result[DATA_BATTERY_STATUS_HISTORY],
            ) = self._resolve_battery_statuses(data_smart_batteries, positions)
            self._process_device_inventory("battery", data_smart_batteries)
            published = True
            return result
        except Exception as err:
            await self._handle_fetch_exceptions(err)
            raise UpdateFailed("Failed to fetch battery data") from None
        finally:
            if not published:
                self._battery_steering = previous_steering


class FrankEnergieChargerCoordinator(FrankEnergieCoordinator):
    """Coordinator for EV charger data."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: FrankEnergie,
        settings_coordinator: FrankEnergieSettingsCoordinator,
    ) -> None:
        """Initialize the charger coordinator."""
        super().__init__(hass, config_entry, api)
        self.name = "Frank Energie charger coordinator"
        _LOGGER.debug("Initializing %s (country_code=%s)", self.name, self.country_code)
        self.settings_coordinator = settings_coordinator
        self.update_interval = timedelta(
            minutes=config_entry.options.get(
                CONF_INTERVAL_CHARGERS, DEFAULT_INTERVAL_CHARGERS
            )
        )

    async def _async_update_data(self) -> FrankEnergieData:
        """Fetch charger data."""
        self.verified_inventory_ids = None
        now_utc = datetime.now(ZoneInfo("UTC"))
        if self._should_skip_api_calls(now_utc):
            if self.last_update_success:
                return self.data
            raise UpdateFailed("Maintenance window active")

        start_date = now_utc.astimezone(
            ZoneInfo(TIMEZONE_AMSTERDAM)
        ).date() - timedelta(days=1)

        user_data = self.settings_coordinator.data.get(DATA_USER)
        is_smart_charging = self._is_smart_charging_enabled(user_data)

        try:
            data_enode_chargers = await self._fetch_enode_chargers(
                start_date, is_smart_charging
            )

            has_active_charger = False
            if data_enode_chargers and data_enode_chargers.chargers:
                for charger in data_enode_chargers.chargers:
                    if charger.charge_state and charger.charge_state.is_charging:
                        has_active_charger = True
                        break

            if has_active_charger:
                self.update_interval = timedelta(minutes=2)
            else:
                self.update_interval = timedelta(
                    minutes=self.config_entry.options.get(
                        CONF_INTERVAL_CHARGERS, DEFAULT_INTERVAL_CHARGERS
                    )
                )

            result = _empty_data()
            if self.settings_coordinator.data:
                result[DATA_USER] = self.settings_coordinator.data.get(DATA_USER)
                result[DATA_USER_SITES] = self.settings_coordinator.data.get(
                    DATA_USER_SITES
                )
            result[DATA_ENODE_CHARGERS] = data_enode_chargers
            self._process_device_inventory("charger", data_enode_chargers)
            return result
        except Exception as err:
            await self._handle_fetch_exceptions(err)
            raise UpdateFailed(f"Failed to fetch charger data: {err}") from err


class FrankEnergiePVCoordinator(FrankEnergieCoordinator):
    """Coordinator for smart PV data."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: FrankEnergie,
        settings_coordinator: FrankEnergieSettingsCoordinator,
    ) -> None:
        """Initialize the PV coordinator."""
        super().__init__(hass, config_entry, api)
        self.name = "Frank Energie PV coordinator"
        _LOGGER.debug("Initializing %s (country_code=%s)", self.name, self.country_code)
        self.settings_coordinator = settings_coordinator
        self.update_interval = timedelta(
            minutes=config_entry.options.get(CONF_INTERVAL_PV, DEFAULT_INTERVAL_PV)
        )

    async def _async_update_data(self) -> FrankEnergieData:
        """Fetch PV data and validate freshly retrieved physical system IDs."""
        self.verified_inventory_ids = None
        now_utc = datetime.now(ZoneInfo("UTC"))
        if self._should_skip_api_calls(now_utc):
            if self.last_update_success:
                return self.data
            raise UpdateFailed("Maintenance window active")

        today = now_utc.astimezone(ZoneInfo(TIMEZONE_AMSTERDAM)).date()
        if (
            self.last_fetch_today is None
            or _amsterdam_date(self.last_fetch_today) != today
        ):
            self._has_pv_systems = None
        self.last_fetch_today = now_utc

        try:
            data_pv_systems, feed_in_result = await asyncio.gather(
                self._fetch_smart_pv_systems(),
                self._fetch_user_smart_feed_in(),
            )
            data_user_smart_feed_in, feed_in_fetched = feed_in_result

            data_pv_summary = {}
            if data_pv_systems and data_pv_systems.systems:
                systems = [s for s in data_pv_systems.systems if s]
                pv_tasks = [
                    self._fetch_smart_pv_summary(system.id) for system in systems
                ]
                pv_summaries = await asyncio.gather(*pv_tasks)
                for system, summary in zip(systems, pv_summaries):
                    if summary:
                        data_pv_summary[system.id] = summary

            if data_pv_systems and data_pv_systems.systems:
                self.update_interval = timedelta(
                    minutes=self.config_entry.options.get(
                        CONF_INTERVAL_PV, DEFAULT_INTERVAL_PV
                    )
                )
            else:
                self.update_interval = timedelta(
                    minutes=self.config_entry.options.get(CONF_INTERVAL_PV, 15)
                )

            result = _empty_data()
            if self.settings_coordinator.data:
                result[DATA_USER] = self.settings_coordinator.data.get(DATA_USER)
                result[DATA_USER_SITES] = self.settings_coordinator.data.get(
                    DATA_USER_SITES
                )
            result[DATA_PV_SYSTEMS] = data_pv_systems
            self._process_device_inventory("pv", data_pv_systems)
            result[DATA_PV_SUMMARY] = data_pv_summary
            result[DATA_USER_SMART_FEED_IN] = data_user_smart_feed_in
            result[DATA_USER_SMART_FEED_IN_FETCHED] = feed_in_fetched
            return result
        except Exception as err:
            await self._handle_fetch_exceptions(err)
            raise UpdateFailed(f"Failed to fetch PV data: {err}") from err


class FrankEnergieVehicleCoordinator(FrankEnergieCoordinator):
    """Coordinator for EV vehicles."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: FrankEnergie,
        settings_coordinator: FrankEnergieSettingsCoordinator,
    ) -> None:
        """Initialize the vehicle coordinator."""
        super().__init__(hass, config_entry, api)
        self.name = "Frank Energie vehicle coordinator"
        _LOGGER.debug("Initializing %s (country_code=%s)", self.name, self.country_code)
        self.settings_coordinator = settings_coordinator
        self.update_interval = timedelta(
            minutes=config_entry.options.get(
                CONF_INTERVAL_VEHICLES, DEFAULT_INTERVAL_VEHICLES
            )
        )

    async def _async_update_data(self) -> FrankEnergieData:
        """Fetch vehicle data."""
        self.verified_inventory_ids = None
        now_utc = datetime.now(ZoneInfo("UTC"))
        if self._should_skip_api_calls(now_utc):
            _LOGGER.debug("Skipping vehicle fetch during maintenance window")
            if self.last_update_success:
                return self.data
            raise UpdateFailed("Maintenance window active")

        user_data = self.settings_coordinator.data.get(DATA_USER)
        is_smart_charging = self._is_smart_charging_enabled(user_data)

        try:
            enode_vehicles = await self._fetch_enode_vehicles(is_smart_charging)

            is_active = False
            if enode_vehicles and enode_vehicles.vehicles:
                for vehicle in enode_vehicles.vehicles:
                    if vehicle.is_reachable or (
                        vehicle.charge_state
                        and (
                            vehicle.charge_state.is_charging
                            or vehicle.charge_state.is_plugged_in
                        )
                    ):
                        is_active = True
                        break

            if is_active:
                self.update_interval = timedelta(minutes=1)
            else:
                self.update_interval = timedelta(
                    minutes=self.config_entry.options.get(
                        CONF_INTERVAL_VEHICLES, DEFAULT_INTERVAL_VEHICLES
                    )
                )

            result = _empty_data()
            if self.settings_coordinator.data:
                result[DATA_USER] = self.settings_coordinator.data.get(DATA_USER)
                result[DATA_USER_SITES] = self.settings_coordinator.data.get(
                    DATA_USER_SITES
                )
            result[DATA_ENODE_VEHICLES] = enode_vehicles
            self._process_device_inventory("vehicle", enode_vehicles)
            return result
        except Exception as err:
            await self._handle_fetch_exceptions(err)
            raise UpdateFailed(f"Failed to fetch vehicle data: {err}") from err


@dataclass(frozen=True, slots=True)
class AnnualUsage:
    """Pair a shared result with the billing snapshot from before the SDK call."""

    usage: PeriodUsageAndCosts | None
    stamp: InsightYear | None


@dataclass(slots=True)
class _YearCall:
    """Track active consumers so a cancelled refresh cannot cancel another one."""

    task: asyncio.Task[PeriodUsageAndCosts | None]
    stamp: InsightYear | None
    consumers: int = 0


class FrankEnergieStatisticsCoordinator(FrankEnergieCoordinator):
    """Coordinator for monthly statistics and usage, independent of invoices."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: FrankEnergie,
        settings_coordinator: FrankEnergieSettingsCoordinator,
    ) -> None:
        """Initialize the statistics coordinator."""
        super().__init__(hass, config_entry, api)
        self.name = "Frank Energie statistics coordinator"
        self._month_summary_site_reference: str | None = None
        self._month_insights_site_reference: str | None = None
        self._month_insights_period: str | None = None
        self._usage_lock = asyncio.Lock()
        self._last_daily_fetch: tuple[str, date] | None = None
        self.insight_year: InsightYear | None = None
        self._year_requests: dict[tuple[str, str], _YearCall] = {}
        _LOGGER.debug("Initializing %s (country_code=%s)", self.name, self.country_code)
        self.settings_coordinator = settings_coordinator
        self.update_interval = timedelta(
            minutes=config_entry.options.get(
                CONF_INTERVAL_STATISTICS, DEFAULT_INTERVAL_STATISTICS
            )
        )

    def _owns_usage_site(self, site: str) -> bool:
        """Reject a superseded coordinator or a selection changed during a fetch."""
        runtime = getattr(self.config_entry, "runtime_data", None)
        return (
            self.site_reference == site
            and getattr(runtime, "statistics_coordinator", None) is self
        )

    def _mark_usage_delay(
        self, pending: dict[date, datetime], site: str, error: RateLimitException
    ) -> datetime:
        """Track local dates that may pass without a poll during an optional call's limit."""
        now = datetime.now(UTC)
        delay = error.retry_after
        if delay is None or not math.isfinite(delay) or delay <= 0:
            return now
        # Bound local bookkeeping for malformed or extreme Retry-After headers.
        # The API client's actual provider deadline is never shortened here.
        deadline = now + timedelta(
            seconds=min(delay, timedelta(days=366).total_seconds())
        )
        zone = ZoneInfo(TIMEZONE_AMSTERDAM)
        day = now.astimezone(zone).date() - timedelta(days=1)
        if self._last_daily_fetch == (site, day):
            day += timedelta(days=1)
        until = deadline.astimezone(zone).date()
        while day < until:
            pending[day] = max(pending.get(day, deadline), deadline)
            day += timedelta(days=1)
        return deadline

    async def async_note_usage_cooldown(
        self, site: str, error: RateLimitException
    ) -> None:
        """Remember dates at the source of a history limit, even if polling stops."""
        if "recorder" not in self.hass.config.components or not self._owns_usage_site(
            site
        ):
            return
        from .usage_statistics import async_deferred_usage_days, async_save_usage_days

        pending = await async_deferred_usage_days(self.hass, self.config_entry, site)
        if not self._owns_usage_site(site):
            return
        before = pending.copy()
        self._mark_usage_delay(pending, site, error)
        if pending != before:
            await async_save_usage_days(self.hass, self.config_entry)

    async def _async_record_usage_day(
        self, site: str, day: date, usage: PeriodUsageAndCosts, now_utc: datetime
    ) -> bool:
        """Record valid hours and require each selected site's contracted stream."""
        from .usage_statistics import async_record_period_usage

        delivery = (self.settings_coordinator.data or {}).get(DATA_DELIVERY_SITE)
        if not isinstance(delivery, DeliverySite) or delivery.reference != site:
            return False
        return await async_record_period_usage(
            self.hass,
            self.config_entry,
            site,
            usage,
            now_utc,
            owner=self,
            day=day,
            required=known_site_contracts(delivery),
        )

    async def _async_recover_deferred_usage(
        self,
        pending: dict[date, datetime],
        site: str,
        current_day: date,
        now_utc: datetime,
    ) -> None:
        """Retry one older throttled date without changing the regular Insight result."""
        due = min(
            (
                (retry_at, day)
                for day, retry_at in pending.items()
                if day < current_day and retry_at <= now_utc
            ),
            default=None,
        )
        if due is None or not self._owns_usage_site(site):
            return
        _, missed = due

        try:
            async with asyncio.timeout(20):
                usage = await self.async_api_call(
                    "period_usage_and_costs",
                    self.api.period_usage_and_costs,
                    site,
                    missed.isoformat(),
                )
        except RateLimitException as err:
            if self._owns_usage_site(site):
                pending[missed] = self._mark_usage_delay(pending, site, err)
            return
        except (
            FrankEnergieException,
            ClientError,
            TimeoutError,
            ValueError,
            TypeError,
            UpdateFailed,
        ) as err:
            _LOGGER.debug("Deferred usage unavailable (%s)", type(err).__name__)
            # Let other missed dates go first after a transient failure.
            if self._owns_usage_site(site):
                pending[missed] = now_utc
            return
        if not self._owns_usage_site(site):
            return
        recorded = isinstance(
            usage, PeriodUsageAndCosts
        ) and await self._async_record_usage_day(site, missed, usage, now_utc)
        if not self._owns_usage_site(site):
            return
        if recorded:
            pending.pop(missed, None)
        else:
            pending[missed] = now_utc + timedelta(days=1)

    async def _async_fetch_and_record_usage(
        self, start_date: date, now_utc: datetime
    ) -> PeriodUsageAndCosts | None:
        """Fetch yesterday first and recover at most one date blocked by history."""
        async with self._usage_lock:
            site = self.site_reference
            usage = await self._fetch_period_usage(start_date)
            if (
                not site
                or "recorder" not in self.hass.config.components
                or not self._owns_usage_site(site)
            ):
                return usage
            if not isinstance(usage, PeriodUsageAndCosts):
                return usage
            # Recorder installs optional database dependencies during setup.
            from .usage_statistics import (
                async_deferred_usage_days,
                async_save_usage_days,
            )

            pending = await async_deferred_usage_days(
                self.hass, self.config_entry, site
            )
            if not self._owns_usage_site(site):
                return usage
            before = pending.copy()
            recorded = await self._async_record_usage_day(
                site, start_date, usage, now_utc
            )
            if not self._owns_usage_site(site):
                return usage
            if recorded:
                self._last_daily_fetch = (site, start_date)
                pending.pop(start_date, None)
            try:
                await self._async_recover_deferred_usage(
                    pending, site, start_date, now_utc
                )
            finally:
                # Recorder may have accepted yesterday before a historical
                # request raised a reauth error or was cancelled.
                if pending != before and self._owns_usage_site(site):
                    await async_save_usage_days(self.hass, self.config_entry)
            return usage

    @property
    def insight_period(self) -> str:
        """Return the selected reporting period or yesterday in Amsterdam."""
        today = datetime.now(ZoneInfo(TIMEZONE_AMSTERDAM)).date()
        fallback = default_insight_period(today)
        stored = self.config_entry.options.get(CONF_INSIGHT_PERIOD)
        if not isinstance(stored, str):
            return fallback
        try:
            return validate_insight_period(stored, today)
        except ValueError:
            return fallback

    async def async_set_insight_period(self, period: str) -> None:
        """Validate and save the Insight period, then request statistics refresh."""
        today = datetime.now(ZoneInfo(TIMEZONE_AMSTERDAM)).date()
        selected = validate_insight_period(period, today)
        if selected == self.config_entry.options.get(CONF_INSIGHT_PERIOD):
            return
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            options={**self.config_entry.options, CONF_INSIGHT_PERIOD: selected},
        )
        # Notify entities before a delayed refresh can expose the old total.
        self.async_update_listeners()
        await self.async_request_refresh()

    async def async_fetch_usage_year(self, year: str) -> AnnualUsage:
        """Share an annual result and its original invoice snapshot across callers."""
        site = self.site_reference
        if not site:
            return AnnualUsage(None, None)
        key = (site, year)
        pending = self._year_requests.get(key)
        if pending is None:
            stamp = InsightYear.capture(self.config_entry, site, year)
            task = self.config_entry.async_create_task(
                self.hass,
                self._fetch_period_usage(year),
                "Frank Energie annual usage",
            )
            pending = _YearCall(task, stamp)
            self._year_requests[key] = pending
        pending.consumers += 1
        try:
            return AnnualUsage(await asyncio.shield(pending.task), pending.stamp)
        finally:
            pending.consumers -= 1
            if not pending.consumers:
                self._year_requests.pop(key, None)
                if not pending.task.done():
                    pending.task.cancel()
                    await asyncio.gather(pending.task, return_exceptions=True)

    async def _async_fetch_optional_insight_usage(
        self, selected_period: str
    ) -> AnnualUsage | PeriodUsageAndCosts | None:
        """Preserve annual provenance and isolate optional Insight timeouts."""
        try:
            if len(selected_period) == 4:
                if self.config_entry.state is ConfigEntryState.SETUP_IN_PROGRESS:
                    invoices = self.config_entry.runtime_data.invoice_coordinator
                    await invoices.initial_refresh_complete.wait()
                return await self.async_fetch_usage_year(selected_period)
            return await self._fetch_period_usage(selected_period)
        except TimeoutError:
            _LOGGER.debug(
                "Selected Insight period request timed out; "
                "base statistics refresh continues"
            )
            return None

    def expire_calendar_insights(self, now_local: datetime) -> None:
        """Withdraw elapsed Amsterdam month data and notify rolling day sensors."""
        cached_month = self.data.get(DATA_MONTH_INSIGHTS_PERIOD)
        month_ended = cached_month is not None and cached_month != now_local.strftime(
            "%Y-%m"
        )
        if month_ended:
            updated = self.data.copy()
            updated[DATA_MONTH_INSIGHTS] = None
            updated[DATA_MONTH_INSIGHTS_PERIOD] = None
            updated[DATA_MONTH_INSIGHTS_FETCHED_AT] = None
            updated[DATA_MONTH_INSIGHTS_RETAINED] = False
            self.data = updated
            self._month_insights_site_reference = None
            self._month_insights_period = None
        cached_period = self.data.get(DATA_INSIGHT_PERIOD)
        if month_ended or (cached_period and cached_period != self.insight_period):
            self.async_update_listeners()

    def _store_month_insights(
        self,
        result: FrankEnergieData,
        fetched_insights: MonthInsights | None,
        period: str,
        selected_site_reference: str | None,
    ) -> None:
        """Retain only same-site, same-period insights and the original fetch time."""
        # A concurrent usage request can finish after the month rolls over.
        published_at = datetime.now(UTC)
        current_month = published_at.astimezone(ZoneInfo(TIMEZONE_AMSTERDAM)).strftime(
            "%Y-%m"
        )
        if selected_site_reference != self.site_reference or period != current_month:
            return
        previous_insights = (
            self.data.get(DATA_MONTH_INSIGHTS)
            if self.data
            and self._month_insights_site_reference == selected_site_reference
            and self._month_insights_period == period
            else None
        )
        if fetched_insights is not None:
            result[DATA_MONTH_INSIGHTS] = fetched_insights
            result[DATA_MONTH_INSIGHTS_PERIOD] = period
            result[DATA_MONTH_INSIGHTS_FETCHED_AT] = published_at
            self._month_insights_site_reference = selected_site_reference
            self._month_insights_period = period
        elif previous_insights is not None:
            result[DATA_MONTH_INSIGHTS] = previous_insights
            result[DATA_MONTH_INSIGHTS_RETAINED] = True
            result[DATA_MONTH_INSIGHTS_PERIOD] = period
            result[DATA_MONTH_INSIGHTS_FETCHED_AT] = self.data.get(
                DATA_MONTH_INSIGHTS_FETCHED_AT
            )

    def _build_statistics_data(
        self,
        *,
        data_month_summary: MonthSummary | None,
        data_period_usage: PeriodUsageAndCosts | None,
        insight_usage: PeriodUsageAndCosts | None,
        data_month_insights: MonthInsights | None,
        selected_period: str,
        selected_site_reference: str | None,
        month_insights_period: str,
    ) -> FrankEnergieData:
        """Aggregate statistics while retaining only same-site cached values."""
        result = _empty_data()
        settings_data = self.settings_coordinator.data
        if settings_data:
            result[DATA_USER] = settings_data.get(DATA_USER)
            result[DATA_USER_SITES] = settings_data.get(DATA_USER_SITES)

        # Null/temporarily absent summaries do not invalidate the last
        # verified estimate for the same delivery site.
        previous_summary = (
            self.data.get(DATA_MONTH_SUMMARY)
            if self._month_summary_site_reference == self.site_reference
            else None
        )
        if data_month_summary is not None:
            result[DATA_MONTH_SUMMARY] = data_month_summary
            result[DATA_MONTH_SUMMARY_FETCHED_AT] = datetime.now(UTC)
            self._month_summary_site_reference = self.site_reference
        elif previous_summary is not None:
            result[DATA_MONTH_SUMMARY] = previous_summary
            result[DATA_MONTH_SUMMARY_FETCHED_AT] = self.data.get(
                DATA_MONTH_SUMMARY_FETCHED_AT
            )

        self._store_month_insights(
            result,
            data_month_insights,
            month_insights_period,
            selected_site_reference,
        )
        result[DATA_USAGE] = data_period_usage
        # Avoid associating an in-flight response with a changed selection.
        if (
            selected_period == self.insight_period
            and selected_site_reference == self.site_reference
        ):
            result[DATA_INSIGHT_PERIOD] = selected_period
            result[DATA_INSIGHT_USAGE] = insight_usage
        return result

    async def _async_update_data(self) -> FrankEnergieData:
        """Refresh usage and publish annual Insight data with its source snapshot."""
        now_utc = datetime.now(ZoneInfo("UTC"))
        if self._should_skip_api_calls(now_utc):
            _LOGGER.debug("Skipping statistics fetch during maintenance window")
            if self.last_update_success:
                return self.data
            raise UpdateFailed("Maintenance window active")

        today = now_utc.astimezone(ZoneInfo(TIMEZONE_AMSTERDAM)).date()
        yesterday = today - timedelta(days=1)
        start_date = yesterday
        selected_period = self.insight_period
        selected_site_reference = self.site_reference
        month_insights_period = today.strftime("%Y-%m")

        try:
            if selected_period == yesterday.isoformat():
                (
                    data_month_summary,
                    data_period_usage,
                    data_month_insights,
                ) = await asyncio.gather(
                    self._fetch_month_summary(),
                    self._async_fetch_and_record_usage(start_date, now_utc),
                    self._fetch_month_insights(month_insights_period),
                )
                insight_usage = data_period_usage
            else:
                (
                    data_month_summary,
                    data_period_usage,
                    insight_usage,
                    data_month_insights,
                ) = await asyncio.gather(
                    self._fetch_month_summary(),
                    self._async_fetch_and_record_usage(start_date, now_utc),
                    self._async_fetch_optional_insight_usage(selected_period),
                    self._fetch_month_insights(month_insights_period),
                )
            self.insight_year = None
            if isinstance(insight_usage, AnnualUsage):
                self.insight_year = insight_usage.stamp
                insight_usage = insight_usage.usage
            return self._build_statistics_data(
                data_month_summary=data_month_summary,
                data_period_usage=data_period_usage,
                insight_usage=insight_usage,
                data_month_insights=data_month_insights,
                selected_period=selected_period,
                selected_site_reference=selected_site_reference,
                month_insights_period=month_insights_period,
            )
        except Exception as err:
            await self._handle_fetch_exceptions(err)
            raise UpdateFailed(f"Failed to fetch statistics data: {err}") from err


class FrankEnergieInvoiceCoordinator(FrankEnergieStatisticsCoordinator):
    """Poll invoices independently while using the existing statistics interval."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: FrankEnergie,
        settings_coordinator: FrankEnergieSettingsCoordinator,
    ) -> None:
        """Initialize invoice polling without adding another polling setting."""
        super().__init__(hass, config_entry, api, settings_coordinator)
        self.name = "Frank Energie invoice coordinator"
        self.initial_refresh_complete = asyncio.Event()

    async def async_refresh_initial_invoices(self) -> None:
        """Release annual Insight after the first invoice snapshot or failure."""
        try:
            await self.async_refresh()
        finally:
            self.initial_refresh_complete.set()

    async def _async_update_data(self) -> FrankEnergieData:
        """Keep previous invoices on a failed refresh and report unavailability."""
        if self._should_skip_api_calls(datetime.now(ZoneInfo("UTC"))):
            if self.last_update_success:
                return self.data
            raise UpdateFailed("Maintenance window active")
        try:
            invoices = await self._fetch_invoices()
            result = _empty_data()
            result[DATA_USER] = self.settings_coordinator.data.get(DATA_USER)
            result[DATA_USER_SITES] = self.settings_coordinator.data.get(
                DATA_USER_SITES
            )
            result[DATA_INVOICES] = invoices
            return result
        except Exception as err:
            await self._handle_fetch_exceptions(err)
            raise UpdateFailed("Failed to fetch invoices") from err


class FrankEnergieBatterySessionCoordinator(
    FrankEnergieApiCoordinator[SmartBatterySessions | None]
):
    """
    Coordinator to fetch smart battery session data from Frank Energie.

    Retrieves sessions for smart batteries and handles update errors and authentication.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        api: FrankEnergie,
        device_id: str,
        inventory: FrankEnergieBatteryCoordinator | None = None,
        daily: BatteryDailyCoordinator | None = None,
    ) -> None:
        """
        Initialize the battery session coordinator.

        Args:
            hass (HomeAssistant): Home Assistant instance.
            config_entry (ConfigEntry): Config entry containing the selected period.
            api (FrankEnergie): Instance of the FrankEnergie API.
            device_id (str): The smart battery device ID.
            inventory: The site's battery coordinator, when available.
            daily: Shared one-day results for this site, when configured.
        """
        self.site_reference = config_entry.data.get("site_reference")
        self.device_id = device_id
        self._inventory = inventory
        self._daily = daily
        self._entry = config_entry
        self._reported_period: BatteryPeriod | None = None

        super().__init__(
            hass,
            _LOGGER,
            name="Frank Energie Battery Sessions",
            api=api,
            update_interval=timedelta(
                minutes=config_entry.options.get(
                    CONF_INTERVAL_BATTERY_SESSIONS, DEFAULT_INTERVAL_BATTERY_SESSIONS
                )
            ),
            config_entry=config_entry,
        )

    @property
    def period_data(self) -> SmartBatterySessions | None:
        """Expose a snapshot only while its requested dates are still selected."""
        period = BatteryPeriod.for_entry(self._entry)
        if self._daily is not None and self._daily.covers(period):
            return self._daily.result(self.device_id).report
        if self._reported_period == period:
            return self.data
        return None

    async def _async_update_data(self) -> SmartBatterySessions | None:
        """Fetch and verify the selected range once for this battery."""
        if not self.account_configured:
            raise UpdateFailed("API client is not authenticated.")
        if not self.device_id:
            raise UpdateFailed("No device ID provided for smart battery sessions.")
        if self._inventory is not None:
            ids = current_battery_ids(self._inventory)
            if ids is not None and self.device_id not in ids:
                return None
        if api_maintenance_active(datetime.now(UTC)):
            raise UpdateFailed(
                "Smart Battery results are unavailable during maintenance."
            )
        period = BatteryPeriod.for_entry(self._entry)
        requested_on = amsterdam_today()
        data = await self._async_fetch_period(period)
        if data is not None and not period.matches(
            data, self.device_id, requested_on=requested_on
        ):
            raise UpdateFailed(
                "Smart Battery results do not match the requested device or dates."
            )
        self._reported_period = period
        return data

    async def _async_fetch_period(
        self, period: BatteryPeriod
    ) -> SmartBatterySessions | None:
        """Request the exact inclusive dates with the shared authentication and rate limits."""
        if self._daily is not None and self._daily.covers(period):
            return await self._daily.async_report(self.device_id, period)
        try:
            return await self.async_api_call(
                "smart_battery_sessions",
                self.api.smart_battery_sessions,
                self.device_id,
                period.start_date,
                period.end_date,
            )
        except RateLimitException as ex:
            raise rate_limit_update_failed(ex, self.update_interval) from ex

        except RequestException as ex:
            raise UpdateFailed("Failed to fetch Smart Battery sessions.") from ex


def _parse_resolution(resolution: str) -> int:
    """Convert ISO8601 duration (PT60M) to minutes."""
    if resolution.startswith("PT") and resolution.endswith("M"):
        return int(resolution[2:-1])
    return 0
