"""Select entity controlling resolution via coordinator state."""

# select.py
# version 2026.05.31
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass, is_dataclass
from datetime import UTC, datetime
from math import isfinite
from typing import Any

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from python_frank_energie.models import EnodeCharger, SmartBatteryAdjustableSettings


from .const import (
    API_CONF_URL,
    ATTRIBUTION,
    BATTERY_MODE_OPTIONS,
    BATTERY_MODE_STATES,
    BATTERY_STRATEGY_OPTIONS,
    BATTERY_TRADING_MODES,
    ENODE_CHARGING_MODE_OPTIONS,
    COMPONENT_TITLE,
    DATA_BATTERIES,
    DATA_BATTERY_DETAILS,
    DATA_BATTERY_SETTINGS,
    DATA_BATTERY_SETTINGS_FETCHED_AT,
    DATA_DELIVERY_SITE,
    DATA_ENODE_CHARGERS,
    DATA_ENODE_VEHICLES,
    DOMAIN,
    MANUFACTURER_FRANK_ENERGIE,
    SERVICE_NAME_SETTINGS,
)
from .coordinator import (
    BATTERY_SETTINGS_REFRESH_INTERVAL,
    FrankEnergieBatteryCoordinator,
    FrankEnergieCoordinator,
)
from .battery_results import (
    BatteryPeriod,
    BatteryPeriodEntity,
    BatteryPeriodPreset,
    async_watch_battery_inventory,
)
from .device_inventory import inventory_device_identifiers
from .helpers import (
    AdjustableBatterySetting,
    async_sync_contract_entities,
    battery_adjustable_setting,
    battery_details_settings,
    battery_mode_state,
    battery_state_value,
    device_translation_key,
    known_site_contracts,
)

_LOGGER = logging.getLogger(__name__)


DISPLAY_TO_VALUE: dict[str, str] = {
    "pt15m": "PT15M",
    "pt60m": "PT60M",
}

VALUE_TO_DISPLAY: dict[str, str] = {v: k for k, v in DISPLAY_TO_VALUE.items()}

DEFAULT_DISPLAY = "pt15m"
DEFAULT_VALUE = DISPLAY_TO_VALUE[DEFAULT_DISPLAY]


def _iso(value: datetime | None) -> str | None:
    """Return a datetime attribute as an ISO 8601 string."""
    return value.isoformat() if value else None


@dataclass(kw_only=True)
class FrankEnergieSelectEntityDescription(SelectEntityDescription):
    """Class describing Frank Energie select entities."""


SELECT_DESCRIPTIONS: tuple[FrankEnergieSelectEntityDescription, ...] = (
    FrankEnergieSelectEntityDescription(
        key="battery_mode",
        translation_key="battery_mode",
        icon="mdi:battery-sync",
        options=BATTERY_MODE_OPTIONS,
    ),
    FrankEnergieSelectEntityDescription(
        key="battery_strategy",
        translation_key="battery_strategy",
        icon="mdi:shield-sync",
        options=BATTERY_STRATEGY_OPTIONS,
    ),
    FrankEnergieSelectEntityDescription(
        key="enode_charging_mode",
        translation_key="enode_charging_mode",
        icon="mdi:ev-station",
        options=ENODE_CHARGING_MODE_OPTIONS,
    ),
)


def _setup_battery_entities(
    coordinator: FrankEnergieBatteryCoordinator, entry: ConfigEntry
) -> list[SelectEntity]:
    """Create and return smart battery select entities."""
    entities: list[SelectEntity] = []
    if coordinator.api.is_authenticated:
        battery_details = coordinator.data.get(DATA_BATTERY_DETAILS)
        if battery_details:
            for battery in battery_details:
                for description in SELECT_DESCRIPTIONS:
                    if description.key == "battery_mode":
                        entities.append(
                            FrankEnergieBatteryModeSelect(
                                coordinator,
                                entry,
                                battery.smart_battery.id,
                                description,
                            )
                        )
                    elif description.key == "battery_strategy":
                        entities.append(
                            FrankEnergieBatteryStrategySelect(
                                coordinator,
                                entry,
                                battery.smart_battery.id,
                                description,
                            )
                        )
    return entities


