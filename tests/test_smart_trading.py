"""Verify site-bound Smart Trading enrollment through real HA coordinators."""

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime
from unittest.mock import AsyncMock, call, patch

import pytest
from freezegun import api as freezegun_api
from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant.common import MockConfigEntry
from python_frank_energie import FrankEnergie
from python_frank_energie.exceptions import (
    AuthRequiredException,
    NetworkError,
    RateLimitException,
    RequestException,
)
from python_frank_energie.models import (
    SmartBatteries,
    SmartBattery,
    SmartBatterySummary,
    User,
)

from custom_components.frank_energie.const import (
    DATA_BATTERIES,
    DATA_USER,
    DATA_USER_SMART_TRADING,
    DOMAIN,
    SERVICE_NAME_USER,
)
from custom_components.frank_energie.coordinator import (
    FrankEnergieBatteryCoordinator,
    FrankEnergieSettingsCoordinator,
)

from .test_contract_support import _api_for_contracts, _trading_status
from .test_usage_statistics import _entry, _setup


def _provider(active: bool) -> AsyncMock:
    """Supply conflicting account metadata and a site-specific enrollment."""
    api = _api_for_contracts(("ELECTRICITY",), 15)
    api.user.return_value = User.from_dict(
        {
            "data": {
                "me": {
                    "countryCode": "NL",
                    "smartTrading": {
                        "isActivated": not active,
                        "userId": "synthetic-account",
                        "isAvailableInCountry": False,
                    },
                }
            }
        }
    )
    api.user_smart_trading = AsyncMock(return_value=_trading_status(active))
    api.smart_batteries.return_value = SmartBatteries(
        [SmartBattery(id="fixture-a"), SmartBattery(id="fixture-b")]
    )
    return api


