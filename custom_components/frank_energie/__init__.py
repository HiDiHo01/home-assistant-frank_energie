"""The Frank Energie component."""
# __init__.py
# version 2026.06.15

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, time
from collections.abc import Coroutine
from typing import Any, Final
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_ACCESS_TOKEN, CONF_TOKEN, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_utc_time_change
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util
from python_frank_energie import FrankEnergie
from python_frank_energie.exceptions import AuthException, RateLimitException
from python_frank_energie.models import UserSites

from .const import (
    CONFIG_ENTRY_MINOR_VERSION,
    CONFIG_ENTRY_VERSION,
    CONF_COORDINATOR,
    CONF_RESOLUTION,
    DATA_INSIGHT_PERIOD,
    DEFAULT_RESOLUTION,
    DOMAIN,
    SERVICE_NAME_BATTERY_SESSIONS,
    TIMEZONE_AMSTERDAM,
    TOMORROW_PUBLICATION_HOUR_LOCAL,
)
from .coordinator import (
    FrankEnergieCoordinator,
    FrankEnergieSettingsCoordinator,
    FrankEnergiePriceCoordinator,
    FrankEnergieBatteryCoordinator,
    FrankEnergieBatterySessionCoordinator,
    FrankEnergieChargerCoordinator,
    FrankEnergiePVCoordinator,
    FrankEnergieVehicleCoordinator,
    FrankEnergieStatisticsCoordinator,
    FrankEnergieInvoiceCoordinator,
)
from .device_inventory import INVENTORY_SPECS, async_identify_inventory_device
from .exceptions import NoSuitableSitesFoundError
from .helpers import price_cache_store
from .rate_limit import (
    FrankEnergieSetupData,
    get_rate_limit_state,
    remove_rate_limit_state,
)
from .services import async_setup_services
from .smart_hvac import FrankEnergieSmartHvacCoordinator
from .usage_history import async_remove_usage_history

_LOGGER = logging.getLogger(__name__)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PRICE_RELEASE_HOUR_UTC: Final[int] = 11


@dataclass
class FrankEnergieEntryData(FrankEnergieSetupData):
    """Runtime data stored on a ConfigEntry."""

    coordinator: FrankEnergieCoordinator
    settings_coordinator: FrankEnergieSettingsCoordinator
    price_coordinator: FrankEnergiePriceCoordinator
    battery_coordinator: FrankEnergieBatteryCoordinator
    charger_coordinator: FrankEnergieChargerCoordinator
    pv_coordinator: FrankEnergiePVCoordinator
    vehicle_coordinator: FrankEnergieVehicleCoordinator
    statistics_coordinator: FrankEnergieStatisticsCoordinator
    invoice_coordinator: FrankEnergieInvoiceCoordinator
    battery_session_coordinators: dict[str, FrankEnergieBatterySessionCoordinator] = (
        field(default_factory=dict)
    )
    smart_hvac_coordinator: FrankEnergieSmartHvacCoordinator | None = None
    stale_device_absences: dict[str, int] = field(default_factory=dict)


