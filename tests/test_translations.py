"""Tests for translation files alignment."""

import ast
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.translation import async_get_translations

INTEGRATION_DIR = Path(__file__).parent.parent / "custom_components" / "frank_energie"
STRINGS_FILE = INTEGRATION_DIR / "strings.json"
TRANSLATIONS_DIR = INTEGRATION_DIR / "translations"


def get_key_paths(d: dict, prefix: str = "") -> set[str]:
    """Recursively find all key paths in a dictionary.

    Both intermediate group keys and leaf keys are intentionally included
    to verify that the exact dictionary nesting structure is identical.
    """
    paths = set()
    for k, v in d.items():
        path = f"{prefix}.{k}" if prefix else k
        paths.add(path)
        if isinstance(v, dict):
            paths.update(get_key_paths(v, path))
    return paths


def test_get_key_paths():
    """Verify that get_key_paths correctly extracts nested dictionary paths."""
    test_dict = {"a": 1, "b": {"c": 2, "d": {"e": 3}}}
    expected = {"a", "b", "b.c", "b.d", "b.d.e"}
    assert get_key_paths(test_dict) == expected


def test_translation_keys_alignment() -> None:
    """Verify that strings.json and all translation files have the exact same keys."""
    json_files = list(TRANSLATIONS_DIR.glob("*.json"))
    json_files.append(STRINGS_FILE)

    file_names = {file_path.name for file_path in json_files}
    required_files = {
        "strings.json",
        "en.json",
        "fr.json",
        "fr-BE.json",
        "nl.json",
        "nl-BE.json",
    }

    missing_files = required_files - file_names
    assert not missing_files, (
        f"Missing required translation files: {', '.join(sorted(missing_files))}"
    )

    translations = {}
    for file_path in json_files:
        with open(file_path, "r", encoding="utf-8") as f:
            translations[file_path.name] = json.load(f)

    # Get key paths for each file
    key_paths = {name: get_key_paths(content) for name, content in translations.items()}

    strings_keys = key_paths["strings.json"]

    # Compare each translation file against strings.json as the single source of truth
    for name, keys in key_paths.items():
        if name == "strings.json":
            continue

        only_in_strings = strings_keys - keys
        only_in_translation = keys - strings_keys

        assert not only_in_strings, (
            f"Keys found in strings.json but missing in {name}: {sorted(only_in_strings)}"
        )
        assert not only_in_translation, (
            f"Keys found in {name} but missing in strings.json: {sorted(only_in_translation)}"
        )


def test_smart_battery_offline_translation() -> None:
    """Localize the offline connection state without changing the sensor key."""
    expected_labels = {
        "strings.json": "Offline",
        "en.json": "Offline",
        "nl.json": "Offline",
        "nl-BE.json": "Offline",
        "fr.json": "Hors ligne",
        "fr-BE.json": "Hors ligne",
    }
    for path in (STRINGS_FILE, *TRANSLATIONS_DIR.glob("*.json")):
        translation = json.loads(path.read_text(encoding="utf-8"))
        states = translation["entity"]["sensor"]["battery_connection_status"]["state"]
        assert states["offline"] == expected_labels[path.name], path.name


def test_smart_hvac_steering_status_translations() -> None:
    """Translate HVAC steering enum states in every supported language."""
    expected_states = {
        "strings.json": {"active": "Active", "inactive": "Inactive"},
        "en.json": {"active": "Active", "inactive": "Inactive"},
        "nl.json": {"active": "Actief", "inactive": "Inactief"},
        "nl-BE.json": {"active": "Actief", "inactive": "Inactief"},
        "fr.json": {"active": "Actif", "inactive": "Inactif"},
        "fr-BE.json": {"active": "Actif", "inactive": "Inactif"},
    }
    for path in (STRINGS_FILE, *TRANSLATIONS_DIR.glob("*.json")):
        translation = json.loads(path.read_text(encoding="utf-8"))
        states = translation["entity"]["sensor"]["smart_hvac_steering_status"]["state"]
        assert states == expected_states[path.name], (
            f"{path.name} must translate HVAC active and inactive states"
        )


