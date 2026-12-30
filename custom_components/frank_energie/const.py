"""
Constants used in the Frank Energie integration.
"""

# const.py
# date 2026.12.16

import logging
from dataclasses import dataclass
from typing import Final

from homeassistant.const import CURRENCY_EURO, UnitOfEnergy, UnitOfVolume
from python_frank_energie.models import (
    ContractPriceResolutionState,
    EnodeChargers,
    EnodeVehicles,
    Invoices,
    MarketPrices,
    MonthSummary,
    PeriodUsageAndCosts,
    SmartBatteries,
    SmartBatteryDetails,
    SmartBatterySessions,
    SmartPvSystems,
    SmartPvSystemSummary,
    User,
    UserSites,
    UserSmartFeedInStatus,
)

# --- Logger Setup ---
_LOGGER: logging.Logger = logging.getLogger(__name__)

# --- Domain Information ---
DOMAIN: Final[str] = "frank_energie"
VERSION: Final[str] = "2026.12.16"
CONFIG_ENTRY_VERSION: Final[int] = 2
CONFIG_ENTRY_MINOR_VERSION: Final[int] = 1
ATTRIBUTION: Final[str] = "Data provided by Frank Energie"
UNIQUE_ID: Final[str] = "frank_energie"
TIMEZONE_AMSTERDAM: Final[str] = "Europe/Amsterdam"
TOMORROW_PUBLICATION_HOUR_LOCAL: Final[int] = 13

# --- URLs ---
# DATA_URL: Final[str] = "https://frank-graphql-prod.graphcdn.app/"
DATA_URL: Final[str] = "https://graphql.frankenergie.nl/"
API_CONF_URL: Final[str] = "https://www.frankenergie.nl/goedkoop"
SITE_NL: Final[str] = "https://www.frankenergie.nl/nl"
SITE_BE: Final[str] = "https://www.frankenergie.be/nl"
CUSTOMER_SERVICE_NL: Final[str] = "klantenservice@frankenergie.nl"
CUSTOMER_SERVICE_BE: Final[str] = "klantenservice@frankenergie.be"
CONTACT_NL_URL: Final[str] = "https://klantenservice.frankenergie.nl/hc/nl-nl"
PHONE_NL: Final[str] = "+31207900114"
WHATSAPP_NL: Final[str] = "+31649163884"

# --- Component Metadata ---
ICON: Final[str] = "mdi:currency-eur"
ICON_CLOCK_OUTLINE: Final[str] = "mdi:clock-outline"
ICON_TRANSMISSION_TOWER: Final[str] = "mdi:transmission-tower"
COMPONENT_TITLE: Final[str] = "Frank Energie"
MANUFACTURER_FRANK_ENERGIE: Final[str] = "Frank Energie"

# --- Configuration Constants ---
CONF_COORDINATOR: Final[str] = "coordinator"
CONF_AUTH_TOKEN: Final[str] = "auth_token"
CONF_REFRESH_TOKEN: Final[str] = "refresh_token"
CONF_SITE: Final[str] = "site_reference"
CONF_RESOLUTION: Final[str] = "resolution"  # 15-minute price resolution
CONF_MONTHLY_SUBSCRIPTION_FEE: Final[str] = "monthly_subscription_fee"
CONF_ENERGY_TAX_ODE: Final[str] = "energy_tax_ode"
CONF_ENERGY_TAX_REDUCTION: Final[str] = "energy_tax_reduction"
CONF_NETWORK_CHARGES: Final[str] = "network_charges"
CONF_EXPORT_ELECTRICITY_FEE: Final[str] = "export_electricity_fee"
CONF_INTERVAL_SETTINGS: Final[str] = "interval_settings"
CONF_INTERVAL_STATISTICS: Final[str] = "interval_statistics"
CONF_INSIGHT_PERIOD: Final[str] = "insight_period"
CONF_INTERVAL_BATTERIES: Final[str] = "interval_batteries"
CONF_INTERVAL_BATTERY_SESSIONS: Final[str] = "interval_battery_sessions"
CONF_INTERVAL_CHARGERS: Final[str] = "interval_chargers"
CONF_INTERVAL_VEHICLES: Final[str] = "interval_vehicles"
CONF_INTERVAL_PV: Final[str] = "interval_pv"