def _setup_enode_entities(
    hass: HomeAssistant,
    vehicle_coordinator: FrankEnergieCoordinator,
    charger_coordinator: FrankEnergieCoordinator,
    entry: ConfigEntry,
) -> list[SelectEntity]:
    """Create and return Enode vehicle and charger select entities."""
    entities: list[SelectEntity] = []
    enode_vehicles = vehicle_coordinator.data.get(DATA_ENODE_VEHICLES)
    if enode_vehicles and enode_vehicles.vehicles:
        ent_reg = er.async_get(hass)
        for vehicle in enode_vehicles.vehicles:
            if vehicle.can_smart_charge:
                # Clean up the deprecated switch entity
                old_unique_id = f"{DOMAIN}_{vehicle.id}_enode_smart_charging"
                if entity_id := ent_reg.async_get_entity_id(
                    "switch", DOMAIN, old_unique_id
                ):
                    ent_reg.async_remove(entity_id)

                for description in SELECT_DESCRIPTIONS:
                    if description.key == "enode_charging_mode":
                        entities.append(
                            FrankEnergieEnodeChargingModeSelect(
                                vehicle_coordinator, entry, vehicle.id, description
                            )
                        )

    enode_chargers = charger_coordinator.data.get(DATA_ENODE_CHARGERS)
    if enode_chargers and getattr(enode_chargers, "chargers", None):
        for charger in enode_chargers.chargers:
            if getattr(charger, "can_smart_charge", False):
                for description in SELECT_DESCRIPTIONS:
                    if description.key == "enode_charging_mode":
                        entities.append(
                            FrankEnergieEnodeChargerChargingModeSelect(
                                charger_coordinator, entry, charger.id, description
                            )
                        )

    return entities


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Frank Energie select entities."""
    price_coordinator = entry.runtime_data.price_coordinator
    battery_coordinator = entry.runtime_data.battery_coordinator
    vehicle_coordinator = entry.runtime_data.vehicle_coordinator
    charger_coordinator = entry.runtime_data.charger_coordinator

    settings = entry.runtime_data.settings_coordinator
    contracts = (
        known_site_contracts(settings.data.get(DATA_DELIVERY_SITE))
        if settings.api.is_authenticated
        else None
    )
    electricity_supported = contracts is None or "ELECTRICITY" in contracts
    if contracts is not None or not settings.api.is_authenticated:
        async_sync_contract_entities(
            hass,
            entry,
            "select",
            {f"{entry.entry_id}_resolution": electricity_supported},
            enabled_by_default={f"{entry.entry_id}_resolution"},
        )
    entities: list[SelectEntity] = []
    if electricity_supported:
        entities.append(FrankEnergieResolutionSelect(price_coordinator))
    entities.extend(_setup_battery_entities(battery_coordinator, entry))
    entities.extend(
        _setup_enode_entities(hass, vehicle_coordinator, charger_coordinator, entry)
    )

    async_add_entities(entities)

    @callback
    def _async_add_preset(_ids: list[str], first: bool) -> None:
        """Add one shared period selector when this site first discovers a battery."""
        if first:
            async_add_entities(
                [FrankEnergieBatteryPeriodSelect(entry, "battery_period_preset")]
            )

    async_watch_battery_inventory(entry, _async_add_preset)


class FrankEnergieBatteryPeriodSelect(BatteryPeriodEntity, SelectEntity):
    """Apply a calendar range to all battery period sensors on this site."""

    _attr_translation_key = "battery_period_preset"
    _attr_icon = "mdi:calendar-range"
    _attr_options = [option.value for option in BatteryPeriodPreset]

    @property
    def current_option(self) -> str:
        """Identify the active rolling preset or the saved pair of custom dates."""
        return BatteryPeriodPreset.for_entry(self._entry).value

    async def async_select_option(self, option: str) -> None:  # NOSONAR(S7503)
        """Change both dates atomically or freeze the current pair for manual editing."""
        preset = BatteryPeriodPreset(option)
        selection = (
            BatteryPeriod.for_entry(self._entry)
            if preset == BatteryPeriodPreset.CUSTOM
            else preset
        )
        self._async_save_selection(selection)


class FrankEnergieResolutionSelect(CoordinatorEntity, SelectEntity):
    """Select entity controlling resolution via coordinator state."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:clock-time-four-outline"
    _attr_options = list(DISPLAY_TO_VALUE.keys())
    _attr_translation_key = "resolution"

    service_name = SERVICE_NAME_SETTINGS

    def __init__(self, coordinator: FrankEnergieCoordinator) -> None:
        """Initialize select entity."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_resolution"

    @property
    def current_option(self) -> str:
        """Return the current resolution."""
        value = self.coordinator.resolution
        return VALUE_TO_DISPLAY.get(value, DEFAULT_DISPLAY)

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information for the resolution select entity."""
        return DeviceInfo(
            identifiers={
                (
                    DOMAIN,
                    f"{self.coordinator.config_entry.entry_id}_{self.service_name}",
                )
            },
            name=f"{COMPONENT_TITLE} - {self.service_name}",
            translation_key=device_translation_key(self.service_name),
            manufacturer=COMPONENT_TITLE,
            model=self.service_name,
            configuration_url=API_CONF_URL,
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def available(self) -> bool:
        """Return False when a resolution change is not currently possible."""
        if not super().available:
            return False
        if not self.coordinator.api.is_authenticated:
            return True
        if getattr(self.coordinator, "_resolution_change_pending", False):
            return False
        state = getattr(self.coordinator, "_api_resolution_state", None)
        if state is None:
            return False
        return state.is_change_request_possible

    @property
    def extra_state_attributes(self) -> dict:
        """Return the state attributes for the resolution select entity."""
        api = getattr(self.coordinator, "api_resolution", None)
        state = getattr(self.coordinator, "_api_resolution_state", None)

        if not self.coordinator.api.is_authenticated:
            return {
                "is_authenticated": False,
                "resolution": VALUE_TO_DISPLAY.get(self.coordinator.resolution),
            }

        return {
            "api_resolution": VALUE_TO_DISPLAY.get(api) if api else None,
            "active_option": VALUE_TO_DISPLAY.get(state.activeOption)
            if state and state.activeOption
            else None,
            "available_options": [
                VALUE_TO_DISPLAY.get(v) for v in state.availableOptions
            ]
            if state
            else None,
            "is_change_request_possible": state.isChangeRequestPossible
            if state
            else False,
            "change_request_effective_date": str(state.changeRequestEffectiveDate)
            if state and state.changeRequestEffectiveDate
            else None,
            "upcoming_change": str(state.upcomingChange)
            if state and state.upcomingChange
            else None,
            "upcoming_change_effective_date": str(state.upcomingChangeEffectiveDate)
            if state and state.upcomingChangeEffectiveDate
            else None,
        }

    async def async_select_option(self, option: str) -> None:
        """Update resolution via coordinator."""
        if option not in DISPLAY_TO_VALUE:
            _LOGGER.warning("Invalid resolution selected: %s", option)
            return

        value = DISPLAY_TO_VALUE[option]

        try:
            await self.coordinator.async_set_resolution(value)
        except Exception as err:
            _LOGGER.error("Failed to set resolution to %s: %s", value, err)
            return

        _LOGGER.debug("Resolution updated: %s -> %s", option, value)


def _expected_cycles_per_day(
    settings: SmartBatteryAdjustableSettings, active: str | None
) -> float | None:
    """Read the estimate for one unambiguous active option, including zero."""
    strategy = settings.imbalance_trading_strategy
    if strategy is None or active is None:
        return None
    matches = [
        option.expected_cycles_per_day
        for option in strategy.options
        if battery_state_value(option.code) == active
    ]
    if len(matches) != 1:
        return None
    cycles = matches[0]
    if cycles is None or not isfinite(cycles) or cycles < 0:
        return None
    return cycles


def _pending_deadlines(
    settings: SmartBatteryAdjustableSettings, setting_name: str, now: datetime
) -> dict[str, datetime]:
    """Keep only future aware request and lock timestamps for this control."""
    block = getattr(settings, setting_name)
    deadlines = {
        "request_update_before": block.request_update_before if block else None,
        "locked_for_updates_till": settings.locked_for_updates_till,
    }
    return {
        key: deadline
        for key, deadline in deadlines.items()
        if deadline is not None and deadline.utcoffset() is not None and deadline > now
    }


class FrankEnergieBatteryBaseSelect(
    CoordinatorEntity[FrankEnergieBatteryCoordinator], SelectEntity
):
    """Base select entity for controlling smart battery."""

    entity_description: FrankEnergieSelectEntityDescription
    _attr_has_entity_name = True
    # Attribute name shared by the library's settings and adjustable settings.
    _setting_name: str

    def __init__(
        self,
        coordinator: FrankEnergieBatteryCoordinator,
        entry: ConfigEntry,
        battery_id: str,
        description: FrankEnergieSelectEntityDescription,
    ) -> None:
        """Initialize the base select entity."""
        super().__init__(coordinator)
        self.entity_description = description
        self._entry = entry
        self._battery_id = battery_id
        self._last_logged_missing_option: str | None = None
        self._cancel_expiry: Callable[[], None] | None = None

        battery = self._get_battery()
        sb = battery.smart_battery if battery else None

        brand = sb.brand if sb else MANUFACTURER_FRANK_ENERGIE
        model = "Smart Battery"
        name = f"{brand} {model}".strip()

        self._attr_device_info = DeviceInfo(
            identifiers=inventory_device_identifiers(
                entry.entry_id, "battery", battery_id
            ),
            manufacturer=brand,
            model=model,
            name=name,
        )

    def _get_battery(self) -> Any | None:
        """Fetch the smart battery instance for this entity from the coordinator data."""
        battery_details = self.coordinator.data.get(DATA_BATTERY_DETAILS) or []
        return next(
            (b for b in battery_details if b.smart_battery.id == self._battery_id),
            None,
        )

    def _get_settings(self) -> object | None:
        """Return the battery's current settings from the details query."""
        return battery_details_settings(self.coordinator.data, self._battery_id)

    def _get_adjustable_setting(self) -> AdjustableBatterySetting | None:
        """Return this entity's block of the per-battery ``smartBatterySettings``."""
        return battery_adjustable_setting(
            self.coordinator.data, self._battery_id, self._setting_name
        )

    def _safe_option_for_log(self, option: str) -> str:
        """Return a trusted mode or strategy label, never an untrusted API value."""
        known_options = (
            BATTERY_MODE_STATES
            if self._setting_name == "battery_mode"
            else BATTERY_STRATEGY_OPTIONS
        )
        # Return a trusted catalog string, not the untrusted option argument.
        return next(
            (
                known
                for known in known_options
                if known == option and known != "unknown"
            ),
            "[redacted]",
        )

    @property
    def current_option(self) -> str | None:
        """Return the current setting as a select option.

        Prefers the details query, which refreshes every poll, and falls back
        to the per-battery settings when the details report no known value.
        """
        current = battery_state_value(
            getattr(self._get_settings(), self._setting_name, None)
        )
        if current is None and (setting := self._get_adjustable_setting()):
            current = battery_state_value(setting.current)
        return current

    @property
    def options(self) -> list[str]:
        """Return the values this battery may select.

        Uses the battery's own options from ``smartBatterySettings`` when the
        library provides them, otherwise the static description options. The
        current value is always included so the select never shows ``unknown``
        for a valid mode, and a setting that cannot be changed right now
        offers only its current value.
        """
        current = self.current_option
        setting = self._get_adjustable_setting()
        if setting is None:
            options = list(self.entity_description.options or [])
        elif not setting.updatable:
            options = []
        else:
            options = [
                state
                for option in setting.options
                if getattr(option, "selectable", True)
                and (state := battery_state_value(getattr(option, "code", None)))
            ]
        if current and current not in options:
            if self._last_logged_missing_option != current:
                _LOGGER.debug(
                    "Smart battery %s current option missing from selectable options: %s",
                    self.entity_description.key,
                    self._safe_option_for_log(current),
                )
                self._last_logged_missing_option = current
            options.append(current)
        else:
            self._last_logged_missing_option = None
        return options

    def _setting_insights(self) -> tuple[dict[str, object], datetime | None]:
        """Return fresh advisory values and their next local expiry, without I/O."""
        data = self.coordinator.data or {}
        settings = (data.get(DATA_BATTERY_SETTINGS) or {}).get(self._battery_id)
        fetched = (data.get(DATA_BATTERY_SETTINGS_FETCHED_AT) or {}).get(
            self._battery_id
        )
        if not isinstance(settings, SmartBatteryAdjustableSettings) or fetched is None:
            return {}, None
        now = datetime.now(UTC)
        expires = fetched + BATTERY_SETTINGS_REFRESH_INTERVAL
        if not fetched <= now < expires:
            return {}, None

        deadlines = _pending_deadlines(settings, self._setting_name, now)
        attributes: dict[str, object] = {
            key: deadline.isoformat() for key, deadline in deadlines.items()
        }
        if self._setting_name == "imbalance_trading_strategy" and self.available:
            cycles = _expected_cycles_per_day(settings, self.current_option)
            if cycles is not None:
                attributes["expected_cycles_per_day"] = cycles
        if not attributes:
            return {}, None
        return attributes, min((expires, *deadlines.values()))

    async def async_added_to_hass(self) -> None:
        """Expire advisory attributes even when the next battery poll is delayed."""
        await super().async_added_to_hass()
        self.async_on_remove(self._clear_expiry)
        self._schedule_expiry()

    @callback
    def _clear_expiry(self) -> None:
        """Cancel the previous timer on refresh or removal."""
        if self._cancel_expiry is not None:
            self._cancel_expiry()
            self._cancel_expiry = None

    @callback
    def _schedule_expiry(self) -> None:
        """Track the next deadline, lock expiry or settings cache boundary."""
        self._clear_expiry()
        _, expires = self._setting_insights()
        if expires is not None:
            self._cancel_expiry = async_track_point_in_utc_time(
                self.hass, self._expire_insights, expires
            )

    @callback
    def _expire_insights(self, _now: datetime) -> None:
        """Rewrite only this select's state without requesting a refresh."""
        self._cancel_expiry = None
        self._handle_coordinator_update()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Recalculate local deadlines from the latest settings snapshot."""
        self._schedule_expiry()
        super()._handle_coordinator_update()

    @property
    def extra_state_attributes(self) -> dict[str, object] | None:
        """Keep request deadlines separate from pending and effective dates."""
        attributes, _ = self._setting_insights()
        setting = self._get_adjustable_setting()
        if setting is not None:
            attributes.update(
                is_change_request_possible=setting.updatable,
                change_request_effective_date=_iso(setting.update_delayed_till),
                upcoming_change=battery_state_value(setting.pending),
                upcoming_change_effective_date=_iso(
                    setting.pending_value_effective_from
                ),
            )
        return attributes or None

    async def _async_update_setting(self, api_key: str, option: str) -> None:
        """Send one setting change to the API and refresh on success.

        A setting that cannot be changed right now offers only its current
        value; selecting it sends nothing, and any other value is rejected.
        """
        setting = self._get_adjustable_setting()
        if setting is not None and not setting.updatable:
            if option == self.current_option:
                return
            raise HomeAssistantError(
                f"Smart battery {self._battery_id} {api_key} cannot be changed right now"
            )

        selectable_options = (
            {
                state
                for item in setting.options
                if getattr(item, "selectable", True)
                and (state := battery_state_value(getattr(item, "code", None)))
            }
            if setting is not None
            else set(self.entity_description.options or [])
        )
        if option not in selectable_options:
            # A non-selectable mode is retained in SelectEntity.options solely
            # to display the API's current value, not to authorize a mutation.
            if option == self.current_option:
                return
            _LOGGER.debug(
                "Rejected smart battery %s option missing from selectable options: %s",
                self.entity_description.key,
                self._safe_option_for_log(option),
            )
            raise HomeAssistantError(
                f"Smart battery setting {api_key} is not selectable for this battery"
            )

        # Only trusted catalog labels are logged; keep the original option
        # unchanged for the API mutation, including new upstream option codes.
        _LOGGER.debug(
            "Submitting a smart battery setting update (option: %s)",
            self._safe_option_for_log(option),
        )
        success = await self.coordinator.async_update_battery_settings(
            self._battery_id, {api_key: option.upper()}
        )
        if not success:
            raise HomeAssistantError(
                f"Frank Energie rejected the requested smart battery {api_key} change"
            )


class FrankEnergieBatteryModeSelect(FrankEnergieBatteryBaseSelect):
    """Select entity for controlling smart battery mode."""

    _setting_name = "battery_mode"

    def __init__(
        self,
        coordinator: FrankEnergieBatteryCoordinator,
        entry: ConfigEntry,
        battery_id: str,
        description: FrankEnergieSelectEntityDescription,
    ) -> None:
        """Initialize the select entity."""
        super().__init__(coordinator, entry, battery_id, description)
        self._attr_unique_id = f"{DOMAIN}_{battery_id}_battery_mode"

    @property
    def extra_state_attributes(self) -> dict[str, object] | None:
        """Expose battery-mode sensor settings and optional API change metadata."""
        batteries = self.coordinator.data.get(DATA_BATTERIES)
        settings = next(
            (
                getattr(battery, "settings", None)
                for battery in getattr(batteries, "batteries", ()) or ()
                if getattr(battery, "id", None) == self._battery_id
            ),
            None,
        )
        if settings is None:
            settings = self._get_settings()

        # The battery-mode sensor also serializes SmartBatterySettings with
        # asdict(). Preserve its field names and genuine null/unknown values.
        attributes: dict[str, object] = (
            asdict(settings) if is_dataclass(settings) else {}
        )
        attributes.update(super().extra_state_attributes or {})
        if attributes:
            attributes["attribution"] = ATTRIBUTION
        return attributes or None

    async def async_select_option(self, option: str) -> None:
        """Update battery mode via mutation."""
        await self._async_update_setting("batteryMode", option)


class FrankEnergieBatteryStrategySelect(FrankEnergieBatteryBaseSelect):
    """Select entity for controlling smart battery trading strategy."""

    _setting_name = "imbalance_trading_strategy"

    def __init__(
        self,
        coordinator: FrankEnergieBatteryCoordinator,
        entry: ConfigEntry,
        battery_id: str,
        description: FrankEnergieSelectEntityDescription,
    ) -> None:
        """Initialize the select entity."""
        super().__init__(coordinator, entry, battery_id, description)
        self._attr_unique_id = f"{DOMAIN}_{battery_id}_battery_strategy"

    @property
    def available(self) -> bool:
        """Return True while the battery is in a trading mode."""
        if not super().available:
            return False
        return (
            battery_mode_state(self.coordinator.data, self._battery_id)
            in BATTERY_TRADING_MODES
        )

    async def async_select_option(self, option: str) -> None:
        """Update battery trading strategy via mutation."""
        await self._async_update_setting("imbalanceTradingStrategy", option)


class FrankEnergieEnodeChargingModeSelect(
    CoordinatorEntity[FrankEnergieCoordinator], SelectEntity
):
    """Select entity for controlling EV charging mode."""

    entity_description: FrankEnergieSelectEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: FrankEnergieCoordinator,
        entry: ConfigEntry,
        vehicle_id: str,
        description: FrankEnergieSelectEntityDescription,
    ) -> None:
        """Initialize the select entity."""
        super().__init__(coordinator)
        self.entity_description = description
        self._entry = entry
        self._vehicle_id = vehicle_id
        self._attr_unique_id = f"{DOMAIN}_{vehicle_id}_enode_charging_mode"

        enode_vehicles = coordinator.data.get(DATA_ENODE_VEHICLES)
        vehicle = (
            next((v for v in enode_vehicles.vehicles if v.id == vehicle_id), None)
            if enode_vehicles and enode_vehicles.vehicles
            else None
        )

        brand = (
            vehicle.information.brand
            if vehicle and vehicle.information
            else MANUFACTURER_FRANK_ENERGIE
        )
        model = (
            vehicle.information.model if vehicle and vehicle.information else "Vehicle"
        )
        name = (
            f"{brand} {model}".strip() if (brand or model) else f"Vehicle {vehicle_id}"
        )

        self._attr_device_info = DeviceInfo(
            identifiers=inventory_device_identifiers(
                entry.entry_id, "vehicle", vehicle_id
            ),
            manufacturer=brand,
            model=model,
            name=name,
        )

    def _get_vehicle(self) -> Any | None:
        """Fetch the Enode vehicle instance from the coordinator data."""
        enode_vehicles = self.coordinator.data.get(DATA_ENODE_VEHICLES)
        if not enode_vehicles or not enode_vehicles.vehicles:
            return None
        return next(
            (v for v in enode_vehicles.vehicles if v.id == self._vehicle_id), None
        )

    @property
    def current_option(self) -> str | None:
        """Return the current charging mode."""
        vehicle = self._get_vehicle()
        if not vehicle or not vehicle.charge_settings:
            return None
        return (
            "smart_charging"
            if vehicle.charge_settings.is_smart_charging_enabled
            else "boost_charging"
        )

    async def async_select_option(self, option: str) -> None:
        """Update charging mode via mutation."""
        if option not in self.options:
            _LOGGER.error("Invalid charging mode selected: %s", option)
            return

        if option == self.current_option:
            return

        vehicle = self._get_vehicle()
        if not vehicle or not vehicle.charge_settings:
            _LOGGER.error(
                "Cannot change charging mode: vehicle %s not found or has no charge settings",
                self._vehicle_id,
            )
            return

        is_smart = option == "smart_charging"

        success = await self.coordinator.async_update_enode_charge_settings(
            self._vehicle_id,
            True,
            {"isSmartChargingEnabled": is_smart},
        )
        if success:
            await self.coordinator.async_request_refresh()
        else:
            _LOGGER.error(
                "Failed to update charge settings for vehicle %s", self._vehicle_id
            )


class FrankEnergieEnodeChargerChargingModeSelect(
    CoordinatorEntity[FrankEnergieCoordinator], SelectEntity
):
    """Select entity for controlling EV charger charging mode."""

    entity_description: FrankEnergieSelectEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: FrankEnergieCoordinator,
        entry: ConfigEntry,
        charger_id: str,
        description: FrankEnergieSelectEntityDescription,
    ) -> None:
        """Initialize the select entity."""
        super().__init__(coordinator)
        self.entity_description = description
        self._entry = entry
        self._charger_id = charger_id
        self._attr_unique_id = f"{DOMAIN}_{charger_id}_enode_charging_mode"

        # Device Info registration
        enode_chargers = coordinator.data.get(DATA_ENODE_CHARGERS)
        charger = (
            next((c for c in enode_chargers.chargers if c.id == charger_id), None)
            if enode_chargers and getattr(enode_chargers, "chargers", None)
            else None
        )

        info = (
            charger.information
            if charger
            and getattr(charger, "information", None)
            and isinstance(charger.information, dict)
            else {}
        )
        brand = info.get("brand") or MANUFACTURER_FRANK_ENERGIE
        model = info.get("model") or "Charger"
        name = (
            f"{brand} {model}".strip() if (brand or model) else f"Charger {charger_id}"
        )

        self._attr_device_info = DeviceInfo(
            identifiers=inventory_device_identifiers(
                entry.entry_id, "charger", charger_id
            ),
            manufacturer=brand,
            model=model,
            name=name,
        )

    def _get_charger(self) -> EnodeCharger | None:
        """Return the Enode charger object if it exists."""
        enode_chargers = self.coordinator.data.get(DATA_ENODE_CHARGERS)
        if not enode_chargers or not getattr(enode_chargers, "chargers", None):
            return None
        return next(
            (c for c in enode_chargers.chargers if c.id == self._charger_id), None
        )

    @property
    def current_option(self) -> str | None:
        """Return the current charging mode."""
        charger = self._get_charger()
        if not charger or not charger.charge_settings:
            return None
        return (
            "smart_charging"
            if charger.charge_settings.is_smart_charging_enabled
            else "boost_charging"
        )

    async def async_select_option(self, option: str) -> None:
        """Update charging mode via mutation."""
        if option not in self.options:
            _LOGGER.error("Invalid charging mode selected: %s", option)
            return

        if option == self.current_option:
            return

        charger = self._get_charger()
        if not charger or not charger.charge_settings:
            _LOGGER.error(
                "Cannot change charging mode: charger %s not found or has no charge settings",
                self._charger_id,
            )
            return

        is_smart = option == "smart_charging"

        _LOGGER.debug(
            "Setting EV charging mode for charger %s to %s", self._charger_id, option
        )
        success = await self.coordinator.async_update_enode_charge_settings(
            self._charger_id, False, {"isSmartChargingEnabled": is_smart}
        )

        if success:
            if self.hass:
                self.async_write_ha_state()
        else:
            _LOGGER.error(
                "Failed to set EV charging mode for charger %s to %s",
                self._charger_id,
                option,
            )
