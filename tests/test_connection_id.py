"""Regression coverage for selected-site electricity connection IDs."""

from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, PropertyMock, call, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry
from python_frank_energie import FrankEnergie
from python_frank_energie.exceptions import RequestException
from homeassistant.helpers.update_coordinator import UpdateFailed
from python_frank_energie.models import (
    ContractPriceResolutionChangeResult,
    ContractPriceResolutionState,
    User,
    UserSites,
)

from custom_components.frank_energie.const import (
    DATA_CONTRACT_PRICE_RESOLUTION_STATE,
    DATA_DELIVERY_SITE,
    DATA_USER,
    DOMAIN,
)
from custom_components.frank_energie.coordinator import (
    FrankEnergiePriceCoordinator,
    FrankEnergieSettingsCoordinator,
    _dict_to_market_prices,
    _empty_data,
    _extract_electricity_connection_id,
)

pytestmark = pytest.mark.freeze_time("2026-10-29T08:00:00+00:00")


@dataclass(slots=True)
class _ConnectionContext:
    """Keep each test's entry, API, and coordinators together."""

    entry: MockConfigEntry
    api: MagicMock
    settings: FrankEnergieSettingsCoordinator
    prices: FrankEnergiePriceCoordinator
    store: MagicMock


def _make_user(
    electricity_id: str | None = "electricity-alpha", *, include_gas: bool = False
) -> User:
    """Parse realistic user data with distinct row and connection identifiers."""
    connections: list[dict[str, str]] = []
    if include_gas:
        connections.append(
            {"id": "gas-row", "connectionId": "gas-alpha", "segment": "GAS"}
        )
    if electricity_id is not None:
        connections.append(
            {
                "id": "electricity-row",
                "connectionId": electricity_id,
                "segment": "ELECTRICITY",
            }
        )
    user = User.from_dict(
        {
            "data": {
                "me": {
                    "id": "test-user",
                    "email": "test@example.com",
                    "countryCode": "NL",
                    "connections": connections,
                }
            }
        }
    )
    assert user is not None
    return user


def _make_api(user_data: User | None) -> MagicMock:
    """Mock transport while preserving the published library's response models."""
    api = MagicMock(spec=FrankEnergie)
    api.is_authenticated = True
    api.user = AsyncMock(return_value=user_data)
    api.smart_hvac_status = AsyncMock(return_value=None)
    api.me = AsyncMock(return_value=None)
    api.contract_price_resolution_state = AsyncMock(
        return_value=ContractPriceResolutionState(
            active_option="PT15M",
            available_options=["PT15M", "PT60M"],
            is_change_request_possible=True,
        )
    )
    api.contract_price_resolution_request_change = AsyncMock(
        return_value=ContractPriceResolutionChangeResult(success=True)
    )
    return api


def _cached_payload() -> dict[str, object]:
    """Provide a complete quarter-hourly day for a genuinely fresh disk cache."""
    day_start = datetime(2026, 10, 29, tzinfo=ZoneInfo("Europe/Amsterdam")).astimezone(
        UTC
    )
    prices: list[dict[str, object]] = []
    for slot in range(96):
        interval_start = day_start + timedelta(minutes=slot * 15)
        prices.append(
            {
                "from": interval_start.isoformat(),
                "till": (interval_start + timedelta(minutes=15)).isoformat(),
                "marketPrice": 0.15,
                "marketPriceTax": 0.03,
                "sourcingMarkupPrice": 0.01,
                "energyTaxPrice": 0.12,
                "perUnit": "kwh",
            }
        )
    return {
        "site_reference": "site-alpha",
        "connection_id": "electricity-alpha",
        "prices_today": {
            "electricity": prices,
            "gas": [],
            "energy_country": "NL",
            "energy_type": "electricity",
            "electricity_resolution_minutes": 15,
            "gas_resolution_minutes": 60,
        },
        "prices_tomorrow": None,
        "contract_price_resolution_state": {
            "activeOption": "PT15M",
            "availableOptions": ["PT15M", "PT60M"],
            "isChangeRequestPossible": True,
        },
        "last_fetch_today": "2026-10-29T08:00:00+00:00",
        "last_fetch_tomorrow": None,
    }