def test_smart_hvac_total_savings_translations() -> None:
    """Keep the total-savings sensor key stable and localize its display name."""
    expected_names = {
        "strings.json": "Total savings",
        "en.json": "Total savings",
        "nl.json": "Totale besparingen",
        "nl-BE.json": "Totale besparingen",
        "fr.json": "Économies totales",
        "fr-BE.json": "Économies totales",
    }
    for path in (STRINGS_FILE, *TRANSLATIONS_DIR.glob("*.json")):
        translation = json.loads(path.read_text(encoding="utf-8"))
        sensor = translation["entity"]["sensor"]["smart_hvac_total_result"]
        assert sensor["name"] == expected_names[path.name], (
            f"{path.name} must localize the existing total-savings sensor key"
        )


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize(
    ("language", "localized_days", "prefix"),
    [
        (
            "en",
            (
                "Monday",
                "Tuesday",
                "Wednesday",
                "Thursday",
                "Friday",
                "Saturday",
                "Sunday",
            ),
            "Departure time ",
        ),
        (
            "nl",
            (
                "maandag",
                "dinsdag",
                "woensdag",
                "donderdag",
                "vrijdag",
                "zaterdag",
                "zondag",
            ),
            "Vertrektijd ",
        ),
        (
            "nl-BE",
            (
                "maandag",
                "dinsdag",
                "woensdag",
                "donderdag",
                "vrijdag",
                "zaterdag",
                "zondag",
            ),
            "Vertrektijd ",
        ),
        (
            "fr",
            ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"),
            "Heure de départ ",
        ),
        (
            "fr-BE",
            ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"),
            "Heure de départ ",
        ),
    ],
)
async def test_vehicle_weekday_departure_translations(
    hass: HomeAssistant,
    language: str,
    localized_days: tuple[str, ...],
    prefix: str,
) -> None:
    """Resolve all seven vehicle departure-time names through Home Assistant."""
    from custom_components.frank_energie.const import DOMAIN
    from custom_components.frank_energie.device_inventory import (
        inventory_device_identifiers,
    )
    from custom_components.frank_energie.sensor import (
        ENODE_VEHICLE_SENSOR_TYPES,
        EnodeVehicleSensor,
        WEEKDAYS,
    )

    translations = await async_get_translations(hass, language, "entity", {DOMAIN})
    weekday_descriptions = {
        description.key: description
        for description in ENODE_VEHICLE_SENSOR_TYPES
        if description.key.startswith("charging_hour_")
    }
    assert set(weekday_descriptions) == {f"charging_hour_{day}" for day in WEEKDAYS}

    coordinator = MagicMock()
    coordinator.config_entry.entry_id = "test_entry_id"
    for weekday, localized_day in zip(WEEKDAYS, localized_days, strict=True):
        key = f"charging_hour_{weekday}"
        description = weekday_descriptions[key]
        translation_path = f"component.{DOMAIN}.entity.sensor.{key}.name"

        assert translations[translation_path] == f"{prefix}{localized_day}"
        assert description.translation_key == key
        assert description.entity_category is EntityCategory.DIAGNOSTIC
        assert description.device_class is SensorDeviceClass.TIMESTAMP

        # Verify the real entity's stable fallback ID: the description does
        # not retain the optional unique_id_fn passed by its factory.
        sensor = EnodeVehicleSensor(
            hass=hass,
            coordinator=coordinator,
            description=description,
            vehicle_data={"id": "fixture-vehicle"},
            vehicle_index=0,
        )
        assert sensor.unique_id == f"{DOMAIN}_fixture-vehicle_{key}"
        assert sensor.device_info.identifiers == inventory_device_identifiers(
            "test_entry_id", "vehicle", "fixture-vehicle"
        )


def test_reconfigure_success_abort_translation() -> None:
    """Require a localized success message for reconfiguration in every locale."""
    expected = "[%key:common::config_flow::abort::reconfigure_successful%]"
    for path in (STRINGS_FILE, *TRANSLATIONS_DIR.glob("*.json")):
        translation = json.loads(path.read_text(encoding="utf-8"))
        assert translation["config"]["abort"]["reconfigure_successful"] == expected, (
            f"{path.name} must define the native reconfigure success translation"
        )


def test_gas_price_component_translation_keys() -> None:
    """Check renamed gas component keys against canonical and all locale files."""
    from custom_components.frank_energie.sensor import SENSOR_TYPES

    expected_keys = {"gas_energy_tax", "gas_market_vat"}
    old_keys = {"gas_tax_only", "gas_tax_vat"}
    descriptions = {description.key: description for description in SENSOR_TYPES}

    for key in expected_keys:
        assert descriptions[key].translation_key == key

    for path in (STRINGS_FILE, *TRANSLATIONS_DIR.glob("*.json")):
        translated = json.loads(path.read_text(encoding="utf-8"))
        entity_names = translated["entity"]["sensor"]
        assert expected_keys <= entity_names.keys(), path
        assert old_keys.isdisjoint(entity_names), path
        assert all(entity_names[key]["name"] for key in expected_keys), path


