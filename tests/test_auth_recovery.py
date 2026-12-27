"""Exercise credential rotation through real SDK requests and Home Assistant entries."""

import asyncio
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from secrets import token_bytes
from unittest.mock import AsyncMock, patch

import jwt
import pytest
from aiohttp import ClientConnectionError
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import (
    CONF_ACCESS_TOKEN,
    CONF_PASSWORD,
    CONF_TOKEN,
    CONF_USERNAME,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.loader import async_get_integration
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from python_frank_energie import FrankEnergie
from python_frank_energie.exceptions import (
    AuthException,
    AuthRequiredException,
    FrankEnergieException,
    RateLimitException,
)
from yarl import URL

from custom_components.frank_energie.const import DOMAIN
from custom_components.frank_energie.coordinator import (
    FrankEnergieBatterySessionCoordinator,
    FrankEnergieSettingsCoordinator,
)
from custom_components.frank_energie.rate_limit import AuthenticationUnavailable
from tests.utils import ResponseMocks

_SITES = {"data": {"userSites": [{"reference": "site-1"}]}}
_REJECTED = {"errors": [{"message": "user-error:refresh-token-invalid"}]}


def _token(hours: int) -> str:
    """Issue a synthetic token with a deterministic expiry relative to the test clock."""
    return jwt.encode(
        {"exp": datetime.now(UTC) + timedelta(hours=hours)}, token_bytes(32)
    )


@pytest.fixture
def entry(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> MockConfigEntry:
    """Start with an expired access token and a configured delivery site."""
    freezer.move_to("2026-12-26 10:00:00+00:00")
    config = MockConfigEntry(
        domain=DOMAIN,
        unique_id="site-1",
        title="Test site",
        data={
            "site_reference": "site-1",
            CONF_ACCESS_TOKEN: _token(-1),
            CONF_TOKEN: _token(24),
        },
        options={
            CONF_USERNAME: "test@example.invalid",
            CONF_PASSWORD: "synthetic-password",
        },
    )
    config.add_to_hass(hass)
    return config


def _settings(
    hass: HomeAssistant, entry: MockConfigEntry
) -> FrankEnergieSettingsCoordinator:
    """Construct a fresh SDK client from persisted data, as on restart."""
    api = FrankEnergie(
        clientsession=async_get_clientsession(hass),
        auth_token=entry.data[CONF_ACCESS_TOKEN],
        refresh_token=entry.data[CONF_TOKEN],
    )
    return FrankEnergieSettingsCoordinator(hass, entry, api)


def _respond(
    mock: AiohttpClientMocker,
    *responses: Mapping[str, object] | Exception | int | AiohttpClientMockResponse,
) -> None:
    """Supply ordered provider responses without mocking SDK credential transitions."""
    queue = iter(responses)

    async def respond(
        method: str, url: URL, payload: dict[str, object]
    ) -> AiohttpClientMockResponse:
        """Serve the next response at the HTTP boundary."""
        response = next(queue)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, int):
            return AiohttpClientMockResponse(
                method, url, status=response, headers={"Retry-After": "120"}
            )
        if isinstance(response, AiohttpClientMockResponse):
            return response
        return AiohttpClientMockResponse(
            method, url, json=response, headers={"Content-Type": "application/json"}
        )

    mock.post(FrankEnergie.DATA_URL, side_effect=respond)


def _operations(mock: AiohttpClientMocker) -> list[str]:
    """Expose just the operation names, excluding variables and headers."""
    return [request[2]["operationName"] for request in mock.mock_calls]


@pytest.mark.parametrize("fail_read", [False, True])
async def test_implicit_renewal_survives_restart(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    fail_read: bool,
) -> None:
    """Save both rotated tokens even if the request following renewal fails."""
    settings = _settings(hass, entry)
    pair = {"authToken": _token(1), "refreshToken": _token(48)}
    _respond(
        aioclient_mock,
        {"data": {"renewToken": pair}},
        TimeoutError() if fail_read else _SITES,
        _SITES,
    )
    if fail_read:
        with pytest.raises(FrankEnergieException):
            await settings._fetch_user_sites()
    else:
        sites = await settings._fetch_user_sites()
        assert sites is not None
        assert sites.reference == "site-1"
    assert entry.data[CONF_ACCESS_TOKEN] == pair["authToken"]
    assert entry.data[CONF_TOKEN] == pair["refreshToken"]
    restarted = await _settings(hass, entry)._fetch_user_sites()
    assert restarted is not None
    assert restarted.reference == "site-1"
    assert _operations(aioclient_mock) == ["RenewToken", "UserSites", "UserSites"]


async def test_rejected_refresh_restores_polling(
    hass: HomeAssistant, entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    """Log in once after the SDK clears authentication, then resume site polling."""
    settings = _settings(hass, entry)
    pair = {"authToken": _token(1), "refreshToken": _token(48)}
    _respond(aioclient_mock, _REJECTED, {"data": {"login": pair}}, _SITES, _SITES)
    options = dict(entry.options)
    sites = await settings._fetch_user_sites()
    assert sites is not None
    assert sites.reference == "site-1"
    assert entry.data[CONF_ACCESS_TOKEN] == pair["authToken"]
    assert entry.data[CONF_TOKEN] == pair["refreshToken"]
    assert entry.data["site_reference"] == "site-1"
    assert dict(entry.options) == options
    restarted = await _settings(hass, entry)._fetch_user_sites()
    assert restarted is not None
    assert restarted.reference == "site-1"
    assert _operations(aioclient_mock) == [
        "RenewToken",
        "Login",
        "UserSites",
        "UserSites",
    ]


async def test_settings_share_one_silent_login(
    hass: HomeAssistant, entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    """The two parallel settings reads resume on the same recovered session."""
    settings = _settings(hass, entry)
    pair = {"authToken": _token(1), "refreshToken": _token(48)}
    profile = {"data": {"me": {"countryCode": "NL"}}}
    _respond(
        aioclient_mock, _REJECTED, {"data": {"login": pair}}, _SITES, profile, profile
    )
    await settings.async_refresh()
    assert settings.last_update_success
    sites = settings.data["user_sites"]
    user = settings.data["user"]
    assert sites is not None
    assert sites.reference == "site-1"
    assert user is not None
    assert user.countryCode == "NL"
    assert _operations(aioclient_mock).count("Login") == 1
    assert _operations(aioclient_mock).count("RenewToken") == 1
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("setup", [False, True])
@pytest.mark.usefixtures("enable_custom_integrations")
async def test_only_unusable_login_starts_reauth(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    missing: bool,
    setup: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A missing or explicitly rejected password reaches the real HA flow once."""
    if missing:
        hass.config_entries.async_update_entry(entry, options={})
    original = dict(entry.data)
    _respond(
        aioclient_mock,
        _REJECTED,
        {"errors": [{"message": "user-error:password-invalid"}]},
    )
    if setup:
        assert not await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state is ConfigEntryState.SETUP_ERROR
    else:
        # Core imports the flow handler at setup, before runtime polling.
        integration = await async_get_integration(hass, DOMAIN)
        await integration.async_get_platform("config_flow")
        settings = _settings(hass, entry)
        await settings.async_refresh()
        assert isinstance(settings.last_exception, ConfigEntryAuthFailed)
    await hass.async_block_till_done()
    (flow,) = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["source"] == SOURCE_REAUTH
    assert flow["context"]["entry_id"] == entry.entry_id
    assert _operations(aioclient_mock) == (
        ["RenewToken"] if missing else ["RenewToken", "Login"]
    )
    assert dict(entry.data) == original
    for secret in (
        original[CONF_ACCESS_TOKEN],
        original[CONF_TOKEN],
        "synthetic-password",
    ):
        assert secret not in caplog.text


@pytest.mark.parametrize("login", [False, True])
@pytest.mark.parametrize(
    "error",
    [
        TimeoutError(),
        ClientConnectionError(),
        503,
        {"errors": [{"message": "temporarily unavailable"}]},
    ],
    ids=["timeout", "network", "503", "graphql"],
)
async def test_transient_authentication_recovers_on_a_later_poll(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    login: bool,
    error: Exception | int | dict[str, object],
) -> None:
    """Throttle competing polls, keep saved state, then recover without a prompt."""
    settings = _settings(hass, entry)
    original = dict(entry.data)
    pair = {"authToken": _token(1), "refreshToken": _token(48)}
    start = [_REJECTED] if login else []
    _respond(
        aioclient_mock,
        *start,
        error,
        {"data": {"login" if login else "renewToken": pair}},
        _SITES,
    )
    with pytest.raises(AuthenticationUnavailable) as failure:
        await settings._fetch_user_data()
    assert failure.value.retry_after is not None
    assert 24 <= failure.value.retry_after <= 30
    with pytest.raises(AuthenticationUnavailable):
        await settings._fetch_authenticated(settings.api.UserSites)
    assert _operations(aioclient_mock) == (
        ["RenewToken", "Login"] if login else ["RenewToken"]
    )
    assert dict(entry.data) == original
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    freezer.tick(timedelta(seconds=31))
    sites = await settings._fetch_user_sites()
    assert sites is not None
    assert sites.reference == "site-1"
    assert entry.data[CONF_ACCESS_TOKEN] == pair["authToken"]
    assert entry.data[CONF_TOKEN] == pair["refreshToken"]
    assert _operations(aioclient_mock).count("RenewToken") == (1 if login else 2)


@pytest.mark.parametrize("login", [False, True])
async def test_provider_cooldown_shared_with_battery_sessions(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    login: bool,
) -> None:
    """Honor Retry-After even when the SDK cleared its credentials before login."""
    settings = _settings(hass, entry)
    battery = FrankEnergieBatterySessionCoordinator(hass, entry, settings.api, "device")
    pair = {"authToken": _token(1), "refreshToken": _token(48)}
    start = [_REJECTED] if login else []
    _respond(
        aioclient_mock,
        *start,
        429,
        {"data": {"login" if login else "renewToken": pair}},
        _SITES,
    )
    with pytest.raises(UpdateFailed) as failure:
        await battery._async_update_data()
    assert failure.value.retry_after is not None
    assert failure.value.retry_after >= 120
    freezer.tick(timedelta(seconds=119))
    with pytest.raises(RateLimitException):
        await settings._fetch_user_sites()
    assert aioclient_mock.call_count == len(start) + 1
    freezer.tick(timedelta(seconds=2))
    sites = await settings._fetch_user_sites()
    assert sites is not None
    assert sites.reference == "site-1"
    assert entry.data[CONF_TOKEN] == pair["refreshToken"]


async def test_public_prices_during_authentication_outage(
    hass: HomeAssistant, entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    """Use a separate public client while the account's refresh service is down."""
    settings = _settings(hass, entry)
    responses = ResponseMocks()
    responses.add(datetime(2026, 12, 26, tzinfo=UTC), [0.2] * 24, [1.23] * 24)
    _respond(aioclient_mock, 503, next(responses))
    public, account = await settings._fetch_price_sources(
        date(2026, 12, 26), date(2026, 12, 27), "NL"
    )
    assert public is not None
    assert len(public.electricity.all) == 24
    assert account is None
    assert _operations(aioclient_mock) == ["RenewToken", "MarketPrices"]
    assert "Authorization" not in aioclient_mock.mock_calls[-1][3]


async def test_explicit_session_renewal_is_persisted(
    hass: HomeAssistant, entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    """A session read uses the same rotation path as other account coordinators."""
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_ACCESS_TOKEN: _token(1)}
    )
    settings = _settings(hass, entry)
    battery = FrankEnergieBatterySessionCoordinator(hass, entry, settings.api, "device")
    pair = {"authToken": _token(2), "refreshToken": _token(48)}
    _respond(aioclient_mock, {"data": {"renewToken": pair}})
    sessions = AsyncMock(side_effect=[AuthException("expired"), None])
    with patch.object(settings.api, "smart_battery_sessions", sessions):
        assert await battery._async_update_data() is None
    assert sessions.await_count == 2
    assert _operations(aioclient_mock) == ["RenewToken"]
    assert entry.data[CONF_ACCESS_TOKEN] == pair["authToken"]
    assert entry.data[CONF_TOKEN] == pair["refreshToken"]


async def test_simultaneous_recovery_does_not_repeat_a_mutation(
    hass: HomeAssistant, entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    """Two denied operations on one pair can rotate it only once."""
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_ACCESS_TOKEN: _token(1)}
    )
    settings = _settings(hass, entry)
    pair = {"authToken": _token(2), "refreshToken": _token(48)}
    _respond(aioclient_mock, _REJECTED, {"data": {"login": pair}})

    async def denied() -> None:
        """Finish both initial requests with the original credential generation."""
        # Yield once so both tasks have started before either is denied.
        await asyncio.sleep(0)
        raise AuthRequiredException("expired")

    operation = AsyncMock(side_effect=denied)
    results = await asyncio.gather(
        settings.async_api_call("smart_battery_update_settings", operation),
        settings.async_api_call("enode_update_vehicle_charge_settings", operation),
        return_exceptions=True,
    )
    assert all(isinstance(outcome, UpdateFailed) for outcome in results)
    assert operation.await_count == 2
    assert _operations(aioclient_mock) == ["RenewToken", "Login"]
    assert entry.data[CONF_TOKEN] == pair["refreshToken"]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_setup_retry_does_not_restore_rejected_tokens(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Retain the need to log in across HA's teardown of a failed setup."""
    original = dict(entry.data)
    _respond(aioclient_mock, _REJECTED, 503, 503)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert _operations(aioclient_mock) == ["RenewToken", "Login"]
    freezer.tick(timedelta(seconds=31))
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert _operations(aioclient_mock) == ["RenewToken", "Login", "Login"]
    assert dict(entry.data) == original
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


async def test_late_rotation_cannot_overwrite_reconfigured_entry(
    hass: HomeAssistant, entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    """An old client's in-flight request loses ownership after reconfiguration."""
    settings = _settings(hass, entry)
    replacement = {**entry.data, CONF_ACCESS_TOKEN: _token(2), CONF_TOKEN: _token(48)}

    async def reconfigured(
        method: str, url: URL, payload: dict[str, object]
    ) -> AiohttpClientMockResponse:
        """Simulate a different successful sign-in during provider I/O."""
        hass.config_entries.async_update_entry(entry, data=replacement)
        return AiohttpClientMockResponse(
            method,
            url,
            json={
                "data": {
                    "renewToken": {"authToken": _token(1), "refreshToken": _token(24)}
                }
            },
        )

    aioclient_mock.post(FrankEnergie.DATA_URL, side_effect=reconfigured)
    await settings._try_renew_token()
    assert dict(entry.data) == replacement
    assert _operations(aioclient_mock) == ["RenewToken"]


async def test_entry_outage_and_token_rotation_are_isolated(
    hass: HomeAssistant, entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    """A second account can rotate while the first is backing off."""
    other = MockConfigEntry(
        domain=DOMAIN,
        unique_id="site-2",
        data={
            "site_reference": "site-2",
            CONF_ACCESS_TOKEN: _token(-2),
            CONF_TOKEN: _token(12),
        },
    )
    other.add_to_hass(hass)
    original = dict(entry.data)
    pair = {"authToken": _token(1), "refreshToken": _token(48)}
    _respond(
        aioclient_mock,
        500,
        {"data": {"renewToken": pair}},
        {"data": {"userSites": [{"reference": "site-2"}]}},
    )
    first = _settings(hass, entry)
    with pytest.raises(AuthenticationUnavailable):
        await first._fetch_user_sites()
    second = _settings(hass, other)
    sites = await second._fetch_authenticated(second.api.UserSites)
    assert sites is not None
    assert sites.reference == "site-2"
    assert other.data[CONF_ACCESS_TOKEN] == pair["authToken"]
    assert other.data[CONF_TOKEN] == pair["refreshToken"]
    assert dict(entry.data) == original


async def test_header_rotation_after_preflight_is_saved_on_failure(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Cross the SDK expiry boundary between preflight and request preparation."""
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_ACCESS_TOKEN: _token(1)}
    )
    settings = _settings(hass, entry)
    pair = {"authToken": _token(3), "refreshToken": _token(48)}
    _respond(aioclient_mock, {"data": {"renewToken": pair}}, TimeoutError())

    async def delayed_read() -> None:
        """Make the SDK renew while preparing the resource headers."""
        freezer.tick(timedelta(hours=1))
        await settings.api.UserSites()

    with pytest.raises(FrankEnergieException):
        await settings.async_api_call("UserSites", delayed_read)
    assert _operations(aioclient_mock) == ["RenewToken", "UserSites"]
    assert entry.data[CONF_ACCESS_TOKEN] == pair["authToken"]
    assert entry.data[CONF_TOKEN] == pair["refreshToken"]


async def test_authentication_throttle_without_retry_after_uses_shared_backoff(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Retain the typed 429 and progressively space automatic recovery attempts."""
    settings = _settings(hass, entry)
    throttle = AiohttpClientMockResponse("POST", URL(FrankEnergie.DATA_URL), status=429)
    _respond(aioclient_mock, throttle, TimeoutError())
    with pytest.raises(RateLimitException) as limited:
        await settings._fetch_user_sites()
    assert limited.value.retry_after is None
    with pytest.raises(AuthenticationUnavailable):
        await settings._fetch_user_data()
    assert _operations(aioclient_mock) == ["RenewToken"]
    freezer.tick(timedelta(seconds=31))
    with pytest.raises(AuthenticationUnavailable) as failed:
        await settings._fetch_user_sites()
    assert failed.value.retry_after is not None
    assert 48 <= failed.value.retry_after <= 60
    assert _operations(aioclient_mock) == ["RenewToken", "RenewToken"]
