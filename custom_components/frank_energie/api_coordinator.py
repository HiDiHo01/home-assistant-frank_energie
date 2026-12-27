"""Share Frank Energie credential recovery across an entry's coordinators."""

import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta

from aiohttp import ClientError
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_ACCESS_TOKEN,
    CONF_PASSWORD,
    CONF_TOKEN,
    CONF_USERNAME,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from python_frank_energie import FrankEnergie
from python_frank_energie.exceptions import (
    AuthException,
    AuthRequiredException,
    FrankEnergieException,
    RateLimitException,
    RefreshTokenInvalidException,
)
from python_frank_energie.models import Authentication

from .exceptions import EncryptionError
from .helpers import decrypt_password, preserve_legacy_credentials
from .rate_limit import get_rate_limit_state

_AUTH_EXPIRED = "Authentication has expired"
# These reads may be repeated once after recovery. In particular, never
# infer idempotence from the absence of an error response to a mutation.
_RETRYABLE_READS = frozenset({"UserSites", "user", "smart_battery_sessions"})
type _TokenPair = tuple[str | None, str | None]


def _has_saved_account(entry: ConfigEntry | None) -> bool:
    """Only enable credential recovery for entries carrying a refresh token."""
    refresh = entry.data.get(CONF_TOKEN) if entry is not None else None
    return isinstance(refresh, str) and bool(refresh)


def _login_rejected(error: AuthException | AuthRequiredException) -> bool:
    """Recognize the pinned SDK's explicit login denials, including wrapped HTTP 401."""
    # The SDK also uses AuthException for malformed responses and wraps
    # upstream errors (including HTTP 5xx) in it. Treat those as temporary.
    return (
        isinstance(error, AuthRequiredException)
        or isinstance(error.__cause__, AuthRequiredException)
        or str(error)
        in {
            "Invalid password",
            "Not authorized",
            "Forbidden: Invalid credentials.",
            "invalid credentials",
        }
    )