def test_select_attributes_translation_keys():
    """Verify that all keys emitted in select entity extra_state_attributes are defined in strings.json.

    This test dynamically collects ALL attribute keys from extra_state_attributes
    (for both authenticated and unauthenticated states) and asserts every one
    exists as a translation key in strings.json.  Any new attribute added to the
    code will automatically fail this test if its translation key is missing.
    """
    from unittest.mock import MagicMock
    from custom_components.frank_energie.select import FrankEnergieResolutionSelect

    # --- Collect attribute keys for authenticated state ---
    mock_coordinator = MagicMock()
    mock_coordinator.config_entry.entry_id = "test_entry_id"
    mock_coordinator.resolution = "PT15M"
    mock_coordinator.api_resolution = "PT15M"
    mock_coordinator._api_resolution_state = MagicMock()
    mock_coordinator._api_resolution_state.activeOption = "PT15M"
    mock_coordinator._api_resolution_state.availableOptions = ["PT15M", "PT60M"]
    mock_coordinator._api_resolution_state.isChangeRequestPossible = True
    mock_coordinator._api_resolution_state.changeRequestEffectiveDate = "2026-06-20"
    mock_coordinator._api_resolution_state.upcomingChange = "PT60M"
    mock_coordinator._api_resolution_state.upcomingChangeEffectiveDate = "2026-07-01"
    mock_coordinator.api.is_authenticated = True

    select_entity = FrankEnergieResolutionSelect(mock_coordinator)
    authenticated_attrs = select_entity.extra_state_attributes
    assert authenticated_attrs is not None

    emitted_authenticated_keys = set(authenticated_attrs.keys())
    expected_authenticated_keys = {
        "api_resolution",
        "active_option",
        "available_options",
        "is_change_request_possible",
        "change_request_effective_date",
        "upcoming_change",
        "upcoming_change_effective_date",
    }
    missing_required_keys = expected_authenticated_keys - emitted_authenticated_keys
    assert not missing_required_keys, (
        f"Authenticated extra_state_attributes missing required keys: {missing_required_keys}"
    )

    # --- Collect attribute keys for unauthenticated state ---
    mock_coordinator_unauth = MagicMock()
    mock_coordinator_unauth.config_entry.entry_id = "test_entry_id"
    mock_coordinator_unauth.resolution = "PT15M"
    mock_coordinator_unauth.api.is_authenticated = False

    unauth_entity = FrankEnergieResolutionSelect(mock_coordinator_unauth)
    unauth_attrs = unauth_entity.extra_state_attributes
    assert unauth_attrs is not None

    # --- Combine all emitted attribute keys ---
    all_emitted_keys = emitted_authenticated_keys | set(unauth_attrs.keys())

    # --- Load translation keys from strings.json ---
    with open(STRINGS_FILE, "r", encoding="utf-8") as f:
        strings_content = json.load(f)

    translated_attrs = set(
        strings_content["entity"]["select"]["resolution"]["state_attributes"].keys()
    )

    # --- Verify every emitted key has a translation ---
    missing_translations = all_emitted_keys - translated_attrs
    assert not missing_translations, (
        f"Attributes emitted by FrankEnergieResolutionSelect but missing "
        f"from strings.json state_attributes: {sorted(missing_translations)}. "
        f"Add translation keys to entity.select.resolution.state_attributes."
    )

    # --- Verify no orphaned translation keys ---
    unused_translations = translated_attrs - all_emitted_keys
    assert not unused_translations, (
        f"Translation keys defined in strings.json state_attributes but never "
        f"emitted by FrankEnergieResolutionSelect: {sorted(unused_translations)}. "
        f"Either add the attribute to extra_state_attributes or remove the translation key."
    )


