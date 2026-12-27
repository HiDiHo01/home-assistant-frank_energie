"""Helper functions for the Frank Energie integration."""
# helpers.py
# version: 2026.6.16

from __future__ import annotations

import base64
import hashlib
import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Final, Protocol
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet, InvalidToken  # type: ignore[import]
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.storage import Store

from .const import (
    API_CONF_URL,
    COMPONENT_TITLE,
    DATA_BATTERY_DETAILS,
    DATA_BATTERY_SETTINGS,
    DOMAIN,
    SERVICE_NAME_PRICES,
    TIMEZONE_AMSTERDAM,
    UNIT_GAS_BE,
    UNIT_GAS_NL,
    VERSION,
)
from .exceptions import EncryptionError

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from python_frank_energie.models import (
        ChargeSettings,
        DeliverySite,
        Price,
        PriceData,
    )

_LOGGER = logging.getLogger(__name__)


class AdjustableBatterySetting(Protocol):
    """One block of python-frank-energie's ``SmartBatteryAdjustableSettings``.

    Typed structurally so the integration also runs on library releases that
    predate the model.
    """

    current: object
    updatable: bool
    options: Sequence[object]
    pending: object
    pending_value_effective_from: datetime | None
    update_delayed_till: datetime | None


def battery_state_value(value: object) -> str | None:
    """Return an API enum value as a lowercase state, or None when absent or unknown.

    Library enums are ``StrEnum``s; anything that is not a string is not a state.
    """
    if not isinstance(value, str) or not value:
        return None
    state = value.lower()
    return None if state == "unknown" else state


def battery_details_settings(
    data: Mapping[str, object] | None, battery_id: str
) -> object | None:
    """Return a battery's current settings from the battery details query."""
    details = (data or {}).get(DATA_BATTERY_DETAILS)
    for battery in details if isinstance(details, list) else []:
        smart_battery = getattr(battery, "smart_battery", None)
        if smart_battery is not None and smart_battery.id == battery_id:
            return smart_battery.settings
    return None


def battery_mode_state(
    data: Mapping[str, object] | None, battery_id: str
) -> str | None:
    """Return a battery's current mode as a state.

    Prefers the details query, which refreshes every poll, and falls back to
    the last known per-battery settings when the details report no known mode.
    """
    mode = battery_state_value(
        getattr(battery_details_settings(data, battery_id), "battery_mode", None)
    )
    if mode is None and (
        setting := battery_adjustable_setting(data, battery_id, "battery_mode")
    ):
        mode = battery_state_value(setting.current)
    return mode


def battery_adjustable_setting(
    data: Mapping[str, object] | None, battery_id: str, name: str
) -> AdjustableBatterySetting | None:
    """Return one setting block of a battery's ``smartBatterySettings``, if known."""
    by_battery = (data or {}).get(DATA_BATTERY_SETTINGS)
    if not isinstance(by_battery, dict):
        return None
    return getattr(by_battery.get(battery_id), name, None)


PER_UNIT_TO_UNIT: Final[dict[str, str]] = {
    "M3": UNIT_GAS_NL,
    "KWH": UNIT_GAS_BE,
}

PRICE_CACHE_STORE_VERSION: Final[int] = 1


def api_maintenance_active(now_utc: datetime) -> bool:
    """Return whether Frank Energie is in its daily UTC maintenance window."""
    return now_utc.hour == 0


def price_date_window(
    day: date, *, tomorrow_gas: bool = False
) -> tuple[datetime, datetime]:
    """Return UTC bounds for the published Amsterdam-local price window."""
    local_zone = ZoneInfo(TIMEZONE_AMSTERDAM)
    end_day = day if tomorrow_gas else day + timedelta(days=1)
    end_time = time(6) if tomorrow_gas else time.min
    return (
        datetime.combine(day, time.min, local_zone).astimezone(UTC),
        datetime.combine(end_day, end_time, local_zone).astimezone(UTC),
    )