# --- Default values for some config constants ---
DEFAULT_REFRESH_INTERVAL: Final[int] = 900  # 15 minutes
DEFAULT_ROUND: Final[int] = 3  # Default display round value for prices
DEFAULT_RESOLUTION: Final[str] = "PT15M"
DEFAULT_MONTHLY_SUBSCRIPTION_FEE: Final[float] = 7.25
DEFAULT_ENERGY_TAX_ODE: Final[float] = 34.92
DEFAULT_ENERGY_TAX_REDUCTION: Final[float] = -52.42
DEFAULT_NETWORK_CHARGES: Final[float] = 39.87
DEFAULT_IMPORT_ELECTRICITY_FEE: Final[float] = 0.0182
DEFAULT_EXPORT_ELECTRICITY_FEE: Final[float] = -0.035090

DEFAULT_INTERVAL_SETTINGS: Final[int] = 24  # Hours
DEFAULT_INTERVAL_PRICES: Final[int] = 60
DEFAULT_INTERVAL_STATISTICS: Final[int] = 60
DEFAULT_INTERVAL_BATTERIES: Final[int] = 5
DEFAULT_INTERVAL_BATTERY_SESSIONS: Final[int] = 60
DEFAULT_INTERVAL_CHARGERS: Final[int] = 5
DEFAULT_INTERVAL_VEHICLES: Final[int] = 15
DEFAULT_INTERVAL_PV: Final[int] = 5

SUPPORTED_RESOLUTIONS: Final[tuple[str, ...]] = ("PT15M", "PT60M")

# Single source of truth for country support: maps each supported country
# code to whether its public market prices are fetched via the 'x-country'
# header using the simplified market-prices query, instead of the NL-shaped
# `prices()` query. SUPPORTED_COUNTRIES is derived from this mapping so the
# two can never drift out of sync.
COUNTRY_USES_SIMPLE_MARKET_PRICES: Final[dict[str, bool]] = {
    "NL": False,
    "BE": True,
    "FR": True,
}
SUPPORTED_COUNTRIES: Final[tuple[str, ...]] = tuple(COUNTRY_USES_SIMPLE_MARKET_PRICES)

SERVICE_STATUSES: Final[tuple[str, ...]] = (
    "active",
    "delivery_ended",
    "inactive",
    "in_delivery",
    "ready",
    "switched",
    "loss",
    "unknown",
)

SMART_BATTERY_STATUSES: Final[tuple[str, ...]] = (
    "status_charging",
    "status_discharging",
    "status_idle",
    "status_unreliable_data",
    "status_offline",
    "status_standby",
    "separate_imbalances",
    "idle_full",
    "idle_price",
    "discharge_self_consumption",
    "discharge_imbalance",
    "charge_imbalance",
    "discharge_intraday",
    "charge_intraday",
    "idle_intraday",
    "charge_epex",
    "discharge_epex",
    "idle_epex",
    "discharge_congestion",
    "charge_congestion",
    "discharge_self_consumption_mixed",
    "idle_congestion",
    "idle_empty",
    "idle_fifteen_percent",
    "idle_fifteen_percentage",
    "charge_self_consumption",
    "charge_self_consumption_mixed",
    "status_maintenance",
    "status_error",
    "discharge_smart_home",
    "charge_smart_home",
    "idle_smart_home",
    "unknown",
)

# Observed ``activityStatus`` / ``status`` values of a smart battery summary.
# Unrecognised provider values reach the sensor as "unknown".
SMART_BATTERY_ACTIVITY_STATUSES: Final[tuple[str, ...]] = (
    "charging",
    "discharging",
    "standby",
    "unknown",
)
SMART_BATTERY_CONNECTION_STATUSES: Final[tuple[str, ...]] = (
    "connected",
    "no_recent_data",
    "offline",
    "unknown",
)
# Only "not_enrolled" has been observed; "enrolled" and "active" are inferred
# from the Frank Energie app's translation keys.
SMART_BATTERY_GRID_CONGESTION_STATUSES: Final[tuple[str, ...]] = (
    "not_enrolled",
    "enrolled",
    "active",
    "unknown",
)

# Selectable modes when the library cannot report a battery's own options.
BATTERY_MODE_OPTIONS: Final[list[str]] = [
    "self_consumption_mix",
    "trading",
]

# The Frank Energie app treats each pair of modes alike: both trading modes show
# the trading strategy, both self-consumption modes the threshold price.
BATTERY_TRADING_MODES: Final[frozenset[str]] = frozenset(
    {"imbalance_trading", "trading"}
)
BATTERY_SELF_CONSUMPTION_MODES: Final[frozenset[str]] = frozenset(
    {"self_consumption", "self_consumption_mix"}
)

# Every battery mode the API can report (GraphQL ``SmartBatteryMode``).
BATTERY_MODE_STATES: Final[list[str]] = [
    "congestion",
    "imbalance_trading",
    "self_consumption",
    "self_consumption_mix",
    "trading",
    "unknown",
]