class _TranslationKeyExtractor(ast.NodeVisitor):
    """Collect entity, device and exception keys from integration Python code."""

    def __init__(self) -> None:
        """Initialize disjoint sets of declared translation and service keys."""
        self.translation_keys: set[str] = set()
        self.button_keys: set[str] = set()
        self.service_names: set[str] = set()
        self.exception_keys: set[str] = set()

    def _record_assignment(self, target: ast.expr, value: ast.expr | None) -> None:
        """Track translation keys and service constants from string assignments."""
        if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
            return
        if (isinstance(target, ast.Name) and target.id == "_attr_translation_key") or (
            isinstance(target, ast.Attribute) and target.attr == "_attr_translation_key"
        ):
            self.translation_keys.add(value.value)
        if isinstance(target, ast.Name) and target.id.startswith("SERVICE_NAME_"):
            self.service_names.add(value.value)

    def visit_Assign(self, node: ast.Assign) -> None:
        """Record unannotated assignments and visit their nested expressions."""
        for target in node.targets:
            self._record_assignment(target, node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        """Record annotated assignments and visit their nested expressions."""
        self._record_assignment(node.target, node.value)
        self.generic_visit(node)

    @staticmethod
    def _call_name(target: ast.expr) -> str:
        """Read a direct or qualified function name."""
        match target:
            case ast.Attribute(attr=name) | ast.Name(id=name):
                return name
            case _:
                return ""

    def visit_Call(self, node: ast.Call) -> None:
        """Read translation keys in the namespace used by their call."""
        call_name = self._call_name(node.func)
        if call_name == "async_create_issue":
            self.generic_visit(node)
            return
        translation_keys = (
            self.exception_keys
            if call_name in {"ServiceValidationError", "HomeAssistantError"}
            else self.translation_keys
        )
        for keyword in node.keywords:
            if not isinstance(keyword.value, ast.Constant) or not isinstance(
                keyword.value.value, str
            ):
                continue
            if keyword.arg == "translation_key":
                translation_keys.add(keyword.value.value)
            elif keyword.arg == "key":
                self.button_keys.add(keyword.value.value)
        self.generic_visit(node)


def test_translation_key_extractor_handles_supported_namespaces() -> None:
    """Keep entity, exception, and Repairs translations in their own namespaces."""
    source = """
ir.async_create_issue(translation_key="stale_device")
async_create_issue(translation_key="stale_device")
ServiceValidationError(translation_key="prices_for_date_unavailable")
SensorEntityDescription(translation_key="current_price", key="current_price")
"""
    extractor = _TranslationKeyExtractor()
    extractor.visit(ast.parse(source))

    assert extractor.translation_keys == {"current_price"}
    assert extractor.button_keys == {"current_price"}
    assert extractor.exception_keys == {"prices_for_date_unavailable"}
    assert "stale_device" not in extractor.translation_keys


def _integration_translation_keys() -> _TranslationKeyExtractor:
    """Collect translation keys from the integration's Python source."""
    extractor = _TranslationKeyExtractor()
    for py_file in INTEGRATION_DIR.glob("**/*.py"):
        extractor.visit(
            ast.parse(py_file.read_text(encoding="utf-8"), filename=py_file.name)
        )
    return extractor


def test_no_unused_or_missing_translation_keys() -> None:
    """Verify that every declared entity and service translation key is used."""
    extractor = _integration_translation_keys()

    # Load strings.json
    with open(STRINGS_FILE, "r", encoding="utf-8") as f:
        strings_content = json.load(f)

    # Extract all entity translation keys from strings.json
    strings_entity_keys = set()
    entity_section = strings_content.get("entity", {})
    for platform, keys in entity_section.items():
        for key in keys.keys():
            strings_entity_keys.add(key)

    # Extract device translation keys from strings.json
    strings_device_keys = set(strings_content.get("device", {}).keys())

    # Map service names to expected device keys
    codebase_device_keys = set()
    for name in extractor.service_names:
        key = f"frank_energie_{name.lower().replace(' ', '_')}"
        codebase_device_keys.add(key)

    # Whitelist for dynamically generated keys or platform-specific exclusions
    dynamic_whitelist = {
        "pv_steering_status",
        "pv_operational_status",
        "pv_operational_status_timestamp",
        "pv_total_bonus",
        "pv_total_result",
        "pv_panel_group",
    }

    # Resolve the generated vehicle keys from the actual sensor descriptions,
    # rather than exempting unknown translations through a static whitelist.
    from custom_components.frank_energie.sensor import (
        ENODE_VEHICLE_SENSOR_TYPES,
        SENSOR_TYPES,
        WEEKDAYS,
    )

    dynamic_vehicle_keys = {
        description.translation_key
        for description in ENODE_VEHICLE_SENSOR_TYPES
        if description.key.startswith("charging_hour_")
    }
    assert dynamic_vehicle_keys == {f"charging_hour_{weekday}" for weekday in WEEKDAYS}

    from custom_components.frank_energie.profile_sensor import PROFILE_SENSORS

    profile_keys = {description.translation_key for description in PROFILE_SENSORS}
    assert len(profile_keys) == 12
    month_insights_keys = {
        description.translation_key
        for description in SENSOR_TYPES
        if description.key.startswith("month_insights_")
    }
    assert len(month_insights_keys) == 22
    assert "month_insights_fixed_expected_costs" in month_insights_keys
    assert (
        sum(key.startswith("month_insights_feed_in_") for key in month_insights_keys)
        == 7
    )
    assert (
        len(
            {
                key
                for key in month_insights_keys
                if key.startswith("month_insights_gas_")
            }
        )
        == 7
    )
    # Verify that all translation keys in strings.json are used in the codebase
    all_used_entity_keys = (
        extractor.translation_keys
        | extractor.button_keys
        | dynamic_whitelist
        | dynamic_vehicle_keys
        | month_insights_keys
        | profile_keys
    )
    unused_entity_keys = strings_entity_keys - all_used_entity_keys
    assert not unused_entity_keys, (
        f"Unused entity translation keys in strings.json: {sorted(unused_entity_keys)}"
    )

    unused_device_keys = strings_device_keys - codebase_device_keys
    assert not unused_device_keys, (
        f"Unused device translation keys in strings.json: {sorted(unused_device_keys)}"
    )

    # Verify that all explicit translation keys defined in Python are translated in strings.json
    missing_entity_keys = (
        extractor.translation_keys
        | dynamic_vehicle_keys
        | month_insights_keys
        | profile_keys
    ) - (strings_entity_keys)
    assert not missing_entity_keys, (
        f"Translation keys defined in code but missing from strings.json: {sorted(missing_entity_keys)}"
    )


def test_month_and_battery_insight_attribute_names() -> None:
    """Keep the source metadata and independent control deadlines localized."""
    for locale in (STRINGS_FILE, *TRANSLATIONS_DIR.glob("*.json")):
        entities = json.loads(locale.read_text(encoding="utf-8"))["entity"]
        for key, sensor in entities["sensor"].items():
            if key.startswith("month_insights_"):
                assert set(sensor["state_attributes"]) == {
                    "period",
                    "source_updated_at",
                    "last_meter_reading_date",
                    "is_retained",
                }
        for control in ("battery_mode", "battery_strategy"):
            attributes = entities["select"][control]["state_attributes"]
            assert attributes["request_update_before"]["name"]
            assert attributes["locked_for_updates_till"]["name"]
            assert ("expected_cycles_per_day" in attributes) == (
                control == "battery_strategy"
            )


def test_exception_translation_keys() -> None:
    """Require all localized errors to exist in the exceptions section."""
    expected = _integration_translation_keys().exception_keys
    assert expected
    for locale_file in (STRINGS_FILE, *TRANSLATIONS_DIR.glob("*.json")):
        translation_data = json.loads(locale_file.read_text(encoding="utf-8"))
        assert set(translation_data.get("exceptions", {})) == expected, locale_file.name


def test_repairs_issue_translation_keys() -> None:
    """Validate Repairs issue keys independently of entity and device keys."""
    repairs_file = INTEGRATION_DIR / "repairs.py"
    module = ast.parse(repairs_file.read_text(encoding="utf-8"))
    defined_keys: set[str] = set()
    for node in ast.walk(module):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "async_create_issue":
            continue
        for keyword in node.keywords:
            if (
                keyword.arg == "translation_key"
                and isinstance(keyword.value, ast.Constant)
                and isinstance(keyword.value.value, str)
            ):
                defined_keys.add(keyword.value.value)

    assert defined_keys, "No Repairs issue translations were extracted"
    for locale_file in (STRINGS_FILE, *TRANSLATIONS_DIR.glob("*.json")):
        translation_data = json.loads(locale_file.read_text(encoding="utf-8"))
        declared_keys = set(translation_data.get("issues", {}))
        assert declared_keys == defined_keys, (
            f"{locale_file.name}: Repairs issue keys do not match their source"
        )


def test_all_translation_keys_are_lowercase():
    """Verify that all translation keys (dictionary keys) in strings.json are entirely lowercase."""
    with open(STRINGS_FILE, "r", encoding="utf-8") as f:
        strings_content = json.load(f)

    def check_lowercase_keys(d: dict, path: str = "") -> None:
        if isinstance(d, dict):
            for k, v in d.items():
                current_path = f"{path}.{k}" if path else k
                assert k == k.lower(), (
                    f"Translation key '{current_path}' is not entirely lowercase"
                )
                if isinstance(v, dict):
                    check_lowercase_keys(v, current_path)

    # We specifically check configuration step keys, device keys, and entity keys
    check_lowercase_keys(strings_content.get("config", {}), "config")
    check_lowercase_keys(strings_content.get("device", {}), "device")
    check_lowercase_keys(strings_content.get("entity", {}), "entity")
    check_lowercase_keys(strings_content.get("options", {}), "options")


def _check_for_empty_states(d: dict, path: str = "") -> None:
    if isinstance(d, dict):
        for k, v in d.items():
            current_path = f"{path}.{k}" if path else k
            if k == "state":
                assert v != {}, (
                    f"Empty 'state' dictionary found at '{current_path}'. "
                    "State translations must be populated with lowercase keys, "
                    "or the 'state' key must be removed entirely if no translations are needed."
                )
            if isinstance(v, dict):
                _check_for_empty_states(v, current_path)


def test_no_empty_state_translations():
    """Verify that there are no empty state translation dictionaries in strings.json."""
    with open(STRINGS_FILE, "r", encoding="utf-8") as f:
        strings_content = json.load(f)

    _check_for_empty_states(strings_content)


class _DescriptionValidator(ast.NodeVisitor):
    def __init__(self, filename):
        self.filename = filename
        self.failures = []

    def _get_call_names(self, node):
        if isinstance(node.func, ast.Name):
            return node.func.id, node.func.id
        if isinstance(node.func, ast.Attribute):
            full_name = (
                f"{node.func.value.id}.{node.func.attr}"
                if isinstance(node.func.value, ast.Name)
                else node.func.attr
            )
            return node.func.attr, full_name
        return None, None

    def visit_Call(self, node):
        func_name, full_name = self._get_call_names(node)

        if func_name and (
            "Description" in func_name or "EntityDescription" in func_name
        ):
            has_key = any(k.arg in ("translation_key", "key") for k in node.keywords)
            if not has_key:
                self.failures.append(
                    f"Line {node.lineno}: Entity description '{full_name}' "
                    f"does not specify 'translation_key' or 'key'."
                )
        self.generic_visit(node)


def test_all_descriptions_have_translation_key():
    """Verify that all entity descriptions have translation_key or key set.

    This ensures that all entity descriptions can be translated (with
    translation_key defaulting to key). We exclude smart_feature_factory.py
    as it builds descriptions dynamically.
    """
    failures = []
    for py_file in INTEGRATION_DIR.glob("**/*.py"):
        if py_file.name == "smart_feature_factory.py":
            continue
        with open(py_file, "r", encoding="utf-8") as f:
            try:
                tree = ast.parse(f.read(), filename=py_file.name)
                validator = _DescriptionValidator(py_file.name)
                validator.visit(tree)
                for failure in validator.failures:
                    failures.append(f"{py_file.name}: {failure}")
            except SyntaxError as exc:
                import pytest

                pytest.fail(f"Failed to parse {py_file}: {exc}")

    assert not failures, (
        f"Entity descriptions found without 'translation_key' or 'key':\n"
        f"{'\n'.join(failures)}"
    )


class _EnumStateValidator(ast.NodeVisitor):
    def __init__(self):
        self.keys_with_options = set()
        self.keys_with_enum = set()
        self.all_keys = set()

    def _get_key_from_kwarg(self, kw) -> str | None:
        if isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
            return kw.value.value
        return None

    def _parse_keywords(
        self, keywords: list[ast.keyword]
    ) -> tuple[str | None, bool, bool]:
        key = None
        has_options = False
        has_enum = False
        for kw in keywords:
            if kw.arg in ("translation_key", "key") and not key:
                key = self._get_key_from_kwarg(kw)
            elif kw.arg == "options":
                has_options = True
            elif kw.arg == "device_class" and isinstance(kw.value, ast.Attribute):
                has_enum = kw.value.attr == "ENUM"
        return key, has_options, has_enum

    def visit_Call(self, node):
        func_name = getattr(node.func, "id", getattr(node.func, "attr", None))

        if not func_name or (
            "Description" not in func_name and "EntityDescription" not in func_name
        ):
            self.generic_visit(node)
            return

        key, has_options, has_enum = self._parse_keywords(node.keywords)
        if key:
            self.all_keys.add(key)
            if has_options:
                self.keys_with_options.add(key)
            if has_enum:
                self.keys_with_enum.add(key)

        self.generic_visit(node)


def _get_state_translation_keys() -> set[str]:
    with open(STRINGS_FILE, "r", encoding="utf-8") as f:
        strings_content = json.load(f)

    keys = set()
    sensor_entities = strings_content.get("entity", {}).get("sensor", {})
    for key, value in sensor_entities.items():
        if "state" in value:
            keys.add(key)
    return keys


def test_sensors_with_state_translations_are_enums():
    """Verify that sensors with state translations use SensorDeviceClass.ENUM and define options."""
    state_translation_keys = _get_state_translation_keys()

    validator = _EnumStateValidator()
    for py_file in INTEGRATION_DIR.glob("**/*.py"):
        if py_file.name == "smart_feature_factory.py":
            continue
        with open(py_file, "r", encoding="utf-8") as f:
            try:
                tree = ast.parse(f.read(), filename=py_file.name)
                validator.visit(tree)
            except SyntaxError as exc:
                import pytest

                pytest.fail(f"Failed to parse {py_file}: {exc}")

    failures = []
    for key in state_translation_keys:
        if key in validator.all_keys:
            if key not in validator.keys_with_enum:
                failures.append(
                    f"'{key}' has state translations but missing device_class=SensorDeviceClass.ENUM"
                )
            if key not in validator.keys_with_options:
                failures.append(
                    f"'{key}' has state translations but missing options=[...]"
                )

    assert not failures, (
        "Sensors with state translations must be ENUMs with options:\n"
        + "\n".join(failures)
    )


class _NameWithTranslationKeyValidator(ast.NodeVisitor):
    def __init__(self):
        self.failures = []

    def visit_Call(self, node):
        func_name = getattr(node.func, "id", getattr(node.func, "attr", None))

        if func_name and func_name in {
            "FrankEnergieEntityDescription",
            "FrankEnergieBinaryEntityDescription",
            "EnodeVehicleEntityDescription",
            "ChargerSensorDescription",
            "SmartFeatureBinarySensorDescription",
            "FrankEnergieNumberEntityDescription",
            "FrankEnergieButtonEntityDescription",
            "FrankEnergieBinarySensorDescription",
        }:
            has_translation_key = any(k.arg == "translation_key" for k in node.keywords)
            has_name = any(k.arg == "name" for k in node.keywords)

            if has_translation_key and has_name:
                name_node = next(k.value for k in node.keywords if k.arg == "name")
                # Flag the name parameter unless it's explicitly set to None
                is_explicit_none = (
                    isinstance(name_node, ast.Constant) and name_node.value is None
                )
                if not is_explicit_none:
                    self.failures.append(
                        f"Line {node.lineno}: Entity description '{func_name}' "
                        f"provides 'name' alongside 'translation_key'. "
                        f"Remove the 'name' parameter (or set it to None) so Home Assistant can properly translate it."
                    )
        self.generic_visit(node)


def test_no_hardcoded_name_with_translation_key():
    """Verify that EntityDescriptions do not hardcode 'name' if a 'translation_key' is provided.

    Hardcoding the name prevents Home Assistant from localizing the entity name
    and breaks native Entity ID generation based on translations.
    """
    failures = []
    validator = _NameWithTranslationKeyValidator()

    for py_file in INTEGRATION_DIR.glob("**/*.py"):
        if py_file.name == "smart_feature_factory.py":
            continue
        with open(py_file, "r", encoding="utf-8") as f:
            try:
                tree = ast.parse(f.read(), filename=py_file.name)
                validator.visit(tree)
                for failure in validator.failures:
                    failures.append(f"{py_file.name}: {failure}")
                validator.failures.clear()
            except SyntaxError as exc:
                import pytest

                pytest.fail(f"Failed to parse {py_file}: {exc}")

    assert not failures, (
        f"Entity descriptions found with both 'name' and 'translation_key':\n"
        f"{chr(10).join(failures)}"
    )