# Sensor must be listed separately — see _async_forward_entry_setups below.
_DEPENDENT_PLATFORMS: list[str] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.DATE,
    Platform.DATETIME,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.TEXT,
]
PLATFORMS: list[str] = [Platform.SENSOR] + _DEPENDENT_PLATFORMS


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions shared by all Frank Energie config entries."""
    async_setup_services(hass)
    return True


# Home Assistant awaits this hook; config-entry updates are synchronous callbacks.
async def async_migrate_entry(  # NOSONAR(S7503)
    hass: HomeAssistant,
    entry: ConfigEntry[FrankEnergieEntryData],
) -> bool:
    """Upgrade stored options without changing credentials or entry identity."""
    if entry.version > CONFIG_ENTRY_VERSION:
        return False

    if (
        entry.version == CONFIG_ENTRY_VERSION
        and entry.minor_version >= CONFIG_ENTRY_MINOR_VERSION
    ):
        return True

    migrated_options = dict(entry.options)
    if entry.version < CONFIG_ENTRY_VERSION:
        migrated_options.setdefault(CONF_RESOLUTION, DEFAULT_RESOLUTION)

    hass.config_entries.async_update_entry(
        entry,
        options=migrated_options,
        version=CONFIG_ENTRY_VERSION,
        minor_version=CONFIG_ENTRY_MINOR_VERSION,
    )
    return True


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry[FrankEnergieEntryData],
) -> bool:
    """Set up the Frank Energie component from a config entry."""
    _LOGGER.debug("Setting up Frank Energie component for entry: %s", entry.entry_id)
    component = FrankEnergieComponent(hass, entry)
    return await component.setup()


async def async_unload_entry(
    hass: HomeAssistant,
    entry: ConfigEntry[FrankEnergieEntryData],
) -> bool:
    """Handle removal of an entry."""
    _LOGGER.debug("Unloading entry: %s", entry.entry_id)

    if unload_ok := await hass.config_entries.async_unload_platforms(
        entry,
        PLATFORMS,
    ):
        hass.data.setdefault(DOMAIN, {}).pop(
            entry.entry_id,
            None,
        )

    return unload_ok


async def async_remove_entry(
    hass: HomeAssistant,
    entry: ConfigEntry[FrankEnergieEntryData],
) -> None:
    """Remove persistent data and shared entry state after permanent removal."""
    _LOGGER.debug("Removing entry: %s", entry.entry_id)
    await price_cache_store(hass, entry.entry_id).async_remove()
    await async_remove_usage_history(hass, entry.entry_id)
    remove_rate_limit_state(hass, entry.entry_id)
    from .usage_statistics import async_remove_import_state

    await async_remove_import_state(hass, entry)


def _is_unused_service_device(
    hass: HomeAssistant,
    entry: ConfigEntry[FrankEnergieEntryData],
    device_entry: dr.DeviceEntry,
) -> bool:
    """Permit deletion only for an unreferenced, entry-owned service device."""
    if (
        entry.domain != DOMAIN
        or device_entry.config_entry_id != entry.entry_id
        or device_entry.entry_type is not dr.DeviceEntryType.SERVICE
        or device_entry.connections
        or len(device_entry.identifiers) != 1
    ):
        return False

    domain, identifier = next(iter(device_entry.identifiers))
    if domain != DOMAIN or not (
        identifier == entry.entry_id or identifier.startswith(f"{entry.entry_id}_")
    ):
        return False

    registry = dr.async_get(hass)
    if (
        registry.async_get(
            device_entry.id,
            include_child_devices=False,
            include_composite_devices=False,
        )
        is not device_entry
    ):
        return False

    if er.async_entries_for_device(
        er.async_get(hass), device_entry.id, include_disabled_entities=True
    ):
        return False

    return not (
        any(device.via_device_id == device_entry.id for device in registry.devices)
        or dr.async_entries_for_parent_device(registry, device_entry.id)
    )


def _is_device_removal_safe(
    hass: HomeAssistant,
    entry: ConfigEntry[FrankEnergieEntryData],
    device_entry: dr.DeviceEntry,
) -> bool:
    """Validate two absences using owned provider identities and device kinds."""
    if entry.state is not ConfigEntryState.LOADED or entry.runtime_data is None:
        return False

    identified = async_identify_inventory_device(hass, entry, device_entry)
    if identified is None:
        return False

    kind, identifier = identified
    runtime_data = entry.runtime_data
    coordinator = getattr(
        runtime_data, INVENTORY_SPECS[kind].coordinator_attribute, None
    )
    if coordinator is None:
        return False
    return (
        coordinator.last_update_success
        and coordinator.verified_inventory_ids is not None
        and identifier not in coordinator.verified_inventory_ids
        and runtime_data.stale_device_absences.get(f"{kind}:{device_entry.id}", 0) >= 2
    )


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    entry: ConfigEntry[FrankEnergieEntryData],
    device_entry: dr.DeviceEntry,
) -> bool:
    """Allow empty service groups and require live evidence for hardware removal.

    Service devices are removable only without entities or dependent devices.
    Physical hardware still needs two confirmed absences and a fresh inventory
    before Home Assistant may delete it. This hook never deletes devices itself.
    """
    if device_entry.entry_type is dr.DeviceEntryType.SERVICE:
        return _is_unused_service_device(hass, entry, device_entry)

    if not _is_device_removal_safe(hass, entry, device_entry):
        return False

    identified = async_identify_inventory_device(hass, entry, device_entry)
    if identified is None or entry.runtime_data is None:
        return False
    kind, _ = identified
    runtime_data = entry.runtime_data
    coordinator = getattr(
        runtime_data, INVENTORY_SPECS[kind].coordinator_attribute, None
    )
    if coordinator is None:
        return False
    previous_inventory = coordinator.verified_inventory_ids
    previous_site_reference = coordinator.site_reference
    try:
        await coordinator.async_refresh()
    except Exception:  # noqa: BLE001 - a failed refresh must deny removal
        _LOGGER.warning("Unable to revalidate hardware inventory for removal")
        return False

    current_device = dr.async_get(hass).async_get(device_entry.id)
    if (
        current_device is None
        or async_identify_inventory_device(hass, entry, current_device) != identified
        or current_device.config_entry_id != device_entry.config_entry_id
        or entry.runtime_data is not runtime_data
        or coordinator.site_reference != previous_site_reference
        or coordinator.verified_inventory_ids is previous_inventory
    ):
        return False
    return _is_device_removal_safe(hass, entry, current_device)


class FrankEnergieComponent:  # pylint: disable=too-few-public-methods
    """Core setup handler for the Frank Energie component."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry[FrankEnergieEntryData]
    ) -> None:
        """Initialize the Frank Energie component."""
        self.hass = hass
        self.entry = entry

    async def _schedule_aligned_updates(
        self,
        price_coordinator: FrankEnergiePriceCoordinator,
    ) -> None:
        """Align price updates and expire rolling Insight consumption at midnight."""

        async def _async_aligned_refresh(
            _: datetime,
        ) -> None:
            # Check for midnight local TIMEZONE_AMSTERDAM rollover
            now_local = dt_util.now(ZoneInfo(TIMEZONE_AMSTERDAM))
            if now_local.hour == 0 and now_local.minute == 0:
                _LOGGER.info(
                    "Midnight local time: promoting tomorrow's prices to today"
                )
                price_coordinator.promote_tomorrow_prices()
                # Yesterday changes without a selector write or a new API request.
                statistics = self.entry.runtime_data.statistics_coordinator
                cached_period = statistics.data.get(DATA_INSIGHT_PERIOD)
                if cached_period and cached_period != statistics.insight_period:
                    statistics.async_update_listeners()

            # Every aligned tick across the price release window explicitly
            # triggers a refresh, not just the exact 13:00 one. A single
            # exact-tick trigger is a single point of failure: if this
            # listener's registration (the last step of a slow startup) loses
            # the race against the exact 13:00:00 boundary, that tick is
            # gone for good and nothing else was scheduled to try again until
            # the next day. FrankEnergiePriceCoordinator's _async_update_data
            # already short-circuits both today's and tomorrow's fetch to a
            # no-op once genuinely up to date, so the extra calls on ticks
            # where nothing changed cost nothing.
            if (
                time(TOMORROW_PUBLICATION_HOUR_LOCAL, 0)
                <= now_local.time()
                < time(15, 0)
            ):
                # Debug, not info: this now fires up to 8x/day, and
                # _refresh_tomorrow_cache already logs its own outcome
                # (fetched vs. already cached, skip) at the appropriate level.
                _LOGGER.debug(
                    "Price release window local time: explicitly triggering price fetch"
                )
                await price_coordinator.async_request_refresh()
            else:
                # Trigger sensor state updates using cached data
                price_coordinator.async_update_listeners()

            # Skip non-hour ticks dynamically when resolution is hourly
            if price_coordinator.resolution != "PT15M" and now_local.minute != 0:
                return

        unsub = async_track_utc_time_change(
            self.hass,
            _async_aligned_refresh,
            minute=[0, 15, 30, 45],
            second=0,
        )

        self.entry.async_on_unload(unsub)

    async def setup(self) -> bool:
        """Initialize coordinators and load the platforms for this config entry.

        Refresh settings first. Start Smart Heating polling for authenticated
        entries with a selected delivery site.
        """
        _LOGGER.debug("Setting up Frank Energie component")

        # For backwards compatibility, update the unique ID
        self._update_unique_id()

        # Clean up the obsolete "Frank Energie - Battery Sessions" umbrella device
        # from the registry; session sensors are grouped under their individual
        # battery devices now. The "Batteries" and "Chargers" service devices are
        # NOT obsolete - they carry the aggregate sensors and are the parent the
        # per-battery / per-charger child devices link to via `via_device_id`.
        device_registry = dr.async_get(self.hass)
        identifier = (DOMAIN, f"{self.entry.entry_id}_{SERVICE_NAME_BATTERY_SESSIONS}")
        device = device_registry.async_get_device_by_identifier(
            identifier, config_entry_id=self.entry.entry_id
        )

        if device:
            device_registry.async_remove_device(device.id)
            _LOGGER.debug("Removed obsolete Battery Sessions umbrella device")

        # Create API and Coordinators
        _LOGGER.debug("Creating Frank Energie API instance")
        clientsession = async_get_clientsession(self.hass)
        api = FrankEnergie(
            clientsession=clientsession,
            auth_token=self.entry.data.get(CONF_ACCESS_TOKEN),
            refresh_token=self.entry.data.get(CONF_TOKEN),
        )

        settings_coordinator = FrankEnergieSettingsCoordinator(
            self.hass, self.entry, api
        )
        price_coordinator = FrankEnergiePriceCoordinator(
            self.hass, self.entry, api, settings_coordinator
        )
        battery_coordinator = FrankEnergieBatteryCoordinator(
            self.hass, self.entry, api, settings_coordinator
        )
        charger_coordinator = FrankEnergieChargerCoordinator(
            self.hass, self.entry, api, settings_coordinator
        )
        pv_coordinator = FrankEnergiePVCoordinator(
            self.hass, self.entry, api, settings_coordinator
        )
        vehicle_coordinator = FrankEnergieVehicleCoordinator(
            self.hass, self.entry, api, settings_coordinator
        )
        statistics_coordinator = FrankEnergieStatisticsCoordinator(
            self.hass, self.entry, api, settings_coordinator
        )
        invoice_coordinator = FrankEnergieInvoiceCoordinator(
            self.hass, self.entry, api, settings_coordinator
        )

        try:
            await self._select_site_reference(settings_coordinator)

            # Runtime is published before concurrent refreshes and platform setup.
            await self._save_coordinator_to_hass_data(
                settings_coordinator,
                price_coordinator,
                battery_coordinator,
                charger_coordinator,
                pv_coordinator,
                vehicle_coordinator,
                statistics_coordinator,
                invoice_coordinator,
            )

            # The other coordinators can refresh concurrently once settings are ready.
            _LOGGER.debug("Performing initial refresh for sub-coordinators")
            await settings_coordinator.async_config_entry_first_refresh()
            refreshes = [
                price_coordinator.async_config_entry_first_refresh(),
                statistics_coordinator.async_config_entry_first_refresh(),
                invoice_coordinator.async_refresh_initial_invoices(),
                battery_coordinator.async_config_entry_first_refresh(),
                charger_coordinator.async_config_entry_first_refresh(),
                pv_coordinator.async_config_entry_first_refresh(),
                vehicle_coordinator.async_config_entry_first_refresh(),
            ]
            if api.is_authenticated and (
                site_reference := settings_coordinator.site_reference
            ):
                smart_hvac_coordinator = FrankEnergieSmartHvacCoordinator(
                    self.hass, self.entry, api, site_reference
                )
                self.entry.runtime_data.smart_hvac_coordinator = smart_hvac_coordinator
                refreshes.append(
                    smart_hvac_coordinator.async_config_entry_first_refresh()
                )
            await self._async_refresh_coordinators(refreshes)

            # Forward entry setups to platforms
            _LOGGER.debug("Forwarding entry setups to platforms")
            await self._async_forward_entry_setups()
            _LOGGER.debug("Finished forwarding entry setups to platforms")

            # Schedule updates aligned to price slot boundaries for price coordinator
            _LOGGER.debug("Scheduling aligned updates for price coordinator")
            await self._schedule_aligned_updates(price_coordinator)
            return True
        except BaseException as err:
            # Failed or cancelled setup must not publish a partial runtime.
            # Keep server-provided cooldowns in the entry-scoped rate-limit store.
            self.hass.data.setdefault(DOMAIN, {}).pop(self.entry.entry_id, None)
            if hasattr(self.entry, "runtime_data"):
                del self.entry.runtime_data
            if isinstance(err, RateLimitException):
                raise ConfigEntryNotReady("Frank Energie API rate limited") from None
            raise

    async def _async_refresh_coordinators(
        self, refreshes: list[Coroutine[Any, Any, None]]
    ) -> None:
        """Cancel and await every initial refresh on failure or cancellation."""
        tasks = [
            self.hass.async_create_task(refresh, f"{DOMAIN} initial refresh")
            for refresh in refreshes
        ]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            # gather() propagates first errors without cancelling other tasks.
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    def _update_unique_id(self) -> None:
        """Update the unique ID of the config entry."""
        if (
            self.entry.unique_id is None
            or self.entry.unique_id == "frank_energie_component"
        ):
            self.hass.config_entries.async_update_entry(
                self.entry, unique_id="frank_energie"
            )

    async def _select_site_reference(
        self, coordinator: FrankEnergieCoordinator
    ) -> None:
        """Get access token from entry data or options and select site reference of not already set"""
        """Ensure a site reference is selected and stored in entry data."""
        """Select the site reference for the coordinator."""
        """In Home Assistant worden deze attributen als volgt gebruikt:
        entry.data: bevat de gegevens die tijdens de initiële configuratie zijn opgeslagen (via config_flow).
        entry.options: bevat de gegevens die via een options flow zijn aangepast/nageleverd."""
        _LOGGER.debug("Selecting site reference for coordinator")

        access_token = self.entry.options.get(CONF_ACCESS_TOKEN) or self.entry.data.get(
            CONF_ACCESS_TOKEN
        )

        site_reference = self.entry.data.get("site_reference")

        if site_reference is not None:
            if "@" in self.entry.title or self.entry.title == "Frank Energie":
                _LOGGER.info(
                    "Config entry title is email or default; restoring site address title"
                )
                try:
                    _, title = await self._get_site_reference_and_title(coordinator)
                    if title and isinstance(title, str) and title != "Onbekend adres":
                        self.hass.config_entries.async_update_entry(
                            self.entry, title=title
                        )
                except Exception as ex:
                    _LOGGER.warning("Could not restore site title: %s", ex)
            return

        if self.entry.data.get("site_reference") is None and access_token:
            site_reference, title = await self._get_site_reference_and_title(
                coordinator
            )
            if not site_reference:
                raise NoSuitableSitesFoundError(
                    "No suitable sites found for this account"
                )

            # Controleer of de titel correct is gegenereerd
            if not isinstance(title, str):
                _LOGGER.warning(
                    "Failed to generate a delivery site title for entry %s",
                    self.entry.entry_id,
                )
                return

            _LOGGER.debug("Selected delivery site for entry %s", self.entry.entry_id)
            # Update entry data and title using async_update_entry method
            self.hass.config_entries.async_update_entry(
                self.entry,
                data={**self.entry.data, "site_reference": site_reference},
                title=title,
            )

    async def _get_site_reference_and_title(
        self, coordinator: FrankEnergieCoordinator
    ) -> tuple[str, str]:
        """Fetch site reference and human-readable title."""
        _LOGGER.debug("Getting site reference and title for coordinator")

        try:
            # Haal de 'UserSites' gegevens op van de coordinator API
            user_sites_data: UserSites = await coordinator.async_api_call(
                "UserSites", coordinator.api.UserSites
            )
        except AuthException:
            coordinator.rate_limits.check_authentication_recovery()
            _LOGGER.debug(
                "Authentication failed during site fetch, attempting token renewal"
            )
            try:
                await coordinator._try_renew_token()
                user_sites_data = await coordinator.async_api_call(
                    "UserSites", coordinator.api.UserSites
                )
            except RateLimitException:
                raise
            except Exception as renew_ex:
                _LOGGER.exception("Token renewal failed during setup: %s", renew_ex)
                raise ConfigEntryAuthFailed from renew_ex

        # Haal de bezorgsites op uit de 'UserSites' gegevens
        user_sites = user_sites_data.deliverySites

        # Controleer of er bezorgsites zijn gevonden
        if not user_sites:
            raise NoSuitableSitesFoundError(
                "No suitable delivery sites found for this account"
            )

        # Selecteer de bezorgsite
        if len(user_sites) > 1:
            _LOGGER.warning(
                "Multiple delivery sites found; defaulting to the first one. "
                "Create an issue on github if you need support for multiple sites."
            )
            selected_site = user_sites[0]
        else:
            # Selecteer de eerste bezorgsite
            selected_site = user_sites[0]

        # Genereer een titel op basis van de adresgegevens van de bezorgsite
        address = getattr(selected_site, "address", None)
        street = getattr(address, "street", "")
        number = getattr(address, "houseNumber", "")
        addition = getattr(address, "houseNumberAddition", "") or ""

        title = " ".join(p for p in [street, f"{number}{addition}"] if p)

        reference = str(getattr(selected_site, "reference", user_sites_data.reference))

        _LOGGER.debug("Generated delivery site title for entry %s", self.entry.entry_id)
        return reference, title

    async def _async_forward_entry_setups(self) -> None:
        """Forward entry setups to appropriate platforms.

        The sensor platform is set up first and awaited before the dependent
        platforms (binary_sensor, button, switch, datetime) run. This ensures
        all parent service devices (Frank Energie - Batteries, Chargers, etc.)
        are registered in the device registry before child devices attempt to
        link to them via via_device_id.
        """
        _LOGGER.debug("Starting to forward entry setups to platforms")
        try:
            # 1. Register all sensor (parent) devices first.
            await self.hass.config_entries.async_forward_entry_setups(
                self.entry, [Platform.SENSOR]
            )
            # 2. Now set up all remaining platforms concurrently.
            await self.hass.config_entries.async_forward_entry_setups(
                self.entry, _DEPENDENT_PLATFORMS
            )
            _LOGGER.debug("Successfully forwarded entry setups to platforms")
        except BaseException:
            # The sensor platform may have loaded before a dependent one fails.
            # Restore the platform lifecycle without masking the original error.
            try:
                if not await self.hass.config_entries.async_unload_platforms(
                    self.entry, PLATFORMS
                ):
                    _LOGGER.error("Partial platform setup rollback was refused")
            except Exception:
                _LOGGER.error("Failed to roll back partial platform setup")
            raise

    async def _save_coordinator_to_hass_data(
        self,
        settings_coordinator: FrankEnergieSettingsCoordinator,
        price_coordinator: FrankEnergiePriceCoordinator,
        battery_coordinator: FrankEnergieBatteryCoordinator,
        charger_coordinator: FrankEnergieChargerCoordinator,
        pv_coordinator: FrankEnergiePVCoordinator,
        vehicle_coordinator: FrankEnergieVehicleCoordinator,
        statistics_coordinator: FrankEnergieStatisticsCoordinator,
        invoice_coordinator: FrankEnergieInvoiceCoordinator,
    ) -> None:
        """Save the coordinators to the Home Assistant data."""
        _LOGGER.debug("Saving coordinators to Home Assistant data (entry.runtime_data)")
        hass_data = self.hass.data.setdefault(DOMAIN, {})
        hass_data[self.entry.entry_id] = {
            CONF_COORDINATOR: price_coordinator,
        }

        self.entry.runtime_data = FrankEnergieEntryData(
            rate_limits=get_rate_limit_state(self.hass, self.entry),
            coordinator=price_coordinator,
            settings_coordinator=settings_coordinator,
            price_coordinator=price_coordinator,
            battery_coordinator=battery_coordinator,
            charger_coordinator=charger_coordinator,
            pv_coordinator=pv_coordinator,
            vehicle_coordinator=vehicle_coordinator,
            statistics_coordinator=statistics_coordinator,
            invoice_coordinator=invoice_coordinator,
        )

    def _remove_entry_from_hass_data(self) -> None:
        """Remove the entry from the Home Assistant data."""
        _LOGGER.debug("Removing entry from Home Assistant data")
        self.hass.data[DOMAIN].pop(
            self.entry.entry_id, None
        )  # Ensure no KeyError if entry_id does not exist
