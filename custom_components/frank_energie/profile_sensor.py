"""Expose optional physical usage profiles on the selected site's Insight device."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from homeassistant.components.sensor import SensorEntity, SensorEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from python_frank_energie.models import DeliverySite, PeriodUsageAndCosts

from .const import DATA_DELIVERY_SITE, DATA_USAGE, SERVICE_NAME_USAGE
from .consumption_profile import CATEGORIES, next_month, valid_amount, volume_unit
from .helpers import service_device_info
from .usage_history import UsageHistoryCoordinator

if TYPE_CHECKING:
    from . import FrankEnergieEntryData


@dataclass(frozen=True, kw_only=True)
class _ProfileDescription(SensorEntityDescription):
    """Distinguish the physical stream from its forecast metric."""

    kind: str
    metric: str


PROFILE_SENSORS = tuple(
    _ProfileDescription(
        key=f"usage_profile_{kind}_{metric}",
        translation_key=f"usage_profile_{kind}_{metric}",
        kind=kind,
        metric=metric,
        suggested_display_precision=2 if metric == "weight" else 3,
        entity_registry_enabled_default=False,
    )
    for kind in CATEGORIES
    for metric in ("weight", "annual", "current_month", "remaining")
)


class _ProfileSensor(CoordinatorEntity[UsageHistoryCoordinator], SensorEntity):
    """Represent a snapshot, never a cumulative Energy Dashboard meter."""

    _attr_has_entity_name = True
    entity_description: _ProfileDescription

    def __init__(
        self,
        coordinator: UsageHistoryCoordinator,
        entry_id: str,
        description: _ProfileDescription,
    ) -> None:
        """Attach stable entry-scoped identities and an enabled-stream context."""
        super().__init__(coordinator, context=description.kind)
        self.entity_description = description
        self._attr_unique_id = f"{entry_id}_{description.key}"
        self._attr_device_info = service_device_info(entry_id, SERVICE_NAME_USAGE)

    async def async_added_to_hass(self) -> None:
        """Start the shared backfill only after Home Assistant enables a sensor."""
        await super().async_added_to_hass()
        self.coordinator.async_start()

    @property
    def available(self) -> bool:
        """Treat a real zero as available, but never invent a missing forecast."""
        return super().available and self.native_value is not None

    @property
    def native_unit_of_measurement(self) -> str | None:
        """Preserve the provider's physical unit for each distinct profile."""
        if self.entity_description.metric == "weight":
            return PERCENTAGE
        status = self.coordinator.data.get(self.entity_description.kind)
        return status.profile.unit if status else None

    @property
    def native_value(self) -> float | None:
        """Expose the current month's share or the unrounded volume projection."""
        status = self.coordinator.data.get(self.entity_description.kind)
        if not status:
            return None
        profile = status.profile
        metric = self.entity_description.metric
        if metric == "weight":
            return profile.weights[profile.period.month - 1] * 100
        return getattr(profile.forecast, metric, None)

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Show the reference profile and distinguish its cutoff from refresh time."""
        status = self.coordinator.data.get(self.entity_description.kind)
        if not status:
            return {}
        profile = status.profile
        attributes: dict[str, object] = {
            "last_verified": status.last_verified.isoformat(),
            "stale": status.stale,
        }
        if self.entity_description.metric in {"weight", "current_month"}:
            attributes.update(
                reference_years=list(profile.years[-20:]),
                first_year=profile.years[0],
                year_count=len(profile.years),
                excluded_years=profile.excluded_years,
                monthly_weights={
                    f"{index:02}": value * 100
                    for index, value in enumerate(profile.weights, 1)
                },
            )
        if self.entity_description.metric != "weight" and (
            forecast := profile.forecast
        ):
            attributes.update(
                through=forecast.through.isoformat(),
                ytd_complete=next_month(forecast.through) == profile.period,
                actual=forecast.actual,
                covered_weight=forecast.covered_weight * 100,
            )
        return attributes


def _has_export(usage: object) -> bool:
    """Require a positive measured value before registering feed-in forecasts."""
    if not isinstance(usage, PeriodUsageAndCosts) or usage.feed_in is None:
        return False
    amount = usage.feed_in.usage_total
    return (
        valid_amount(amount)
        and amount > 0
        and volume_unit("feed_in", usage.feed_in.unit) is not None
    )


async def async_setup_usage_profile_sensors(
    hass: HomeAssistant,
    entry: ConfigEntry[FrankEnergieEntryData],
    async_add_entities: AddEntitiesCallback,
    contracts: set[str] | None,
) -> None:
    """Register contracted streams and discover feed-in from measured export."""
    owner = entry.runtime_data
    site = owner.settings_coordinator.data.get(DATA_DELIVERY_SITE)
    if (
        not contracts
        or not isinstance(site, DeliverySite)
        or not site.reference
        or site.reference != entry.data.get("site_reference")
    ):
        return
    statistics = owner.statistics_coordinator
    coordinator = UsageHistoryCoordinator(hass, entry, site.reference)
    export_seen = (
        "ELECTRICITY" in contracts and await coordinator.async_restore_export()
    )
    registered: set[str] = set()

    @callback
    def add_stream(kind: str) -> None:
        """Register all four optional metrics for a verified stream once."""
        registered.add(kind)
        async_add_entities(
            _ProfileSensor(coordinator, entry.entry_id, description)
            for description in PROFILE_SENSORS
            if description.kind == kind
        )

    @callback
    def discover_feed_in() -> None:
        """Allow a later positive reading to establish site-specific capability."""
        if "feed_in" in registered or not coordinator.site_active:
            return
        if export_seen or _has_export(statistics.data.get(DATA_USAGE)):
            coordinator.async_note_export()
            add_stream("feed_in")

    if not coordinator.site_active:
        return
    if "GAS" in contracts:
        add_stream("gas")
    if "ELECTRICITY" in contracts:
        add_stream("electricity")
        discover_feed_in()
        if "feed_in" not in registered:
            entry.async_on_unload(statistics.async_add_listener(discover_feed_in))