def _entity_id(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    """Check that the only trading entity retains its key and User device."""
    registry = er.async_get(hass)
    registered = [
        item
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
        if item.translation_key == "smarttrading_isactivated"
    ]
    assert len(registered) == 1
    entity = registered[0]
    assert entity.unique_id == f"{entry.unique_id}_smartTradingisActivated"
    device = dr.async_get(hass).async_get(entity.device_id)
    assert (DOMAIN, f"{entry.entry_id}_{SERVICE_NAME_USER}") in device.identifiers
    return entity.entity_id


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_two_sites_share_only_their_own_enrollment(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Resolve two sites on one account independently of conflicting Me data."""
    freezer.move_to("2027-01-02T09:00:00Z")
    first = _entry(hass)
    active = _provider(True)
    inactive = _provider(False)
    active.user.return_value = inactive.user.return_value
    await _setup(hass, first, active)
    second = _entry(hass, "other-site")
    await _setup(hass, second, inactive)
    try:
        enabled = hass.states.get(_entity_id(hass, first))
        disabled = hass.states.get(_entity_id(hass, second))
        assert enabled.state == STATE_ON
        assert (
            enabled.attributes["user_created_at"] == "2026-09-02T14:05:06.123456+00:00"
        )
        assert enabled.attributes["has_accepted_terms"] is True
        assert enabled.attributes["available_on_site"] is True
        assert "user_id" not in enabled.attributes
        assert disabled.state == STATE_OFF
        assert disabled.attributes["available_in_country"] is True
        assert disabled.attributes["is_app_onboarding_available"] is True
        assert disabled.attributes["available_on_site"] is False
        assert disabled.attributes["has_accepted_terms"] is False
        assert "user_created_at" not in disabled.attributes
        assert "user_id" not in disabled.attributes
        active.smart_batteries.assert_awaited_once_with(site_reference="test-site")
        await first.runtime_data.battery_coordinator.async_refresh()
        await second.runtime_data.battery_coordinator.async_refresh()
        assert (
            active.smart_batteries.await_args_list
            == [call(site_reference="test-site")] * 2
        )
        inactive.smart_batteries.assert_not_awaited()
        inactive.smart_battery_details.assert_not_awaited()
        active.user_smart_trading.assert_awaited_once_with(site_reference="test-site")
        inactive.user_smart_trading.assert_awaited_once_with(
            site_reference="other-site"
        )
        assert second.runtime_data.battery_coordinator.data[DATA_BATTERIES] is None
        assert first.runtime_data.battery_coordinator.verified_inventory_ids == {
            "fixture-a",
            "fixture-b",
        }
    finally:
        assert await hass.config_entries.async_unload(second.entry_id)
        assert await hass.config_entries.async_unload(first.entry_id)
        await hass.async_block_till_done()


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_trading_outage_recovery_and_reload(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Preserve independent settings, battery identities and a user customization."""
    freezer.move_to("2027-01-02T09:00:00Z")
    entry = _entry(hass)
    api = _provider(True)
    api.user.return_value.smartTrading["isActivated"] = True
    site_read = api.user_smart_trading
    api.user_smart_trading = None
    await _setup(hass, entry, api)
    registry = er.async_get(hass)
    try:
        entity_id = _entity_id(hass, entry)
        assert hass.states.get(entity_id).attributes["user_id"] == "synthetic-account"
        api.smart_batteries.assert_awaited_once_with()
        api.smart_batteries.reset_mock()
        saved = registry.async_update_entity(entity_id, name="Custom trading")
        battery_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_fixture-a_yesterday_total"
        )
        battery = registry.async_get(battery_id)
        api.user_smart_trading = site_read
        with patch("custom_components.frank_energie.FrankEnergie", return_value=api):
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
        assert _entity_id(hass, entry) == entity_id
        assert "user_id" not in hass.states.get(entity_id).attributes
        settings = entry.runtime_data.settings_coordinator
        batteries = entry.runtime_data.battery_coordinator
        api.user_smart_trading.side_effect = [
            None,
            RequestException("synthetic-private-response"),
            TimeoutError(),
            {"isActivated": True},
            _trading_status(True),
        ]
        for state in (
            STATE_UNKNOWN,
            STATE_UNAVAILABLE,
            STATE_UNAVAILABLE,
            STATE_UNAVAILABLE,
        ):
            await settings.async_refresh()
            await batteries.async_refresh()
            assert settings.last_update_success
            assert settings.data[DATA_USER].countryCode == "NL"
            assert hass.states.get(entity_id).state == state
            assert "available_on_site" not in hass.states.get(entity_id).attributes
            assert batteries.verified_inventory_ids is None
            assert registry.async_get(battery_id).id == battery.id
            assert not entry.runtime_data.stale_device_absences
        api.smart_batteries.assert_awaited_once_with(site_reference="test-site")
        assert "synthetic-private-response" not in caplog.text
        await settings.async_refresh()
        await batteries.async_refresh()
        assert hass.states.get(entity_id).state == STATE_ON
        assert api.smart_batteries.await_count == 2
        restored = registry.async_get(entity_id)
        assert restored.id == saved.id
        assert restored.device_id == saved.device_id
        assert restored.name == "Custom trading"
        assert registry.async_get(battery_id).device_id == battery.device_id
        assert (
            api.user_smart_trading.await_args_list
            == [call(site_reference="test-site")] * 6
        )
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_trading_cooldown_does_not_block_user_settings(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Respect Retry-After for this optional read while updating other resources."""
    freezer.move_to("2027-01-02T09:00:00Z")
    api = _provider(False)
    api.user_smart_trading.side_effect = RateLimitException(
        "UserSmartTrading", retry_after=90
    )
    entry = _entry(hass)
    settings = FrankEnergieSettingsCoordinator(hass, entry, api)
    batteries = FrankEnergieBatteryCoordinator(hass, entry, api, settings)
    await settings.async_refresh()
    api.user_smart_trading.side_effect = None
    await settings.async_refresh()
    await batteries.async_refresh()
    assert settings.last_update_success
    assert settings.data[DATA_USER_SMART_TRADING].fetched is False
    assert api.user.await_count == 2
    api.user_smart_trading.assert_awaited_once_with(site_reference="test-site")
    api.smart_batteries.assert_not_awaited()
    freezer.tick(91)
    await settings.async_refresh()
    assert settings.data[DATA_USER_SMART_TRADING].activated is False
    assert api.user_smart_trading.await_count == 2


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (AuthRequiredException("expired"), ConfigEntryAuthFailed),
        (
            RequestException("user-error: authentication required"),
            ConfigEntryAuthFailed,
        ),
        (
            RateLimitException(FrankEnergie.RENEW_TOKEN_OPERATIONNAME, retry_after=120),
            UpdateFailed,
        ),
        (asyncio.CancelledError(), asyncio.CancelledError),
    ],
)
async def test_trading_propagates_authentication_and_cancellation(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    error: BaseException,
    expected: type[BaseException],
) -> None:
    """Never turn a failed login, shared cooldown or cancellation into an off state."""
    freezer.move_to("2027-01-02T09:00:00Z")
    api = _provider(False)
    api.user_smart_trading.side_effect = error
    settings = FrankEnergieSettingsCoordinator(hass, _entry(hass), api)
    with pytest.raises(expected):
        await settings._async_update_data()
    api.user_smart_trading.assert_awaited_once_with(site_reference="test-site")


async def test_public_and_missing_site_do_not_read_trading(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Require both credentials and a nonempty selected site."""
    freezer.move_to("2027-01-02T09:00:00Z")
    api = _provider(False)
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    settings = FrankEnergieSettingsCoordinator(hass, entry, api)
    batteries = FrankEnergieBatteryCoordinator(hass, entry, api, settings)
    await settings.async_refresh()
    await batteries.async_refresh()
    api.is_authenticated = False
    hass.config_entries.async_update_entry(entry, data={"site_reference": "test-site"})
    await settings.async_refresh()
    await batteries.async_refresh()
    api.user_smart_trading.assert_not_awaited()
    api.smart_batteries.assert_not_awaited()


async def test_only_activation_enables_site_inventory(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Ignore other flags, reject malformed fields and drop stale site status."""
    freezer.move_to("2027-01-02T09:00:00Z")
    api = _provider(False)
    entry = _entry(hass)
    status = api.user_smart_trading.return_value
    status.is_activated = True
    status.is_app_onboarding_available = False
    status.is_available_in_country = False
    settings = FrankEnergieSettingsCoordinator(hass, entry, api)
    batteries = FrankEnergieBatteryCoordinator(hass, entry, api, settings)
    await settings.async_refresh()
    await batteries.async_refresh()
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "site_reference": "other-site"}
    )
    await batteries.async_refresh()
    assert batteries.verified_inventory_ids is None
    for field, invalid in (
        ("has_accepted_terms", 1),
        ("user_created_at", datetime(2026, 9, 2)),
    ):
        bad_result = _trading_status(True)
        setattr(bad_result, field, invalid)
        api.user_smart_trading.return_value = bad_result
        await settings.async_refresh()
        await batteries.async_refresh()
        assert not settings.data[DATA_USER_SMART_TRADING].fetched
    api.smart_batteries.assert_awaited_once_with(site_reference="test-site")


async def test_superseded_inventory_is_not_verified(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Recheck site enrollment when an inventory overlaps a settings refresh."""
    freezer.move_to("2027-01-02T09:00:00Z")
    api = _provider(True)
    entry = _entry(hass)
    settings = FrankEnergieSettingsCoordinator(hass, entry, api)
    batteries = FrankEnergieBatteryCoordinator(hass, entry, api, settings)
    await settings.async_refresh()

    async def inventory(*, site_reference: str) -> SmartBatteries:
        """Deactivate trading before the previous inventory completes."""
        assert site_reference == "test-site"
        api.user_smart_trading.return_value = _trading_status(False)
        await settings.async_refresh()
        return SmartBatteries([])

    api.smart_batteries.side_effect = inventory
    await batteries.async_refresh()
    assert batteries.verified_inventory_ids is None
    assert batteries.data[DATA_BATTERIES] is None
    assert settings.data[DATA_USER_SMART_TRADING].activated is False
    api.smart_batteries.assert_awaited_once_with(site_reference="test-site")


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("inactive", [True, False])
async def test_detail_overlap_does_not_confirm_battery_absence(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, inactive: bool
) -> None:
    """A settings change during details cannot verify a stale partial inventory."""
    freezer.move_to("2027-01-02T09:00:00Z")
    entry = _entry(hass)
    api = _provider(True)
    api.smart_batteries.return_value.batteries[
        1
    ].summary = SmartBatterySummary.from_dict(
        {"lastKnownStatus": "CHARGE_SMART_HOME", "lastUpdate": "2027-01-02T09:00:00Z"}
    )
    await _setup(hass, entry, api)
    batteries = entry.runtime_data.battery_coordinator
    settings = entry.runtime_data.settings_coordinator
    registry = er.async_get(hass)
    battery_id = registry.async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_fixture-b_yesterday_total"
    )
    assert battery_id is not None
    registered = registry.async_get(battery_id)
    assert registered is not None
    assert batteries.verified_inventory_ids == {"fixture-a", "fixture-b"}
    previous = batteries.data
    previous_report = batteries._battery_steering["fixture-b"].reported
    assert previous_report is not None
    api.smart_batteries.return_value = SmartBatteries([SmartBattery(id="fixture-a")])

    async def detail(device_id: str) -> None:
        """Refresh enrollment after the inventory but before its detail completes."""
        assert device_id == "fixture-a"
        api.user_smart_trading.return_value = (
            _trading_status(False) if inactive else None
        )
        await settings.async_refresh()

    api.smart_battery_details.side_effect = detail
    try:
        await batteries.async_refresh()
        assert settings.last_update_success
        assert settings.data[DATA_USER_SMART_TRADING].activated is (
            False if inactive else None
        )
        assert not batteries.last_update_success
        assert batteries.data is previous
        assert batteries.verified_inventory_ids is None
        assert batteries._battery_steering["fixture-b"].reported == previous_report
        assert not entry.runtime_data.stale_device_absences
        assert registry.async_get(battery_id).id == registered.id
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.usefixtures("enable_custom_integrations")
@pytest.mark.parametrize("legacy", [True, False])
async def test_settings_failure_preserves_only_account_inventory(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, legacy: bool
) -> None:
    """Keep independent legacy polling but fail closed for site-scoped enrollment."""
    freezer.move_to("2027-01-02T09:00:00Z")
    api = _provider(True)
    api.user.return_value.smartTrading["isActivated"] = True
    if legacy:
        api.user_smart_trading = None
    entry = _entry(hass)
    await _setup(hass, entry, api)
    settings = entry.runtime_data.settings_coordinator
    batteries = entry.runtime_data.battery_coordinator
    try:
        assert settings.last_update_success
        assert batteries.verified_inventory_ids == {"fixture-a", "fixture-b"}
        api.smart_batteries.reset_mock()

        cached = settings.data
        api.UserSites.side_effect = TimeoutError()
        await settings.async_refresh()
        assert not settings.last_update_success
        assert settings.data is cached
        await batteries.async_refresh()
        if legacy:
            api.smart_batteries.assert_awaited_once_with()
            assert batteries.data[DATA_BATTERIES] is not None
            assert batteries.verified_inventory_ids == {"fixture-a", "fixture-b"}
        else:
            api.smart_batteries.assert_not_awaited()
            assert batteries.data[DATA_BATTERIES] is None
            assert batteries.verified_inventory_ids is None
        assert not entry.runtime_data.stale_device_absences
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.parametrize("error", [NetworkError("private"), ValueError("private")])
async def test_optional_reads_preserve_independent_data(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, error: Exception
) -> None:
    """Optional SDK failures must not invalidate successfully fetched account data."""
    freezer.move_to("2027-01-02T09:00:00Z")
    api = _provider(True)
    entry = _entry(hass)
    settings = FrankEnergieSettingsCoordinator(hass, entry, api)
    batteries = FrankEnergieBatteryCoordinator(hass, entry, api, settings)
    await settings.async_refresh()
    api.smart_batteries.side_effect = error
    await batteries.async_refresh()
    assert batteries.last_update_success
    assert batteries.data[DATA_BATTERIES] is None
    assert batteries.verified_inventory_ids is None
    api.user_smart_trading.side_effect = error
    await settings.async_refresh()
    assert settings.last_update_success
    assert settings.data[DATA_USER] is not None
    assert not settings.data[DATA_USER_SMART_TRADING].fetched


@pytest.fixture
async def trading_barrier_clock() -> AsyncIterator[None]:
    """Use one real monotonic clock for all concurrent test barriers."""
    with patch.object(asyncio.get_running_loop(), "time", freezegun_api.real_monotonic):
        yield


async def _wait_for_trading_barrier(event: asyncio.Event) -> None:
    """Bound a test barrier even under a frozen wall clock."""
    await asyncio.wait_for(event.wait(), 5)


@pytest.mark.usefixtures("enable_custom_integrations", "trading_barrier_clock")
@pytest.mark.parametrize("overlap", ["before_inventory", "during_details"])
async def test_inflight_enrollment_cannot_authorize_inventory(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, overlap: str
) -> None:
    """Reject the old enrollment while a newer selected-site read is uncommitted."""
    freezer.move_to("2027-01-02T09:00:00Z")
    api = _provider(True)
    entry = _entry(hass)
    await _setup(hass, entry, api)
    settings = entry.runtime_data.settings_coordinator
    batteries = entry.runtime_data.battery_coordinator
    assert batteries.verified_inventory_ids == {"fixture-a", "fixture-b"}
    previous = batteries.data
    api.smart_batteries.reset_mock()
    api.smart_batteries.return_value = SmartBatteries([SmartBattery(id="fixture-a")])
    entered = asyncio.Event()
    release = asyncio.Event()
    details_entered = asyncio.Event()
    details_release = asyncio.Event()

    async def trading(**kwargs: object) -> object:
        """Hold an enrollment revocation until the old inventory finishes."""
        entered.set()
        await _wait_for_trading_barrier(release)
        return _trading_status(False)

    async def details(battery_id: str) -> None:
        """Hold the battery detail response across the settings refresh."""
        if overlap == "during_details":
            details_entered.set()
            await _wait_for_trading_barrier(details_release)

    api.user_smart_trading.side_effect = trading
    api.smart_battery_details.side_effect = details
    poll = None
    refresh = None
    try:
        if overlap == "during_details":
            poll = asyncio.create_task(batteries.async_refresh())
            await _wait_for_trading_barrier(details_entered)
        refresh = asyncio.create_task(settings.async_refresh())
        await _wait_for_trading_barrier(entered)
        if poll is None:
            await batteries.async_refresh()
            api.smart_batteries.assert_not_awaited()
            assert batteries.data[DATA_BATTERIES] is None
        else:
            details_release.set()
            await poll
            assert not batteries.last_update_success
            assert batteries.data is previous
        assert batteries.verified_inventory_ids is None
        assert not entry.runtime_data.stale_device_absences
    finally:
        release.set()
        details_release.set()
        for task in (poll, refresh):
            if task is not None:
                await task
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


@pytest.mark.usefixtures("trading_barrier_clock")
@pytest.mark.parametrize("cancel", [True, False])
async def test_failed_inventory_keeps_steering_history(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, cancel: bool
) -> None:
    """Discard uncommitted steering observations even on failure or cancellation."""
    freezer.move_to("2027-01-02T09:00:00Z")
    api = _provider(True)
    entry = _entry(hass)
    settings = FrankEnergieSettingsCoordinator(hass, entry, api)
    batteries = FrankEnergieBatteryCoordinator(hass, entry, api, settings)
    await settings.async_refresh()
    api.smart_batteries.return_value.batteries[
        1
    ].summary = SmartBatterySummary.from_dict(
        {"lastKnownStatus": "CHARGE_SMART_HOME", "lastUpdate": "2027-01-02T09:00:00Z"}
    )
    await batteries.async_refresh()
    prior = batteries._battery_steering["fixture-b"].reported
    api.smart_batteries.return_value = SmartBatteries([SmartBattery(id="fixture-a")])
    entered = asyncio.Event()
    release = asyncio.Event()
    sibling_entered = asyncio.Event()
    sibling_release = asyncio.Event()
    sibling_finished = asyncio.Event()

    async def detail(battery_id: str) -> None:
        """Suspend after the inventory has removed the previous steering record."""
        entered.set()
        await _wait_for_trading_barrier(release)
        if not cancel:
            raise UpdateFailed("synthetic failure")

    async def sessions(*args: object, **kwargs: object) -> None:
        """A sibling request must be drained before the failed poll returns."""
        sibling_entered.set()
        try:
            await _wait_for_trading_barrier(sibling_release)
        finally:
            sibling_finished.set()

    api.smart_battery_details.side_effect = detail
    api.smart_battery_sessions.side_effect = sessions
    poll = asyncio.create_task(batteries.async_refresh())
    try:
        await _wait_for_trading_barrier(entered)
        await _wait_for_trading_barrier(sibling_entered)
        if cancel:
            poll.cancel()
            with pytest.raises(asyncio.CancelledError):
                await poll
        else:
            release.set()
            await poll
        assert sibling_finished.is_set()
        assert batteries.verified_inventory_ids is None
        assert batteries._battery_steering["fixture-b"].reported == prior
    finally:
        release.set()
        sibling_release.set()
        if not poll.done():
            poll.cancel()
        await asyncio.gather(poll, return_exceptions=True)


async def test_superseded_inventory_never_records_settings(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A settings response fetched under revoked enrollment must not become fresh."""
    freezer.move_to("2027-01-02T09:00:00Z")
    api = _provider(True)
    api.smart_battery_settings = AsyncMock(return_value="old")
    entry = _entry(hass)
    settings = FrankEnergieSettingsCoordinator(hass, entry, api)
    batteries = FrankEnergieBatteryCoordinator(hass, entry, api, settings)
    await settings.async_refresh()
    await batteries.async_refresh()
    batteries.invalidate_battery_settings("fixture-a")
    prior = batteries._battery_settings.copy()
    prior_times = batteries._battery_settings_fetched_at.copy()
    prior_recorded = batteries._battery_settings_recorded.copy()

    async def fetch(device_id: str) -> str:
        """Revoke enrollment while adjustable settings are being fetched."""
        api.user_smart_trading.return_value = _trading_status(False)
        await settings.async_refresh()
        return "superseded"

    api.smart_battery_settings.side_effect = fetch
    await batteries.async_refresh()
    assert not batteries.last_update_success
    assert batteries._battery_settings == prior
    assert batteries._battery_settings_fetched_at == prior_times
    assert batteries._battery_settings_recorded == prior_recorded
    assert not batteries._battery_settings_retry_after
    api.smart_battery_settings.reset_mock(side_effect=True, return_value=True)
    api.smart_battery_settings.return_value = "fresh"
    api.user_smart_trading.return_value = _trading_status(True)
    await settings.async_refresh()
    await batteries.async_refresh()
    api.smart_battery_settings.assert_awaited_once_with("fixture-a")
    assert batteries._battery_settings["fixture-a"] == "fresh"


@pytest.mark.usefixtures("trading_barrier_clock")
async def test_trading_barrier_has_real_timeout(freezer: FrozenDateTimeFactory) -> None:
    """A missing event must terminate under frozen wall-clock time."""
    freezer.move_to("2027-01-02T09:00:00Z")
    event = asyncio.Event()
    wait = event.wait()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(wait, 0.01)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (AuthRequiredException("expired"), ConfigEntryAuthFailed),
        (
            RateLimitException(FrankEnergie.RENEW_TOKEN_OPERATIONNAME, retry_after=120),
            UpdateFailed,
        ),
        (asyncio.CancelledError(), asyncio.CancelledError),
    ],
)
async def test_inventory_preserves_fatal_error_semantics(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    error: BaseException,
    expected: type[BaseException],
) -> None:
    """Optional inventory failures must not hide auth, backoff or cancellation."""
    freezer.move_to("2027-01-02T09:00:00Z")
    api = _provider(True)
    api.smart_batteries.side_effect = error
    entry = _entry(hass)
    settings = FrankEnergieSettingsCoordinator(hass, entry, api)
    batteries = FrankEnergieBatteryCoordinator(hass, entry, api, settings)
    await settings.async_refresh()
    with pytest.raises(expected):
        await batteries._async_update_data()
    assert batteries.verified_inventory_ids is None