@pytest.fixture(name="connection_context")
async def _connection_context(
    hass: HomeAssistant,
) -> AsyncGenerator[_ConnectionContext]:
    """Create real coordinators with selected-site data and mocked API/storage."""
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    hass.config.country = "NL"
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="connection-alpha",
        data={"site_reference": "site-alpha"},
        options={"resolution": "PT15M"},
    )
    entry.add_to_hass(hass)
    user_data = _make_user()
    api = _make_api(user_data)
    payload = _cached_payload()
    store = MagicMock()
    store.async_load = AsyncMock(return_value=payload)
    store.async_save = AsyncMock()
    with patch("custom_components.frank_energie.helpers.Store", return_value=store):
        settings = FrankEnergieSettingsCoordinator(hass, entry, api)
        settings.data = _empty_data()
        settings.data[DATA_USER] = user_data
        site_data = UserSites.from_dict(
            {
                "data": {
                    "userSites": [
                        {"reference": "site-alpha", "segments": ["ELECTRICITY"]}
                    ]
                }
            }
        )
        assert site_data is not None
        settings.data[DATA_DELIVERY_SITE] = site_data.deliverySites[0]
        prices = FrankEnergiePriceCoordinator(hass, entry, api, settings)
        prices.async_request_refresh = AsyncMock()
        cached_prices_payload = payload["prices_today"]
        assert isinstance(cached_prices_payload, dict)
        parsed_prices = _dict_to_market_prices(cached_prices_payload)
        assert parsed_prices is not None
        prices._fetch_prices_with_fallback = AsyncMock(return_value=parsed_prices)
        prices._refresh_tomorrow_cache = AsyncMock(return_value=None)
        yield _ConnectionContext(entry, api, settings, prices, store)


async def test_extracts_electricity_connection_id() -> None:
    """Choose the electricity connectionId instead of gas, row ID, or EAN."""
    assert _extract_electricity_connection_id(_make_user()) == "electricity-alpha"
    assert (
        _extract_electricity_connection_id(_make_user(include_gas=True))
        == "electricity-alpha"
    )


async def test_user_fetch_replaces_previous_connection_id(
    connection_context: _ConnectionContext,
) -> None:
    """Update an already cached ID when the selected site's connection changes."""
    connection_context.settings._connection_id = "old-electricity"
    connection_context.api.user.return_value = _make_user("new-electricity")

    await connection_context.settings._fetch_user_data()

    assert connection_context.settings._connection_id == "new-electricity"
    connection_context.api.user.assert_awaited_once_with("site-alpha")


@pytest.mark.parametrize("include_gas", [False, True])
async def test_user_fetch_clears_removed_electricity_connection(
    connection_context: _ConnectionContext, include_gas: bool
) -> None:
    """Clear a stale ID after a valid empty or gas-only user response."""
    connection_context.settings._connection_id = "old-electricity"
    connection_context.api.user.return_value = _make_user(None, include_gas=include_gas)

    await connection_context.settings._fetch_user_data()

    assert connection_context.settings._connection_id is None


@pytest.mark.parametrize("request_fails", [False, True])
async def test_missing_user_response_preserves_known_connection(
    connection_context: _ConnectionContext, request_fails: bool
) -> None:
    """Keep the known ID when user data is absent or retrieval fails."""
    connection_context.settings._connection_id = "known-electricity"
    connection_context.api.user.return_value = None
    if request_fails:
        connection_context.api.user.side_effect = RequestException("temporary failure")

    result = await connection_context.settings._fetch_user_data()

    assert result is None
    assert connection_context.settings._connection_id == "known-electricity"


async def test_fresh_price_cache_initializes_connection_without_fetching(
    connection_context: _ConnectionContext,
) -> None:
    """Restore the connection even when fresh cached prices skip the first poll."""
    assert connection_context.prices._connection_id is None

    await connection_context.prices.async_config_entry_first_refresh()

    assert connection_context.prices._connection_id == "electricity-alpha"
    connection_context.prices._fetch_prices_with_fallback.assert_not_awaited()
    connection_context.api.contract_price_resolution_state.assert_awaited_once_with(
        "electricity-alpha"
    )
    connection_context.api.user.assert_not_awaited()

    await connection_context.prices.async_set_resolution("PT60M")

    connection_context.api.contract_price_resolution_request_change.assert_awaited_once_with(
        "electricity-alpha", "PT60M"
    )


async def test_resolution_change_uses_latest_settings_connection(
    connection_context: _ConnectionContext,
) -> None:
    """Use changed settings immediately without waiting for a price refresh."""
    connection_context.prices._connection_id = "old-electricity"
    connection_context.settings.data[DATA_USER] = _make_user("new-electricity")

    await connection_context.prices.async_set_resolution("PT60M")

    assert connection_context.prices._connection_id == "new-electricity"
    connection_context.api.contract_price_resolution_request_change.assert_awaited_once_with(
        "new-electricity", "PT60M"
    )
    connection_context.api.user.assert_not_awaited()


