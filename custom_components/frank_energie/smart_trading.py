"""Represent one settings refresh of the selected site's Smart Trading status."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, Self, runtime_checkable


@runtime_checkable
class TradingStatus(Protocol):
    """Fields of the SDK's UserSmartTradingStatus, absent in SDK 2026.12.16."""

    has_accepted_terms: bool
    is_activated: bool
    is_app_onboarding_available: bool
    is_available_in_country: bool
    is_available_on_site: bool
    user_created_at: datetime | None


@dataclass(frozen=True, slots=True)
class SiteTrading:
    """Keep the SDK result and its scope, including a successful null response."""

    site_reference: str | None = field(repr=False)
    status: TradingStatus | None = field(default=None, repr=False)
    fetched: bool = False

    @classmethod
    def from_result(cls, site_reference: str, result: object) -> Self:
        """Accept only a complete typed status or an explicit null root."""
        if result is None:
            return cls(site_reference, fetched=True)
        if not isinstance(result, TradingStatus):
            return cls(site_reference)
        flags = (
            result.is_activated,
            result.is_available_in_country,
            result.is_available_on_site,
            result.is_app_onboarding_available,
            result.has_accepted_terms,
        )
        if not all(isinstance(flag, bool) for flag in flags):
            return cls(site_reference)
        created = result.user_created_at
        if created is not None and (
            not isinstance(created, datetime) or created.utcoffset() is None
        ):
            return cls(site_reference)
        return cls(site_reference, result, fetched=True)

    @property
    def activated(self) -> bool | None:
        """Keep missing enrollment distinct from a confirmed inactive service."""
        return self.status.is_activated if self.status is not None else None
