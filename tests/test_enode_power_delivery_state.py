"""Regression coverage for Enode power delivery enum sensors."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry, MockEntityPlatform
from python_frank_energie.domain import PowerDeliveryState
from python_frank_energie.models import ChargeState

from custom_components.frank_energie.binary_sensor import (
    ENODE_CHARGER_BINARY_SENSOR_DESCRIPTIONS,
    ENODE_VEHICLE_BINARY_SENSOR_DESCRIPTIONS,
)
from custom_components.frank_energie.const import (
    DATA_ENODE_CHARGERS,
    DATA_ENODE_VEHICLES,
    DOMAIN,
    POWER_DELIVERY_STATES,
)
from custom_components.frank_energie.device_inventory import (
    inventory_device_identifiers,
)
from custom_components.frank_energie.sensor import (
    ENODE_CHARGER_SENSOR_TYPES,
    ENODE_VEHICLE_SENSOR_TYPES,
    EnodeChargerSensor,
    EnodeVehicleSensor,
)

_CHARGER_DESCRIPTION = next(
    item for item in ENODE_CHARGER_SENSOR_TYPES if item.key == "power_delivery_state"
)
_VEHICLE_DESCRIPTION = next(
    item for item in ENODE_VEHICLE_SENSOR_TYPES if item.key == "power_delivery_state"
)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (PowerDeliveryState.PLUGGED_IN_CHARGING, "plugged_in_charging"),
        ("PLUGGED_IN:FAULT", "plugged_in_fault"),
        ("Plugged_In:Fault", "plugged_in_fault"),
        (PowerDeliveryState.UNPLUGGED, "unplugged"),
        (PowerDeliveryState.ERROR, "error"),
        (PowerDeliveryState.UNKNOWN, "unknown"),
        ("UNRECOGNIZED", "unknown"),
        (None, None),
        ("", None),
        (123, None),
    ],
)
def test_power_delivery_options(status: object, expected: str | None) -> None:
    """Accept SDK string enums and raw statuses without exposing invalid options."""
    charger = SimpleNamespace(charge_state=SimpleNamespace(power_delivery_state=status))
    vehicle = {"chargeState": {"powerDeliveryState": status}}

    for description, payload in (
        (_CHARGER_DESCRIPTION, charger),
        (_VEHICLE_DESCRIPTION, vehicle),
    ):
        assert description.device_class == SensorDeviceClass.ENUM
        assert description.options == list(POWER_DELIVERY_STATES)
        assert description.value_fn(payload) == expected
        assert expected is None or expected in description.options


@pytest.mark.parametrize("status", tuple(PowerDeliveryState))
def test_power_delivery_from_sdk_model(
    status: PowerDeliveryState, caplog: pytest.LogCaptureFixture
) -> None:
    """Keep every installed SDK enum value valid through both sensor paths."""
    charge_state = ChargeState.from_dict(
        {
            "isCharging": False,
            "isPluggedIn": True,
            "powerDeliveryState": status.value,
        }
    )
    expected = status.value.lower().replace(":", "_")
    charger = SimpleNamespace(charge_state=charge_state)
    assert _CHARGER_DESCRIPTION.value_fn(charger) == expected
    assert _VEHICLE_DESCRIPTION.value_fn({"chargeState": charge_state}) == expected
    assert expected in POWER_DELIVERY_STATES
    assert not any(
        "Unknown PowerDeliveryState encountered" in record.getMessage()
        for record in caplog.records
    )


def test_missing_charge_state() -> None:
    """Missing and nullable nested charge-state values do not raise."""
    assert _CHARGER_DESCRIPTION.value_fn(SimpleNamespace(charge_state=None)) is None
    assert (
        _CHARGER_DESCRIPTION.value_fn(SimpleNamespace(charge_state=SimpleNamespace()))
        is None
    )
    for vehicle in (
        {},
        {"chargeState": None},
        {"chargeState": {}},
        {"chargeState": 42},
    ):
        assert _VEHICLE_DESCRIPTION.value_fn(vehicle) is None


@pytest.mark.parametrize("is_charging", [True, False])
@pytest.mark.parametrize("is_plugged_in", [True, False])
def test_fault_does_not_override_binary_flags(
    is_charging: bool, is_plugged_in: bool
) -> None:
    """Keep independent API charging flags when a fault is reported."""
    charger = SimpleNamespace(
        charge_state=SimpleNamespace(
            power_delivery_state="PLUGGED_IN:FAULT",
            is_charging=is_charging,
            is_plugged_in=is_plugged_in,
        )
    )
    vehicle = {
        "chargeState": {
            "powerDeliveryState": "PLUGGED_IN:FAULT",
            "isCharging": is_charging,
            "isPluggedIn": is_plugged_in,
        }
    }
    for descriptions, payload in (
        (ENODE_CHARGER_BINARY_SENSOR_DESCRIPTIONS, charger),
        (ENODE_VEHICLE_BINARY_SENSOR_DESCRIPTIONS, vehicle),
    ):
        by_key = {item.key: item for item in descriptions}
        assert by_key["is_charging"].value_fn(payload) is is_charging
        assert by_key["is_plugged_in"].value_fn(payload) is is_plugged_in


async def test_fault_state_on_home_assistant_platform(hass: HomeAssistant) -> None:
    """Register both sensors and publish fault/recovery without changing identity."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id="enode-fault-test")
    entry.add_to_hass(hass)
    charger = SimpleNamespace(
        id="charger-test",
        information={"brand": "Test", "model": "Charger"},
        charge_state=SimpleNamespace(
            power_delivery_state="PLUGGED_IN:FAULT"
        ),
    )
    vehicle = {
        "id": "vehicle-test",
        "information": {"brand": "Test", "model": "Vehicle"},
        "chargeState": {"powerDeliveryState": "PLUGGED_IN:FAULT"},
    }
    coordinator = MagicMock()
    coordinator.config_entry = entry
    coordinator.last_update_success = True
    coordinator.data = {
        DATA_ENODE_CHARGERS: SimpleNamespace(chargers=[charger]),
        DATA_ENODE_VEHICLES: SimpleNamespace(vehicles=[vehicle]),
    }
    charger_sensor = EnodeChargerSensor(coordinator, _CHARGER_DESCRIPTION, charger)
    vehicle_sensor = EnodeVehicleSensor(
        hass, coordinator, _VEHICLE_DESCRIPTION, vehicle, 0
    )
    platform = MockEntityPlatform(hass, domain=SENSOR_DOMAIN, platform_name=DOMAIN)
    platform.config_entry = entry
    await platform.async_add_entities([charger_sensor, vehicle_sensor])
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    for sensor in (charger_sensor, vehicle_sensor):
        initial_state = hass.states.get(sensor.entity_id)
        assert initial_state is not None
        assert initial_state.state == "plugged_in_fault"
    assert charger_sensor.unique_id == f"{DOMAIN}_charger-test_power_delivery_state"
    assert vehicle_sensor.unique_id == f"{DOMAIN}_vehicle-test_power_delivery_state"
    assert charger_sensor.device_info["identifiers"] == inventory_device_identifiers(
        entry.entry_id, "charger", "charger-test"
    )
    assert vehicle_sensor.device_info["identifiers"] == inventory_device_identifiers(
        entry.entry_id, "vehicle", "vehicle-test"
    )
    for status, expected in (
        (PowerDeliveryState.PLUGGED_IN_CHARGING, "plugged_in_charging"),
        ("PLUGGED_IN:FAULT", "plugged_in_fault"),
        ("PLUGGED_IN:FAULT", "plugged_in_fault"),
        (PowerDeliveryState.UNPLUGGED, "unplugged"),
    ):
        # The pinned SDK predates FAULT; supply the new literal at its output
        # boundary until the published library version can be upgraded.
        charger.charge_state.power_delivery_state = status
        vehicle["chargeState"]["powerDeliveryState"] = status
        for sensor in (charger_sensor, vehicle_sensor):
            sensor.async_write_ha_state()
            entity_id = registry.async_get_entity_id(
                SENSOR_DOMAIN, DOMAIN, sensor.unique_id
            )
            assert entity_id is not None
            state = hass.states.get(entity_id)
            assert state is not None
            assert state.state == expected
            assert "plugged_in_fault" in state.attributes["options"]


def test_power_delivery_state_translations_match_options() -> None:
    """Ensure every supported language translates precisely the enum options."""
    root = Path(__file__).parent.parent / "custom_components" / "frank_energie"
    paths = (root / "strings.json", *sorted((root / "translations").glob("*.json")))
    for path in paths:
        states = json.loads(path.read_text(encoding="utf-8"))["entity"]["sensor"][
            "power_delivery_state"
        ]["state"]
        assert set(states) == set(POWER_DELIVERY_STATES), path.name
        assert states["plugged_in_fault"], path.name