@pytest.mark.parametrize("include_gas", [False, True])
async def test_resolution_change_rejects_removed_connection(
    connection_context: _ConnectionContext, include_gas: bool
) -> None:
    """Never mutate a connection removed by a valid settings response."""
    connection_context.prices._connection_id = "old-electricity"
    connection_context.settings.data[DATA_USER] = _make_user(
        None, include_gas=include_gas
    )

    await connection_context.prices.async_set_resolution("PT60M")

    assert connection_context.prices._connection_id is None
    connection_context.api.contract_price_resolution_request_change.assert_not_awaited()
    connection_context.prices.async_request_refresh.assert_not_awaited()


@pytest.mark.parametrize("include_gas", [False, True])
async def test_price_refresh_clears_removed_connection(
    connection_context: _ConnectionContext, include_gas: bool
) -> None:
    """Stop querying an old ID after an empty or gas-only settings response."""
    connection_context.prices._connection_id = "old-electricity"
    connection_context.settings.data[DATA_USER] = _make_user(
        None, include_gas=include_gas
    )

    await connection_context.prices._async_update_data()

    assert connection_context.prices._connection_id is None
    connection_context.api.contract_price_resolution_state.assert_not_awaited()


@pytest.mark.parametrize("missing_payload", [False, True])
async def test_resolution_change_preserves_id_without_settings_payload(
    connection_context: _ConnectionContext, missing_payload: bool
) -> None:
    """Retain a known same-entry ID when no authoritative user response exists."""
    connection_context.prices._connection_id = "known-electricity"
    connection_context.settings.data = None if missing_payload else _empty_data()

    await connection_context.prices.async_set_resolution("PT60M")

    assert connection_context.prices._connection_id == "known-electricity"
    connection_context.api.contract_price_resolution_request_change.assert_awaited_once_with(
        "known-electricity", "PT60M"
    )


@pytest.mark.parametrize("missing_payload", [False, True])
async def test_price_refresh_preserves_id_without_settings_payload(
    connection_context: _ConnectionContext, missing_payload: bool
) -> None:
    """Preserve the same-entry ID during temporary settings unavailability."""
    connection_context.prices._connection_id = "known-electricity"
    connection_context.settings.data = None if missing_payload else _empty_data()

    await connection_context.prices._async_update_data()

    assert connection_context.prices._connection_id == "known-electricity"
    connection_context.api.contract_price_resolution_state.assert_awaited_once_with(
        "known-electricity"
    )


async def test_resolution_connections_remain_entry_scoped(
    hass: HomeAssistant, connection_context: _ConnectionContext
) -> None:
    """Send each entry's resolution request to its own electricity connection."""
    other_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="connection-beta",
        data={"site_reference": "site-beta"},
        options={"resolution": "PT15M"},
    )
    other_entry.add_to_hass(hass)
    other_user = _make_user("electricity-beta")
    other_api = _make_api(other_user)
    other_settings = FrankEnergieSettingsCoordinator(hass, other_entry, other_api)
    other_settings.data = _empty_data()
    other_settings.data[DATA_USER] = other_user
    other_sites = UserSites.from_dict(
        {
            "data": {
                "userSites": [{"reference": "site-beta", "segments": ["ELECTRICITY"]}]
            }
        }
    )
    assert other_sites is not None
    other_settings.data[DATA_DELIVERY_SITE] = other_sites.deliverySites[0]
    other_prices = FrankEnergiePriceCoordinator(
        hass, other_entry, other_api, other_settings
    )
    other_prices.async_request_refresh = AsyncMock()

    await connection_context.prices.async_set_resolution("PT60M")
    await other_prices.async_set_resolution("PT60M")

    connection_context.api.contract_price_resolution_request_change.assert_awaited_once_with(
        "electricity-alpha", "PT60M"
    )
    other_api.contract_price_resolution_request_change.assert_awaited_once_with(
        "electricity-beta", "PT60M"
    )