def prices_covering_window(
    series: PriceData | None, start: datetime, end: datetime
) -> list[Price]:
    """Return the original intervals if they cover the UTC window continuously."""
    if series is None or not series.all:
        return []

    covered_until = start
    periods: list[Price] = []
    for price in sorted(series.all, key=lambda item: item.date_from.astimezone(UTC)):
        if price.date_from.utcoffset() is None or price.date_till.utcoffset() is None:
            return []
        price_start = price.date_from.astimezone(UTC)
        price_end = price.date_till.astimezone(UTC)
        if price_end <= price_start:
            return []
        if price_end <= start or price_start >= end:
            continue
        if max(price_start, start) != covered_until:
            return []
        covered_until = min(price_end, end)
        periods.append(price)

    return periods if covered_until == end else []


def known_site_contracts(site: DeliverySite | None) -> set[str] | None:
    """Return the selected site's supported contracts when metadata is usable."""
    if site is None:
        return None
    return {kind for kind in ("ELECTRICITY", "GAS") if kind in site.segments} or None


@callback
def async_sync_contract_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    entity_domain: str,
    supported_unique_ids: dict[str, bool],
    *,
    enabled_by_default: set[str] | None = None,
) -> None:
    """Update contract-owned registry disables without overriding user choices."""
    registry = er.async_get(hass)
    for registered in er.async_entries_for_config_entry(registry, entry.entry_id):
        if registered.platform != DOMAIN or registered.domain != entity_domain:
            continue
        supported = supported_unique_ids.get(registered.unique_id)
        if supported is False and registered.disabled_by is None:
            registry.async_update_entity(
                registered.entity_id,
                disabled_by=er.RegistryEntryDisabler.INTEGRATION,
            )
        elif (
            supported is True
            and registered.disabled_by == er.RegistryEntryDisabler.INTEGRATION
            and enabled_by_default is not None
            and registered.unique_id in enabled_by_default
        ):
            registry.async_update_entity(registered.entity_id, disabled_by=None)


def price_cache_store(hass: HomeAssistant, entry_id: str) -> Store:
    """Return the Store used for a config entry's cached price data.

    Shared by FrankEnergiePriceCoordinator (creation) and async_remove_entry
    (cleanup on entry removal) so both always target the exact same file —
    a version bump or key-format change made in only one place would
    otherwise leave the removal path silently cleaning up nothing.
    """
    return Store(hass, PRICE_CACHE_STORE_VERSION, f"{DOMAIN}_prices_{entry_id}")


def log_api_exception(
    logger: logging.Logger, message: str, error: Exception, *args: object
) -> None:
    """Preserve useful traceback frames without logging private provider text."""
    sanitized_error = RuntimeError(f"{type(error).__name__}: provider details omitted")
    logger.exception(
        message,
        *args,
        exc_info=(RuntimeError, sanitized_error, error.__traceback__),
    )


def resolve_gas_unit(per_unit: str | None) -> str:
    """Return the Home Assistant gas unit for an API perUnit value."""

    if per_unit is None:
        return UNIT_GAS_NL

    unit = PER_UNIT_TO_UNIT.get(per_unit.upper())

    if unit is None:
        _LOGGER.warning(
            "Unsupported gas perUnit value received from API: %s",
            per_unit,
        )
        return UNIT_GAS_NL

    return unit


def build_charge_settings_input(
    settings: ChargeSettings,
) -> dict[str, object]:
    """Build the full charge settings dict required by the mutation.

    All 13 fields must be present — the API does not support partial updates.
    """
    return {
        "id": settings.id,
        "deadline": settings.deadline.isoformat() if settings.deadline else None,
        "isSmartChargingEnabled": settings.is_smart_charging_enabled,
        "isSolarChargingEnabled": settings.is_solar_charging_enabled,
        "minChargeLimit": settings.min_charge_limit,
        "maxChargeLimit": settings.max_charge_limit,
        "hourMonday": settings.hour_monday,
        "hourTuesday": settings.hour_tuesday,
        "hourWednesday": settings.hour_wednesday,
        "hourThursday": settings.hour_thursday,
        "hourFriday": settings.hour_friday,
        "hourSaturday": settings.hour_saturday,
        "hourSunday": settings.hour_sunday,
    }


def _get_fernet_key(hass: HomeAssistant) -> bytes:
    """Derive a Fernet key from the Home Assistant instance UUID."""
    instance_uuid = hass.data.get("core.uuid")
    if not instance_uuid:
        raise EncryptionError(
            "Home Assistant core.uuid is missing. Cannot derive encryption key."
        )
    key_material = hashlib.sha256(instance_uuid.encode()).digest()
    return base64.urlsafe_b64encode(key_material)


