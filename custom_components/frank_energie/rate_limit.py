"""Keep server-requested cooldowns scoped to an entry and API resource."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from random import uniform
from time import monotonic

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
from python_frank_energie import FrankEnergie
from python_frank_energie.exceptions import FrankEnergieException, RateLimitException

from .const import DOMAIN

_RATE_LIMIT_STATES = "rate_limit_states"


@dataclass(frozen=True, slots=True)
class _Cooldown:
    """A server-requested deadline with its original operation name."""

    deadline: float
    operation_name: str


class AuthenticationUnavailable(UpdateFailed):
    """Report a temporary failure without invalidating the account."""


class RateLimitState:
    """Guard future calls without sleeping, replaying requests, or parsing headers."""

    def __init__(self) -> None:
        """Initialize resource cooldowns for one config entry or login flow."""
        self._cooldowns: dict[str, _Cooldown] = {}
        self.auth_lock = asyncio.Lock()
        # A setup retry creates a new SDK client. Remember the entry revision,
        # not its secrets, so that client won't retry a rejected refresh token.
        self.login_required_at: datetime | None = None
        self.reauth_required_at: datetime | None = None
        self._auth_retry_at = 0.0
        self._auth_delay = 30.0

    def check_authentication_backoff(self) -> None:
        """Gate authentication attempts without sleeping or blocking public data."""
        remaining = self._auth_retry_at - monotonic()
        if remaining > 0:
            raise AuthenticationUnavailable(
                "Authentication temporarily unavailable", retry_after=remaining
            )

    def _schedule_authentication_retry(self) -> float:
        """Back off transient auth failures with jitter, capped at fifteen minutes."""
        delay = uniform(self._auth_delay * 0.8, self._auth_delay)
        self._auth_retry_at = monotonic() + delay
        self._auth_delay = min(self._auth_delay * 2, 900.0)
        return delay

    def defer_unhinted_authentication(self, error: RateLimitException) -> None:
        """Keep sibling polls from immediately repeating an unhinted auth throttle."""
        if error.retry_after is None:
            self._schedule_authentication_retry()

    def defer_authentication(self) -> AuthenticationUnavailable:
        """Return the shared retry deadline as a temporary coordinator failure."""
        delay = self._schedule_authentication_retry()
        return AuthenticationUnavailable(
            "Authentication temporarily unavailable", retry_after=delay
        )

    def authentication_succeeded(self) -> None:
        """Reset the shared failure counter after recovery."""
        self._auth_retry_at = 0.0
        self._auth_delay = 30.0
        self.login_required_at = None
        self.reauth_required_at = None

    def _check(self, resource: str) -> None:
        """Reject a call while the provider's deadline is still in the future."""
        if (cooldown := self._cooldowns.get(resource)) is None:
            return
        remaining = cooldown.deadline - monotonic()
        if remaining > 0:
            raise RateLimitException(cooldown.operation_name, retry_after=remaining)
        del self._cooldowns[resource]

    def check_authentication_recovery(self) -> None:
        """Respect login cooldowns only when recovering failed credentials.

        Regular API polling with an existing valid token remains unaffected
        by a separate login throttle.
        """
        self.check_authentication_backoff()
        self._check("login")

    def _remember(self, resource: str, error: RateLimitException) -> None:
        """Retain the longest provider deadline for this resource or shared renewal."""
        if error.retry_after is None:
            return
        key = (
            "renew_token"
            if error.operation_name == FrankEnergie.RENEW_TOKEN_OPERATIONNAME
            else resource
        )
        deadline = monotonic() + error.retry_after
        previous = self._cooldowns.get(key)
        if previous is None or deadline > previous.deadline:
            self._cooldowns[key] = _Cooldown(deadline, error.operation_name)

    async def async_call[T](
        self,
        resource: str | None,
        request: Callable[[], Awaitable[T]],
        *,
        authenticated: bool = True,
    ) -> T:
        """Call a resource unless it or shared authentication is cooling down.

        Resource names are public client method names, not inferred GraphQL
        paths. Pass None for resources such as HVAC with their own cooldown.
        A renewal error may escape from any authenticated client call.
        """
        if resource is not None:
            self._check(resource)
        if authenticated:
            self._check("renew_token")
        try:
            return await request()
        except RateLimitException as err:
            if (
                resource is not None
                or err.operation_name == FrankEnergie.RENEW_TOKEN_OPERATIONNAME
            ):
                self._remember(resource or "renew_token", err)
            raise
        except FrankEnergieException as err:
            # The pinned SDK wraps period query errors with an explicit cause.
            cause = err.__cause__
            if resource != "period_usage_and_costs" or not isinstance(
                cause, RateLimitException
            ):
                raise
            self._remember(resource, cause)
            raise cause from None


@dataclass(kw_only=True)
class FrankEnergieSetupData:
    """Retain cooldowns across temporary setup failures and entry reloads."""

    rate_limits: RateLimitState = field(default_factory=RateLimitState)


def login_pending(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Check a previous setup attempt without publishing partial runtime data."""
    states = hass.data.get(DOMAIN, {}).get(_RATE_LIMIT_STATES, {})
    state = states.get(entry.entry_id)
    return (
        isinstance(state, RateLimitState)
        and state.login_required_at == entry.modified_at
    )


def get_rate_limit_state(
    hass: HomeAssistant,
    entry: ConfigEntry[FrankEnergieSetupData],
) -> RateLimitState:
    """Return the same cooldown state to every coordinator for this entry."""
    # Core deletes runtime_data on unload. Keep only cooldowns here so a reload
    # cannot bypass a provider deadline; coordinators still live in runtime_data.
    states: dict[str, RateLimitState] = hass.data.setdefault(DOMAIN, {}).setdefault(
        _RATE_LIMIT_STATES, {}
    )
    if not isinstance(getattr(entry, "runtime_data", None), FrankEnergieSetupData):
        state = states.get(entry.entry_id)
        if not isinstance(state, RateLimitState):
            state = RateLimitState()
        entry.runtime_data = FrankEnergieSetupData(rate_limits=state)
    states[entry.entry_id] = entry.runtime_data.rate_limits
    return entry.runtime_data.rate_limits


def remove_rate_limit_state(hass: HomeAssistant, entry_id: str) -> None:
    """Forget cooldowns when their config entry is permanently removed."""
    states = hass.data.get(DOMAIN, {}).get(_RATE_LIMIT_STATES, {})
    states.pop(entry_id, None)


def rate_limit_update_failed(
    err: RateLimitException, update_interval: timedelta | None
) -> UpdateFailed:
    """Schedule recovery no earlier than the server delay or normal polling.

    An absent hint leaves Home Assistant's normal schedule intact. In
    particular, Retry-After: 0 must not create a tight automatic retry loop.
    """
    retry_after = err.retry_after
    if retry_after is not None and update_interval is not None:
        retry_after = max(retry_after, update_interval.total_seconds())
    return UpdateFailed(str(err), retry_after=retry_after)