async def test_connection_replacement_invalidates_old_change_permissions(
    connection_context: _ConnectionContext,
) -> None:
    """A new connection must not inherit the old connection's denied state."""
    old_state = ContractPriceResolutionState(
        active_option="PT15M",
        available_options=["PT15M", "PT60M"],
        is_change_request_possible=False,
    )
    connection_context.prices._connection_id = "old-electricity"
    connection_context.prices._resolution_state_connection_id = "old-electricity"
    connection_context.prices._api_resolution_state = old_state
    connection_context.prices._static_contract_price_resolution_state = old_state
    connection_context.prices.data[DATA_CONTRACT_PRICE_RESOLUTION_STATE] = old_state
    connection_context.settings.data[DATA_USER] = _make_user("new-electricity")

    await connection_context.prices.async_set_resolution("PT60M")

    assert connection_context.prices._connection_id == "new-electricity"
    assert (
        connection_context.prices._resolution_state_connection_id == "new-electricity"
    )
    # A status check precedes the mutation; the accepted change re-fetches it.
    assert connection_context.api.contract_price_resolution_state.await_args_list == [
        call("new-electricity"),
        call("new-electricity"),
    ]
    connection_context.api.contract_price_resolution_request_change.assert_awaited_once_with(
        "new-electricity", "PT60M"
    )


async def test_removed_connection_clears_all_resolution_metadata(
    connection_context: _ConnectionContext,
) -> None:
    """A gas-only response clears the old permissions and published status."""
    old_state = ContractPriceResolutionState(
        active_option="PT15M",
        available_options=["PT15M", "PT60M"],
        is_change_request_possible=True,
    )
    connection_context.prices._connection_id = "old-electricity"
    connection_context.prices._api_resolution_state = old_state
    connection_context.prices._static_contract_price_resolution_state = old_state
    connection_context.prices._resolution_state_connection_id = "old-electricity"
    connection_context.prices.data[DATA_CONTRACT_PRICE_RESOLUTION_STATE] = old_state
    connection_context.settings.data[DATA_USER] = _make_user(None)

    connection_context.prices._sync_connection_id()

    assert connection_context.prices._connection_id is None
    assert connection_context.prices._api_resolution_state is None
    assert connection_context.prices._static_contract_price_resolution_state is None
    assert connection_context.prices._resolution_state_connection_id is None
    assert connection_context.prices.data[DATA_CONTRACT_PRICE_RESOLUTION_STATE] is None


async def test_resolution_change_rejects_unverified_status(
    connection_context: _ConnectionContext,
) -> None:
    """Do not mutate when fresh eligibility cannot be retrieved from the API."""
    connection_context.api.contract_price_resolution_state.side_effect = (
        RequestException("temporary upstream failure")
    )

    with pytest.raises(
        UpdateFailed, match="Cannot verify resolution change eligibility"
    ):
        await connection_context.prices.async_set_resolution("PT60M")

    connection_context.api.contract_price_resolution_request_change.assert_not_awaited()
    assert connection_context.prices._api_resolution_state is None
    assert connection_context.prices._resolution_state_connection_id is None


async def test_warm_cache_does_not_publish_stale_resolution_status(
    connection_context: _ConnectionContext,
) -> None:
    """A fresh price cache remains useful when its resolution query fails."""
    connection_context.api.contract_price_resolution_state.side_effect = (
        RequestException("temporary upstream failure")
    )

    await connection_context.prices.async_config_entry_first_refresh()

    assert connection_context.prices._connection_id == "electricity-alpha"
    assert connection_context.prices._api_resolution_state is None
    assert connection_context.prices.data[DATA_CONTRACT_PRICE_RESOLUTION_STATE] is None
    connection_context.prices._fetch_prices_with_fallback.assert_not_awaited()


async def test_resolution_change_uses_latest_restrictions_for_replaced_connection(
    connection_context: _ConnectionContext,
) -> None:
    """The new connection's denied state blocks a previously permitted change."""
    allowed_state = ContractPriceResolutionState(
        active_option="PT15M",
        available_options=["PT15M", "PT60M"],
        is_change_request_possible=True,
    )
    blocked_state = ContractPriceResolutionState(
        active_option="PT15M",
        available_options=["PT15M", "PT60M"],
        is_change_request_possible=False,
    )
    connection_context.prices._connection_id = "old-electricity"
    connection_context.prices._resolution_state_connection_id = "old-electricity"
    connection_context.prices._api_resolution_state = allowed_state
    connection_context.settings.data[DATA_USER] = _make_user("new-electricity")
    connection_context.api.contract_price_resolution_state.return_value = blocked_state

    await connection_context.prices.async_set_resolution("PT60M")

    assert connection_context.prices._api_resolution_state is blocked_state
    assert (
        connection_context.prices._resolution_state_connection_id == "new-electricity"
    )
    connection_context.api.contract_price_resolution_request_change.assert_not_awaited()