BATTERY_STRATEGY_OPTIONS: Final[list[str]] = [
    "balanced",
    "conservative",
    "aggressive",
    "imbalance_only",
    "standard",
]

ENODE_CHARGING_MODE_OPTIONS: Final[list[str]] = [
    "smart_charging",
    "boost_charging",
]

POWER_DELIVERY_STATES: Final[tuple[str, ...]] = (
    "unplugged",
    "plugged_in_charging",
    "plugged_in_not_charging",
    "plugged_in_finished",
    "plugged_in_no_power",
    "plugged_in_stopped",
    "plugged_in_initializing",
    "plugged_in_complete",
    "plugged_in_fault",
    "unknown",
    "error",
)

# --- Data Fields ---
DATA_CONTRACT_PRICE_RESOLUTION_STATE: Final[str] = "contract_price_resolution_state"
DATA_ELECTRICITY: Final[str] = "electricity"
DATA_GAS: Final[str] = "gas"
DATA_MONTH_SUMMARY: Final[str] = "month_summary"
DATA_MONTH_SUMMARY_FETCHED_AT: Final[str] = "month_summary_fetched_at"
DATA_MONTH_INSIGHTS: Final[str] = "month_insights"
DATA_MONTH_INSIGHTS_PERIOD: Final[str] = "month_insights_period"
DATA_MONTH_INSIGHTS_FETCHED_AT: Final[str] = "month_insights_fetched_at"
DATA_MONTH_INSIGHTS_RETAINED: Final[str] = "month_insights_retained"
DATA_INVOICES: Final[str] = "invoices"
DATA_USAGE: Final[str] = "usage"
DATA_INSIGHT_USAGE: Final[str] = "insight_usage"
DATA_INSIGHT_PERIOD: Final[str] = "insight_period"
DATA_USER: Final[str] = "user"
DATA_USER_SITES: Final[str] = "user_sites"
DATA_DELIVERY_SITE: Final[str] = "delivery_site"
DATA_BATTERIES: Final[str] = "smart_batteries"
DATA_BATTERY_DETAILS: Final[str] = "smart_battery_details"
DATA_BATTERY_SESSIONS: Final[str] = "smart_battery_sessions"
DATA_BATTERY_SETTINGS: Final[str] = "smart_battery_settings"
DATA_BATTERY_SETTINGS_FETCHED_AT: Final[str] = "smart_battery_settings_fetched_at"
DATA_BATTERY_STEERING_STATES: Final[str] = "smart_battery_steering_states"
DATA_BATTERY_STATUS_HISTORY: Final[str] = "smart_battery_status_history"
DATA_ENODE_CHARGERS: Final[str] = "enode_chargers"
DATA_ENODE_VEHICLES: Final[str] = "enode_vehicles"
DATA_PV_SYSTEMS: Final[str] = "smart_pv_systems"
DATA_PV_SUMMARY: Final[str] = "smart_pv_summary"
DATA_USER_SMART_FEED_IN: Final[str] = "user_smart_feed_in"
DATA_USER_SMART_FEED_IN_FETCHED: Final[str] = "user_smart_feed_in_fetched"
DATA_USER_SMART_TRADING: Final[str] = "user_smart_trading"
DATA_TOKEN_EXPIRES_AT: Final[str] = "auth_token_expires_at"
DATA_REFRESH_TOKEN_EXPIRES_AT: Final[str] = "refresh_token_expires_at"

# --- Attribute Constants ---
ATTR_FROM_TIME: Final[str] = "from_time"
ATTR_TILL_TIME: Final[str] = "till_time"
ATTR_LAST_UPDATE: Final[str] = "Last update"
ATTR_START_DATE: Final[str] = "Start date"

# --- Event Attribute Constants ---
EVENT_FRANK_ENERGIE = "frank_energie_event"

# --- Unit Constants ---
UNIT_ELECTRICITY: Final[str] = f"{CURRENCY_EURO}/{UnitOfEnergy.KILO_WATT_HOUR}"
UNIT_GAS: Final[str] = f"{CURRENCY_EURO}/{UnitOfVolume.CUBIC_METERS}"
UNIT_GAS_NL: Final[str] = f"{CURRENCY_EURO}/{UnitOfVolume.CUBIC_METERS}"
UNIT_GAS_BE: Final[str] = f"{CURRENCY_EURO}/{UnitOfEnergy.KILO_WATT_HOUR}"