def encrypt_password(hass: HomeAssistant, password: str) -> str:
    """Encrypt password using Fernet."""
    if not password:
        return ""
    try:
        f = Fernet(_get_fernet_key(hass))
        return f.encrypt(password.encode()).decode()
    except (EncryptionError, ValueError, TypeError, InvalidToken) as ex:
        _LOGGER.exception("Failed to encrypt password: %s", ex)
        raise EncryptionError(f"Failed to encrypt password: {ex}") from ex


def decrypt_password(hass: HomeAssistant, password: str) -> str | None:
    """Decrypt password using Fernet with plaintext fallback."""
    if not password:
        return ""
    if password.startswith("gAAAA"):
        try:
            f = Fernet(_get_fernet_key(hass))
            return f.decrypt(password.encode()).decode()
        except (EncryptionError, ValueError, TypeError, InvalidToken) as ex:
            _LOGGER.warning("Failed to decrypt stored password: %s", ex)
            return None
    return password


def preserve_legacy_credentials(
    hass: HomeAssistant, entry: ConfigEntry, options: dict[str, object]
) -> bool:
    """Fill missing login options and report whether data credentials can be removed."""
    saved_password = entry.data.get(CONF_PASSWORD)
    if (
        not options.get(CONF_PASSWORD)
        and isinstance(saved_password, str)
        and saved_password
    ):
        plaintext = decrypt_password(hass, saved_password)
        try:
            options[CONF_PASSWORD] = (
                encrypt_password(hass, plaintext)
                if plaintext is not None
                else saved_password
            )
        except EncryptionError:
            # Keep credentials in data. Interval edits and token saves can proceed.
            return False
    saved_username = entry.data.get(CONF_USERNAME)
    if (
        not options.get(CONF_USERNAME)
        and isinstance(saved_username, str)
        and saved_username
    ):
        options[CONF_USERNAME] = saved_username
    return True


def device_translation_key(service_name: str) -> str:
    """Generate a lowercase slugified device translation key from a service name."""
    return f"{DOMAIN}_{service_name.lower().replace(' ', '_')}"


def service_device_info(
    entry_id: str,
    service_name: str,
    *,
    configuration_url: str | None = None,
) -> DeviceInfo:
    """Return the DeviceInfo for a Frank Energie service (parent) device.

    Individual batteries, chargers and vehicles are child devices that link
    back to one of these via ``via_device_id``. Building the parent identity
    in a single place keeps the child's ``via_device_id`` lookup and the
    parent the sensor platform registers exactly in sync.
    """
    identifier = (
        entry_id
        if service_name == SERVICE_NAME_PRICES
        else f"{entry_id}_{service_name}"
    )
    return DeviceInfo(
        identifiers={(DOMAIN, identifier)},
        name=f"{COMPONENT_TITLE} - {service_name}",
        translation_key=device_translation_key(service_name),
        manufacturer=COMPONENT_TITLE,
        entry_type=DeviceEntryType.SERVICE,
        configuration_url=configuration_url or API_CONF_URL,
        model=service_name,
        sw_version=VERSION,
    )


def register_service_device(
    hass: HomeAssistant,
    entry: ConfigEntry,
    service_name: str,
    *,
    configuration_url: str | None = None,
) -> str:
    """Register a Frank Energie service (parent) device and return its id.

    Child devices reference the parent by ``via_device_id``. ``DeviceInfo`` no
    longer accepts the deprecated ``via_device`` identifier tuple -- HA Core
    2026.9 rejects it in ``async_get_or_create`` while entities are added (the
    deprecation report is raised, not just logged, so entity setup aborts) and
    removes it entirely in 2027.8. Registering the parent here, before the child
    entities are added, guarantees the id resolves regardless of the order in
    which entities are processed.

    Pass the same ``configuration_url`` the aggregate sensor uses so the shared
    parent device is not rewritten with a different value moments later.
    """
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        **service_device_info(
            entry.entry_id, service_name, configuration_url=configuration_url
        ).as_dict(),
    )
    return device.id