async def test_resolution_state_discards_connection_changed_during_fetch(
    connection_context: _ConnectionContext,
) -> None:
    """Never publish a resolution state for a connection replaced mid-request."""
    connection_context.prices._sync_connection_id()

    async def _change_connection_during_fetch(
        connection_id: str,
    ) -> ContractPriceResolutionState:
        """Simulate the selected site's settings updating during the API await."""
        assert connection_id == "electricity-alpha"
        connection_context.settings.data[DATA_USER] = _make_user("electricity-beta")
        return ContractPriceResolutionState(
            active_option="PT15M",
            available_options=["PT15M", "PT60M"],
            is_change_request_possible=True,
        )

    connection_context.api.contract_price_resolution_state.side_effect = (
        _change_connection_during_fetch
    )

    state = await connection_context.prices._refresh_current_resolution_state()

    assert state is None
    assert connection_context.prices._connection_id == "electricity-beta"
    assert connection_context.prices._resolution_state_connection_id is None
    assert connection_context.prices._api_resolution_state is None
    assert connection_context.prices._static_contract_price_resolution_state is None
    assert connection_context.prices.data[DATA_CONTRACT_PRICE_RESOLUTION_STATE] is None
    connection_context.api.contract_price_resolution_state.assert_awaited_once_with(
        "electricity-alpha"
    )


async def test_mutation_rechecks_selected_connection_after_queuing(
    connection_context: _ConnectionContext,
) -> None:
    """Reject a queued change when account settings replace its target."""

    async def _run_after_settings_update(
        mutation: Callable[[], Awaitable[None]],
    ) -> None:
        """Change the selected connection before the queued mutation runs."""
        connection_context.settings.data[DATA_USER] = _make_user("electricity-beta")
        await mutation()

    connection_context.prices._mutation_queue.add = AsyncMock(
        side_effect=_run_after_settings_update
    )

    with pytest.raises(UpdateFailed, match="Electricity connection changed"):
        await connection_context.prices.async_set_resolution("PT60M")

    connection_context.api.contract_price_resolution_request_change.assert_not_awaited()
    assert connection_context.entry.options["resolution"] == "PT15M"


async def test_mutation_does_not_update_options_after_target_changes(
    connection_context: _ConnectionContext, caplog: pytest.LogCaptureFixture
) -> None:
    """Do not persist an old connection's choice after an in-flight switch."""

    async def _change_connection_during_mutation(
        connection_id: str, resolution: str
    ) -> ContractPriceResolutionChangeResult:
        """Simulate a successful API reply after settings switch connections."""
        assert connection_id == "electricity-alpha"
        assert resolution == "PT60M"
        connection_context.settings.data[DATA_USER] = _make_user("electricity-beta")
        return ContractPriceResolutionChangeResult(success=True)

    connection_context.api.contract_price_resolution_request_change.side_effect = (
        _change_connection_during_mutation
    )

    await connection_context.prices.async_set_resolution("PT60M")

    assert "not applying the previous connection's response" in caplog.text
    assert connection_context.entry.options["resolution"] == "PT15M"
    connection_context.api.contract_price_resolution_state.assert_awaited_once_with(
        "electricity-alpha"
    )
    connection_context.api.contract_price_resolution_request_change.assert_awaited_once_with(
        "electricity-alpha", "PT60M"
    )
    connection_context.prices.async_request_refresh.assert_awaited_once()


async def test_post_change_state_updates_static_cache(
    connection_context: _ConnectionContext,
) -> None:
    """Publish newly verified permissions after a successful mutation."""
    await connection_context.prices.async_set_resolution("PT60M")

    state = connection_context.api.contract_price_resolution_state.return_value
    assert connection_context.prices._static_contract_price_resolution_state is state
    assert connection_context.prices.data[DATA_CONTRACT_PRICE_RESOLUTION_STATE] is state
    assert (
        connection_context.prices._resolution_state_connection_id == "electricity-alpha"
    )