class FrankEnergieApiCoordinator[T](DataUpdateCoordinator[T]):
    """Run provider calls against the single client owned by a config entry."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        logger: logging.Logger,
        *,
        config_entry: ConfigEntry,
        api: FrankEnergie,
        name: str,
        update_interval: timedelta | None,
        always_update: bool = True,
    ) -> None:
        """Share authentication serialization and cooldowns, never resource data."""
        super().__init__(
            hass,
            logger,
            config_entry=config_entry,
            name=name,
            update_interval=update_interval,
            always_update=always_update,
        )
        self.api = api
        self.rate_limits = get_rate_limit_state(hass, config_entry)
        self._auth_lock = self.rate_limits.auth_lock

    @property
    def account_configured(self) -> bool:
        """Distinguish a cleared SDK session from an intentionally public entry."""
        return self.api.is_authenticated or _has_saved_account(self.config_entry)

    def _saved_tokens(self) -> _TokenPair:
        """Snapshot only the credentials for comparison across an await."""
        data = self.config_entry.data
        return data.get(CONF_ACCESS_TOKEN), data.get(CONF_TOKEN)

    def _save_tokens(self, previous: _TokenPair, pair: _TokenPair) -> None:
        """Commit a complete rotation only if this request still owns the old pair."""
        if self._saved_tokens() != previous:
            return
        if pair == previous:
            self.rate_limits.authentication_succeeded()
            return
        access, refresh = pair
        if not (
            isinstance(access, str) and access and isinstance(refresh, str) and refresh
        ):
            return
        data = {
            **self.config_entry.data,
            CONF_ACCESS_TOKEN: access,
            CONF_TOKEN: refresh,
        }
        options = dict(self.config_entry.options)
        try:
            preserve_legacy_credentials(self.hass, self.config_entry, options)
        except EncryptionError:
            # Keep the original data until the instance key is available again.
            self.logger.debug("Deferring migration of legacy Frank Energie credentials")
        else:
            data.pop(CONF_USERNAME, None)
            data.pop(CONF_PASSWORD, None)
        if options == self.config_entry.options:
            self.hass.config_entries.async_update_entry(self.config_entry, data=data)
        else:
            self.hass.config_entries.async_update_entry(
                self.config_entry, data=data, options=options
            )
        self.rate_limits.authentication_succeeded()

    async def _request[R](
        self, resource: str | None, request: Callable[[], Awaitable[R]]
    ) -> R:
        """Persist SDK header-time rotation even when the subsequent read fails."""
        previous = self._saved_tokens()
        before = self.api.get_tokens()
        try:
            return await self.rate_limits.async_call(
                resource, request, authenticated=self.api.is_authenticated
            )
        finally:
            after = self.api.get_tokens()
            if before == previous and after is not None and after != before:
                self._save_tokens(previous, after)

    async def async_api_call[**P, R](
        self,
        resource: str | None,
        method: Callable[P, Awaitable[R]],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> R:
        """Recover an account once, replaying only explicitly safe reads."""

        async def request() -> R:
            """Construct the coroutine only once the cooldown check passes."""
            return await method(*args, **kwargs)

        if not _has_saved_account(self.config_entry) or (
            not self.api.is_authenticated and resource in ("prices", "country_prices")
        ):
            return await self.rate_limits.async_call(
                resource, request, authenticated=self.api.is_authenticated
            )

        await self._prepare_authentication()
        previous = self._saved_tokens()
        try:
            result = await self._request(resource, request)
            # Some SDK methods (including smart_battery_sessions) return
            # None after swallowing an implicit refresh rejection.
            if self.api.is_authenticated:
                return result
        except (AuthException, AuthRequiredException) as error:
            # The invoice coordinator translates provider errors itself, to
            # preserve the last successful snapshot on refresh failure.
            if resource == "invoices" or (
                resource == "me"
                and isinstance(error, AuthException)
                and not isinstance(error, RefreshTokenInvalidException)
            ):
                raise
            login = isinstance(error, RefreshTokenInvalidException)
        else:
            login = True

        await self._try_renew_token(previous, login=login)
        if resource not in _RETRYABLE_READS:
            raise UpdateFailed("Authentication restored. Retry the operation.")
        try:
            return await self._request(resource, request)
        except (AuthException, AuthRequiredException):
            raise self.rate_limits.defer_authentication() from None

    async def _prepare_authentication(self) -> None:
        """Serialize SDK expiry checks before entering concurrent resource methods."""
        async with self._auth_lock:
            self.rate_limits.check_authentication_backoff()
            if not self.api.is_authenticated:
                self.rate_limits.check_authentication_recovery()
                await self._async_reauthenticate()
                return
            # Use the SDK's own expiry margin and implicit renewal. Holding
            # the lock only for preflight lets independent reads run in parallel.
            try:
                valid = await self._request(
                    "renew_token", self.api.validate_authentication
                )
            except RateLimitException as err:
                self.rate_limits.defer_unhinted_authentication(err)
                raise
            except (FrankEnergieException, ClientError, TimeoutError):
                raise self.rate_limits.defer_authentication() from None
            if valid:
                return
            if self.api.is_authenticated:
                # A malformed or ambiguous response leaves the old pair intact.
                raise self.rate_limits.defer_authentication()
            self.rate_limits.check_authentication_recovery()
            await self._async_reauthenticate()

    async def _try_renew_token(
        self, previous: _TokenPair | None = None, *, login: bool = False
    ) -> None:
        """Recheck the failed generation under the lock before changing credentials."""
        if previous is None:
            previous = self._saved_tokens()
        async with self._auth_lock:
            if self._saved_tokens() != previous:
                # A sibling rotated the pair or the entry was reconfigured.
                return
            self.rate_limits.check_authentication_recovery()
            if login or not self.api.is_authenticated:
                await self._async_reauthenticate()
                return
            try:
                auth = await self.rate_limits.async_call(
                    "renew_token", self.api.renew_token
                )
            except RateLimitException as err:
                self.rate_limits.defer_unhinted_authentication(err)
                raise
            except (AuthException, AuthRequiredException):
                await self._async_reauthenticate()
            except (FrankEnergieException, ClientError, TimeoutError):
                raise self.rate_limits.defer_authentication() from None
            else:
                if auth is None:
                    await self._async_reauthenticate()
                    return
                self._finish_authentication(previous, auth)

    def _finish_authentication(
        self, previous: _TokenPair, auth: Authentication | None
    ) -> None:
        """Persist successful explicit renewal and silent login identically."""
        if auth is None or not auth.authToken or not auth.refreshToken:
            raise self.rate_limits.defer_authentication()
        self._save_tokens(previous, (auth.authToken, auth.refreshToken))

    async def _async_reauthenticate(self) -> None:
        """Do not retry credentials already rejected for this entry revision."""
        revision = self.config_entry.modified_at
        if self.rate_limits.reauth_required_at == revision:
            raise ConfigEntryAuthFailed(_AUTH_EXPIRED) from None
        if not self.api.is_authenticated:
            self.rate_limits.login_required_at = revision
        try:
            await self._login_with_saved_credentials()
        except ConfigEntryAuthFailed:
            self.rate_limits.reauth_required_at = revision
            raise

    async def _login_with_saved_credentials(self) -> None:
        """Use the stored credentials once, treating ambiguous responses as temporary."""
        entry = self.config_entry
        username = entry.options.get(CONF_USERNAME) or entry.data.get(CONF_USERNAME)
        password = entry.options.get(CONF_PASSWORD) or entry.data.get(CONF_PASSWORD)
        if (
            not isinstance(username, str)
            or not username
            or not isinstance(password, str)
        ):
            raise ConfigEntryAuthFailed(_AUTH_EXPIRED) from None
        previous = self._saved_tokens()
        try:
            decrypted = decrypt_password(self.hass, password)
            if not decrypted:
                raise ConfigEntryAuthFailed(_AUTH_EXPIRED) from None
            auth = await self.rate_limits.async_call(
                "login",
                lambda: self.api.login(username, decrypted),
                authenticated=False,
            )
        except RateLimitException as err:
            self.rate_limits.defer_unhinted_authentication(err)
            raise
        except ConfigEntryAuthFailed:
            raise
        except (AuthException, AuthRequiredException) as err:
            if _login_rejected(err):
                raise ConfigEntryAuthFailed(_AUTH_EXPIRED) from None
            raise self.rate_limits.defer_authentication() from None
        except Exception as err:
            # Never include the provider response or decrypted credentials.
            self.logger.debug("Silent login unavailable (%s)", type(err).__name__)
            raise self.rate_limits.defer_authentication() from None
        self._finish_authentication(previous, auth)