PER_UNIT_TO_UNIT: Final[dict[str, str]] = {
    "M3": UNIT_GAS,
    "KWH": UNIT_GAS_BE,
}

# --- Service Names ---
SERVICE_NAME_PRICES: Final[str] = "Prices"
SERVICE_NAME_GAS_PRICES: Final[str] = "Gasprices"
SERVICE_NAME_ELEC_PRICES: Final[str] = "Electricityprices"
SERVICE_NAME_COSTS: Final[str] = "Costs"
SERVICE_NAME_USAGE: Final[str] = "Usage"
SERVICE_NAME_USER: Final[str] = "User"
SERVICE_NAME_SMART_HVAC: Final[str] = "Smart Heating"
SERVICE_NAME_SETTINGS: Final[str] = "Settings"
SERVICE_NAME_ACTIVE_DELIVERY_SITE: Final[str] = "Active_Delivery_Site"
SERVICE_NAME_ELEC_CONN: Final[str] = "Electricity connection"
SERVICE_NAME_GAS_CONN: Final[str] = "Gas connection"
SERVICE_NAME_BATTERIES: Final[str] = "Batteries"
SERVICE_NAME_BATTERY_SESSIONS: Final[str] = "Battery Sessions"
SERVICE_NAME_BATTERY_SUMMARY: Final[str] = "Battery Summary"
SERVICE_NAME_BATTERY_DETAILS: Final[str] = "Battery Details"
SERVICE_NAME_INVOICES: Final[str] = "Invoices"
SERVICE_NAME_MONTH_SUMMARY: Final[str] = "Month Summary"
SERVICE_NAME_USER_SITES: Final[str] = "User Sites"
SERVICE_NAME_ENODE_CHARGERS: Final[str] = "Chargers"
SERVICE_NAME_ENODE_VEHICLES: Final[str] = "Vehicles"
SERVICE_NAME_PV_SYSTEMS: Final[str] = "Solar Systems"
SERVICE_NAME_PV_SUMMARY: Final[str] = "Solar Summary"

# --- Device Response Data Class ---


@dataclass
class DeviceResponseEntry:
    """Data class describing a single response entry."""

    # Electricity prices and details
    electricity: MarketPrices | None

    # Gas prices and details
    gas: MarketPrices | None

    # Monthly summary (if available)
    month_summary: MonthSummary | None = None

    # Invoice details (if available)
    invoices: Invoices | None = None

    # Usage information (if available)
    usage: PeriodUsageAndCosts | None = None

    # User information (if available)
    user: User | None = None

    # User Sites information (if available. this replaces delivery site)
    user_sites: UserSites | None = None

    # Smart battery details (if available)
    smart_batteries: SmartBatteries | None = None

    # Smart battery session details (if available)
    smart_battery_sessions: SmartBatterySessions | None = None

    # Smart battery details (if available)
    smart_battery_details: SmartBatteryDetails | None = None

    # Enode chargers details (if available)
    enode_chargers: EnodeChargers | None = None

    # Vehicles details (if available)
    vehicles: EnodeVehicles | None = None  # Placeholder for vehicle data, if any

    # Smart PV systems (if available)
    smart_pv_systems: SmartPvSystems | None = None

    # Smart PV system summary (if available)
    smart_pv_summary: dict[str, SmartPvSystemSummary] | None = None

    # User smart feed-in status (if available)
    user_smart_feed_in: UserSmartFeedInStatus | None = None

    # Contract price resolution state (if available)
    contract_price_resolution_state: ContractPriceResolutionState | None = None


# Log loading of constants (move to init.py for better practice)
_LOGGER.debug("Constants loaded for %s", DOMAIN)

# --- Example of how to use the DeviceResponseEntry class ---
# Example usage of the DeviceResponseEntry class
# device_response = DeviceResponseEntry(
#     electricity=MarketPrices(),
#     gas=MarketPrices(),
#     month_summary=MonthSummary(),
#     invoices=Invoices(),
#     usage=PeriodUsageAndCosts(),
#     user=User(),
#     user_sites=UserSites(),
#     smart_batteries=SmartBatteries(),
#     smart_battery_sessions=SmartBatterySessions(),
#     enode_chargers=EnodeChargers(),
# )
# This is just a placeholder for the actual data that would be populated
# in a real-world scenario. The actual data would be fetched from the API
# and populated into the DeviceResponseEntry instance.
# The above example is commented out to avoid execution errors since
# the classes are not fully implemented in this snippet.
# The DeviceResponseEntry class can be used to hold the response data
# from the Frank Energie API calls, making it easier to manage and
# access the data in a structured way.