async def test_connection_replacement_invalidates_old_price_caches(
    connection_context: _ConnectionContext,
) -> None:
    """Avoid reusing a previous connection's price resolution and tomorrow cache."""
    payload = _cached_payload()
    prices_payload = payload["prices_today"]
    assert isinstance(prices_payload, dict)
    prices = _dict_to_market_prices(prices_payload)
    assert prices is not None

    connection_context.prices._connection_id = "electricity-alpha"
    connection_context.prices._static_prices_today = prices
    connection_context.prices.cached_prices_tomorrow = prices
    connection_context.prices.last_fetch_today = datetime.now(UTC)
    connection_context.prices.last_fetch_tomorrow = datetime.now(UTC)
    connection_context.settings.data[DATA_USER] = _make_user("electricity-beta")

    connection_context.prices._sync_connection_id()

    assert connection_context.prices._connection_id == "electricity-beta"
    assert connection_context.prices._static_prices_today is None
    assert connection_context.prices.cached_prices_tomorrow is None
    assert connection_context.prices.last_fetch_today is None
    assert connection_context.prices.last_fetch_tomorrow is None


async def test_transient_state_failure_keeps_verified_prices(
    hass: HomeAssistant, connection_context: _ConnectionContext
) -> None:
    """Keep the confirmed account interval and cached prices after a failed poll."""
    ctx = connection_context
    hass.config_entries.async_update_entry(ctx.entry, options={"resolution": "PT60M"})
    ctx.prices._sync_connection_id()
    ctx.prices._static_prices_today = (
        ctx.prices._fetch_prices_with_fallback.return_value
    )
    ctx.prices.last_fetch_today = datetime.now(UTC)

    verified_state = await ctx.prices._refresh_current_resolution_state()
    assert verified_state is not None
    assert ctx.prices.resolution == "PT15M"
    assert ctx.prices._is_cache_resolution_valid()

    ctx.api.contract_price_resolution_state.side_effect = RequestException(
        "temporary failure"
    )
    result = await ctx.prices._async_update_data()

    assert ctx.prices.resolution == "PT15M"
    assert ctx.prices._is_cache_resolution_valid()
    assert result[DATA_CONTRACT_PRICE_RESOLUTION_STATE] is verified_state
    ctx.prices._fetch_prices_with_fallback.assert_not_awaited()
    assert ctx.api.contract_price_resolution_state.await_count == 2


async def test_effective_resolution_change_invalidates_today_cache(
    connection_context: _ConnectionContext,
) -> None:
    """Fetch prices again if the account changes the active resolution."""
    ctx = connection_context
    ctx.prices._sync_connection_id()
    ctx.prices._static_prices_today = (
        ctx.prices._fetch_prices_with_fallback.return_value
    )
    ctx.prices.last_fetch_today = datetime.now(UTC)
    ctx.api.contract_price_resolution_state.return_value = ContractPriceResolutionState(
        active_option="PT60M",
        available_options=["PT15M", "PT60M"],
        is_change_request_possible=True,
    )

    await ctx.prices._async_update_data()

    ctx.prices._fetch_prices_with_fallback.assert_awaited_once()
    ctx.api.contract_price_resolution_state.assert_awaited_once_with(
        "electricity-alpha"
    )


async def test_stale_price_cache_only_fetches_resolution_state_once(
    connection_context: _ConnectionContext,
) -> None:
    """Avoid repeated status API calls when a stale cache requires live prices."""
    cached_payload = _cached_payload()
    cached_payload["last_fetch_today"] = "2026-10-28T08:00:00+00:00"
    connection_context.store.async_load.return_value = cached_payload

    # This coordinator-level test exercises the entry's setup phase directly.
    with patch.object(
        type(connection_context.entry),
        "state",
        new_callable=PropertyMock,
        return_value=ConfigEntryState.SETUP_IN_PROGRESS,
        create=True,
    ):
        await connection_context.prices.async_config_entry_first_refresh()

    connection_context.api.contract_price_resolution_state.assert_awaited_once_with(
        "electricity-alpha"
    )


async def test_selected_gas_site_has_hourly_resolution(
    connection_context: _ConnectionContext,
) -> None:
    """Follow selected site segments rather than unrelated user connections."""
    site_data = UserSites.from_dict(
        {"data": {"userSites": [{"reference": "site-alpha", "segments": ["GAS"]}]}}
    )
    assert site_data is not None
    connection_context.settings.data[DATA_DELIVERY_SITE] = site_data.deliverySites[0]
    connection_context.settings.data[DATA_USER] = _make_user(None, include_gas=True)

    assert connection_context.prices._price_contracts() == {"GAS"}
    assert connection_context.prices.resolution == "PT60M"
    await connection_context.prices._async_update_data()
    connection_context.api.contract_price_resolution_state.assert_not_awaited()
