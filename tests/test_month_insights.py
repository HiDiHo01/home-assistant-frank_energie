"""Test MonthInsights Costs sensors and month-specific data isolation."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import CURRENCY_EURO, UnitOfEnergy, UnitOfVolume
from python_frank_energie.exceptions import RateLimitException
from python_frank_energie.models import MonthInsights

from custom_components.frank_energie import const
from custom_components.frank_energie import coordinator as coordinator_module
from custom_components.frank_energie.coordinator import (
    FrankEnergieCoordinator,
    FrankEnergieStatisticsCoordinator,
)
from custom_components.frank_energie.rate_limit import RateLimitState
from custom_components.frank_energie.sensor import (
    FrankEnergieEntityDescription,
    FrankEnergieSensor,
    SENSOR_TYPES,
    _sensor_energy_contract,
)


FIELDS = (
    ("expected_costs", "component"),
    ("actual_usage", "actualUsage"),
    ("actual_average_unit_price", "actualAverageUnitPrice"),
    ("actual_costs", "actualCosts"),
    ("expected_usage", "expectedUsage"),
    ("expected_average_unit_price", "expectedAverageUnitPrice"),
    ("expected_costs_comparison", "expectedCosts"),
)
MISSING = object()


def _insights(
    *,
    period: str = "2026-11",
    gas_excluded: bool = False,
    gas_unit: str = "m3",
    electricity_unit: str = "kWh",
    feed_in_unit: str | None = "KWH",
) -> MonthInsights:
    """Parse a sanitized GraphQL response with deliberately distinct amounts."""
    result = MonthInsights.from_dict(
        {
            "data": {
                "monthInsights": {
                    "_id": f"synthetic|{period}",
                    "lastMeterReadingDate": f"{period}-13",
                    "gasExcluded": gas_excluded,
                    "expectedCostsGas": 71.5,
                    "expectedCostsElectricity": 52.5,
                    "expectedCostsFixed": 12.75,
                    "expectedCostsFeedIn": -8.25,
                    "feedInDifference": {
                        "actualUsage": -20.0,
                        "actualAverageUnitPrice": 0.15,
                        "actualCosts": -3.0,
                        "expectedUsage": -22.0,
                        "expectedAverageUnitPrice": 0.1,
                        "expectedCosts": -2.2,
                        "unit": feed_in_unit,
                    },
                    "gasDifference": {
                        "actualUsage": 4.0,
                        "actualAverageUnitPrice": 1.5,
                        "actualCosts": 6.0,
                        "expectedUsage": 8.0,
                        "expectedAverageUnitPrice": 2.5,
                        "expectedCosts": 20.0,
                        "unit": gas_unit,
                    },
                    "electricityDifference": {
                        "actualUsage": 14.0,
                        "actualAverageUnitPrice": 0.25,
                        "actualCosts": 3.5,
                        "expectedUsage": 18.0,
                        "expectedAverageUnitPrice": 0.35,
                        "expectedCosts": 6.3,
                        "unit": electricity_unit,
                    },
                }
            }
        }
    )
    assert result is not None
    return result


def _description(commodity: str, metric: str) -> FrankEnergieEntityDescription:
    """Return an independently keyed monthly finance description."""
    return next(
        item
        for item in SENSOR_TYPES
        if item.key == f"month_insights_{commodity}_{metric}"
    )


@pytest.mark.parametrize("commodity", ("electricity", "gas"))
@pytest.mark.parametrize("metric,field", FIELDS)
def test_all_fourteen_cost_fields(commodity: str, metric: str, field: str) -> None:
    """Each sensor must map its exact MonthInsights or Difference source field."""
    insights = _insights()
    description = _description(commodity, metric)
    expected = (
        getattr(
            insights,
            "expectedCostsGas" if commodity == "gas" else "expectedCostsElectricity",
        )
        if field == "component"
        else getattr(getattr(insights, f"{commodity}Difference"), field)
    )
    data = {const.DATA_MONTH_INSIGHTS: insights}
    assert description.value_fn(data) == pytest.approx(expected)
    assert description.service_name == const.SERVICE_NAME_COSTS
    assert description.requires_known_contract
    assert description.authenticated
    assert _sensor_energy_contract(description) == commodity.upper()
    assert description.translation_key == description.key


def test_registration_has_unique_scoped_descriptions() -> None:
    """Keep the seven gas, fourteen electricity and single shared sensors distinct."""
    keys = [item.key for item in SENSOR_TYPES]
    assert len(keys) == len(set(keys))
    entries = [item for item in SENSOR_TYPES if item.requires_known_contract]
    assert len(entries) == 22
    assert sum(item.is_gas for item in entries) == 7
    assert sum(item.is_electricity for item in entries) == 14
    assert _sensor_energy_contract(_description("fixed", "expected_costs")) is None


@pytest.mark.parametrize(
    ("metric", "amount", "unit"),
    [
        ("expected_costs", -8.25, "€"),
        ("actual_usage", -20.0, "kWh"),
        ("actual_average_unit_price", 0.15, "€/kWh"),
        ("actual_costs", -3.0, "€"),
        ("expected_usage", -22.0, "kWh"),
        ("expected_average_unit_price", 0.1, "€/kWh"),
        ("expected_costs_comparison", -2.2, "€"),
    ],
)
def test_export_preserves_provider_fields(
    metric: str, amount: float, unit: str, freezer: FrozenDateTimeFactory
) -> None:
    """Do not borrow import units, infer a sign or combine both expected amounts."""
    freezer.move_to("2026-11-14T01:00:00Z")
    description = _description("feed_in", metric)
    assert _sensor_energy_contract(description) == "ELECTRICITY"
    assert not description.is_feed_in
    assert description.state_class is None
    coordinator = MagicMock()
    coordinator.data = {
        const.DATA_MONTH_INSIGHTS: _insights(electricity_unit="m3"),
        const.DATA_MONTH_INSIGHTS_PERIOD: "2026-11",
        const.DATA_MONTH_INSIGHTS_FETCHED_AT: datetime(2026, 11, 14, tzinfo=UTC),
    }
    sensor = FrankEnergieSensor(coordinator, description, MagicMock())
    assert sensor.native_value == pytest.approx(amount)
    assert sensor.native_unit_of_measurement == unit
    assert sensor.extra_state_attributes == {
        "period": "2026-11",
        "source_updated_at": "2026-11-14T00:00:00+00:00",
        "last_meter_reading_date": "2026-11-13T00:00:00+00:00",
        "is_retained": False,
    }


@pytest.mark.parametrize("unit", [None, "", "m³", "Wh"])
def test_export_missing_or_invalid_unit_isolated(unit: str | None) -> None:
    """Keep signed amounts and valid import data when the export unit is unusable."""
    data = {const.DATA_MONTH_INSIGHTS: _insights(feed_in_unit=unit)}
    for metric in (
        "actual_usage",
        "expected_usage",
        "actual_average_unit_price",
        "expected_average_unit_price",
    ):
        assert _description("feed_in", metric).value_fn(data) is None
    assert _description("feed_in", "actual_costs").value_fn(data) == -3.0
    assert _description("electricity", "actual_usage").value_fn(data) == 14.0


def test_missing_export_comparison_preserves_month_components() -> None:
    """Reproduce the second redacted response shape from SDK issue 266."""
    insights = MonthInsights.from_dict(
        {
            "data": {
                "monthInsights": {
                    "_id": "synthetic|2026-11",
                    "expectedCostsFixed": 12.75,
                    "expectedCostsFeedIn": 0,
                    "lastMeterReadingDate": "2026-11-13",
                    "feedInDifference": None,
                }
            }
        }
    )
    data = {const.DATA_MONTH_INSIGHTS: insights}
    assert _description("fixed", "expected_costs").value_fn(data) == 12.75
    assert _description("feed_in", "expected_costs").value_fn(data) == 0
    for metric, _field in FIELDS[1:]:
        assert _description("feed_in", metric).value_fn(data) is None


def test_partial_month_insights_preserve_independent_zero_values() -> None:
    """Accept an explicit zero for each available field without inventing the rest."""
    insights = MonthInsights.from_dict(
        {
            "data": {
                "monthInsights": {
                    "_id": "synthetic|2026-11",
                    "expectedCostsFixed": 0,
                    "feedInDifference": {
                        "unit": "kWh",
                        "actualUsage": 0,
                        "actualCosts": 0,
                    },
                }
            }
        }
    )
    data = {const.DATA_MONTH_INSIGHTS: insights}
    assert _description("fixed", "expected_costs").value_fn(data) == 0
    assert _description("feed_in", "actual_usage").value_fn(data) == 0
    assert _description("feed_in", "actual_costs").value_fn(data) == 0
    assert _description("feed_in", "expected_costs").value_fn(data) is None
    assert _description("feed_in", "expected_costs_comparison").value_fn(data) is None


@pytest.mark.parametrize("commodity", ("electricity", "gas", "feed_in"))
@pytest.mark.parametrize("metric,field", FIELDS)
def test_missing_insights_is_unknown(commodity: str, metric: str, field: str) -> None:
    """Absent MonthInsights cannot be turned into a valid numeric value."""
    assert (
        _description(commodity, metric).value_fn({const.DATA_MONTH_INSIGHTS: None})
        is None
    )


@pytest.mark.parametrize("commodity", ("electricity", "gas"))
def test_current_sdk_missing_numeric_fields_are_not_fabricated(commodity: str) -> None:
    """Absent numeric fields stay unavailable after the nullable SDK upgrade."""
    insights = MonthInsights.from_dict(
        {
            "data": {
                "monthInsights": {
                    "_id": "synthetic|2026-11",
                    "lastMeterReadingDate": "2026-11-13T00:00:00+00:00",
                    f"{commodity}Difference": {
                        "unit": "m3" if commodity == "gas" else "kWh"
                    },
                }
            }
        }
    )
    assert insights is not None
    for metric, _field in FIELDS:
        assert (
            _description(commodity, metric).value_fn(
                {const.DATA_MONTH_INSIGHTS: insights}
            )
            is None
        )


@pytest.mark.parametrize(
    ("value", "expected"),
    ((3.75, 3.75), (0.0, 0.0), (None, None), (MISSING, None)),
)
def test_month_insights_parser_preserves_present_zero_and_missing_values(
    value: object, expected: float | None
) -> None:
    """Map raw API amounts through the SDK without conflating absent and zero."""
    payload: dict[str, object] = {
        "_id": "synthetic|2026-11",
        "electricityDifference": {"unit": "kWh"},
    }
    difference = payload["electricityDifference"]
    assert isinstance(difference, dict)
    if value is not MISSING:
        payload["expectedCostsElectricity"] = value
        difference["actualCosts"] = value

    insights = MonthInsights.from_dict({"data": {"monthInsights": payload}})

    assert insights is not None
    assert insights.expectedCostsElectricity == expected
    assert insights.electricityDifference is not None
    assert insights.electricityDifference.actualCosts == expected
    assert (
        _description("electricity", "expected_costs").value_fn(
            {const.DATA_MONTH_INSIGHTS: insights}
        )
        == expected
    )
    assert (
        _description("electricity", "actual_costs").value_fn(
            {const.DATA_MONTH_INSIGHTS: insights}
        )
        == expected
    )


@pytest.mark.parametrize("commodity", ("electricity", "gas", "feed_in"))
@pytest.mark.parametrize(
    ("value", "expected"),
    (
        (0.0, 0.0),
        (-0.0, -0.0),
        (0.001, 0.001),
        (-1.25, -1.25),
        (float("inf"), None),
        (float("nan"), None),
    ),
)
def test_month_insights_only_reports_finite_values(
    commodity: str, value: float, expected: float | None
) -> None:
    """Retain finite zero and negative amounts while rejecting non-finite values."""
    difference = SimpleNamespace(actualCosts=value)
    insights = SimpleNamespace(
        gasExcluded=False,
        electricityDifference=difference,
        gasDifference=difference,
        feedInDifference=difference,
    )
    result = _description(commodity, "actual_costs").value_fn(
        {const.DATA_MONTH_INSIGHTS: insights}
    )
    if expected is None:
        assert result is None
    else:
        assert result == pytest.approx(expected)


@pytest.mark.parametrize("metric,field", FIELDS)
def test_gas_excluded_is_not_reported(metric: str, field: str) -> None:
    """Gas-excluded statements must not claim real gas usage or costs."""
    assert (
        _description("gas", metric).value_fn(
            {const.DATA_MONTH_INSIGHTS: _insights(gas_excluded=True)}
        )
        is None
    )


@pytest.mark.parametrize("unit", ("", "unexpected", "m3"))
def test_invalid_electricity_unit_blocks_usage_and_prices(unit: str) -> None:
    """Never manufacture a kWh conversion from missing or gas volume units."""
    data = {const.DATA_MONTH_INSIGHTS: _insights(electricity_unit=unit)}
    assert _description("electricity", "actual_usage").value_fn(data) is None
    assert (
        _description("electricity", "expected_average_unit_price").value_fn(data)
        is None
    )
    coordinator = MagicMock()
    coordinator.data = data
    entry = MagicMock()
    entry.unique_id = "synthetic"
    entry.entry_id = "synthetic"
    for metric in ("actual_usage", "expected_average_unit_price"):
        sensor = FrankEnergieSensor(
            coordinator, _description("electricity", metric), entry
        )
        assert sensor.native_unit_of_measurement is None


@pytest.mark.parametrize(
    "commodity,unit,expected",
    [
        ("electricity", "kWh", UnitOfEnergy.KILO_WATT_HOUR),
        ("gas", "m3", UnitOfVolume.CUBIC_METERS),
        ("gas", "kWh", UnitOfEnergy.KILO_WATT_HOUR),
    ],
)
def test_dynamic_units(commodity: str, unit: str, expected: str) -> None:
    """Use the provider's known unit instead of assuming every gas site is m³."""
    insights = _insights(
        gas_unit=unit if commodity == "gas" else "m3",
        electricity_unit=unit if commodity == "electricity" else "kWh",
    )
    coordinator = MagicMock()
    coordinator.data = {const.DATA_MONTH_INSIGHTS: insights}
    entry = MagicMock()
    entry.unique_id = "synthetic"
    entry.entry_id = "synthetic"
    for metric, expected_unit in (
        ("actual_usage", expected),
        ("expected_average_unit_price", f"{CURRENCY_EURO}/{expected}"),
    ):
        sensor = FrankEnergieSensor(coordinator, _description(commodity, metric), entry)
        assert sensor.native_unit_of_measurement == expected_unit


def test_month_attributes_do_not_leak_source_identifier(
    freezer: FrozenDateTimeFactory,
) -> None:
    """Date-only estimates may still have period and original retrieval time."""
    freezer.move_to("2026-11-14T01:00:00Z")
    desc = _description("gas", "expected_costs")
    data = {
        const.DATA_MONTH_INSIGHTS: SimpleNamespace(lastMeterReadingDate=None),
        const.DATA_MONTH_INSIGHTS_PERIOD: "2026-11",
        const.DATA_MONTH_INSIGHTS_FETCHED_AT: datetime(2026, 11, 14, tzinfo=UTC),
    }
    assert desc.attr_fn(data) == {
        "is_retained": False,
        "period": "2026-11",
        "source_updated_at": "2026-11-14T00:00:00+00:00",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "segments,calls",
    [
        ({"GAS"}, 1),
        ({"ELECTRICITY"}, 1),
        ({"GAS", "ELECTRICITY"}, 1),
        (set(), 0),
        (None, 0),
    ],
)
async def test_only_known_authenticated_segments_are_queried(
    segments: set[str] | None, calls: int
) -> None:
    """Fetch once for each known-contract site, never for an unknown site."""
    coordinator = MagicMock()
    coordinator.api.is_authenticated = True
    coordinator.site_reference = "synthetic"
    coordinator.settings_coordinator.data = {
        const.DATA_DELIVERY_SITE: SimpleNamespace(segments=segments)
        if segments is not None
        else None,
    }
    coordinator.async_api_call = AsyncMock(return_value=_insights())
    result = await FrankEnergieStatisticsCoordinator._fetch_month_insights(
        coordinator, "2026-11"
    )
    assert (result is not None) is bool(calls)
    assert coordinator.async_api_call.await_count == calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source_id",
    [
        "synthetic|2026-10",
        "synthetic|2027-01",
        "synthetic",
        "|2026-11",
        "synthetic|2026-11junk",
    ],
)
async def test_period_mismatch_is_rejected(source_id: str) -> None:
    """Reject stale month and year rollover payloads from the SDK."""
    coordinator = MagicMock()
    coordinator.api.is_authenticated = True
    coordinator.site_reference = "synthetic"
    coordinator.settings_coordinator.data = {
        const.DATA_DELIVERY_SITE: SimpleNamespace(segments={"GAS"})
    }
    value = _insights()
    value._id = source_id
    coordinator.async_api_call = AsyncMock(return_value=value)
    assert (
        await FrankEnergieStatisticsCoordinator._fetch_month_insights(
            coordinator, "2026-11"
        )
        is None
    )


@pytest.mark.asyncio
async def test_missing_settings_do_not_fetch_month_insights() -> None:
    """Optional insights must not fail when settings are not ready yet."""
    coordinator = MagicMock()
    coordinator.api.is_authenticated = True
    coordinator.site_reference = "synthetic"
    coordinator.settings_coordinator.data = None
    coordinator.async_api_call = AsyncMock()

    result = await FrankEnergieStatisticsCoordinator._fetch_month_insights(
        coordinator, "2026-11"
    )

    assert result is None
    coordinator.async_api_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_month_insights_timeout_is_optional() -> None:
    """A timed-out insights request must not invalidate normal statistics."""
    coordinator = MagicMock()
    coordinator.api.is_authenticated = True
    coordinator.site_reference = "synthetic"
    coordinator.settings_coordinator.data = {
        const.DATA_DELIVERY_SITE: SimpleNamespace(segments={"ELECTRICITY"})
    }
    coordinator.async_api_call = AsyncMock(side_effect=TimeoutError)

    result = await FrankEnergieStatisticsCoordinator._fetch_month_insights(
        coordinator, "2026-11"
    )

    assert result is None
    coordinator.async_api_call.assert_awaited_once()


@pytest.mark.asyncio
async def test_month_insights_rate_limit_sets_cooldown() -> None:
    """Record the published SDK's MonthInsights throttle in its cooldown."""
    coordinator = MagicMock()
    coordinator.api.is_authenticated = True
    coordinator.api.month_insights = AsyncMock(
        side_effect=RateLimitException("MonthInsights", retry_after=60)
    )
    coordinator.site_reference = "synthetic"
    coordinator.settings_coordinator.data = {
        const.DATA_DELIVERY_SITE: SimpleNamespace(segments={"ELECTRICITY"})
    }
    coordinator.rate_limits = RateLimitState()
    coordinator.async_api_call = FrankEnergieCoordinator.async_api_call.__get__(
        coordinator
    )

    result = await FrankEnergieStatisticsCoordinator._fetch_month_insights(
        coordinator, "2026-11"
    )
    assert result is None

    assert (
        await FrankEnergieStatisticsCoordinator._fetch_month_insights(
            coordinator, "2026-11"
        )
        is None
    )
    coordinator.api.month_insights.assert_awaited_once_with("synthetic", "2026-11")


@pytest.mark.asyncio
async def test_absent_month_insights_does_not_hide_other_stats() -> None:
    """Keep existing usage and summary results during insights failure."""
    coordinator = MagicMock()
    coordinator._should_skip_api_calls.return_value = False
    coordinator.settings_coordinator.data = {}
    coordinator.site_reference = "synthetic"
    coordinator._month_summary_site_reference = None
    coordinator._month_insights_site_reference = None
    coordinator._month_insights_period = None
    coordinator._fetch_month_summary = AsyncMock(return_value=None)
    coordinator._async_fetch_and_record_usage = AsyncMock(return_value="usage_result")
    coordinator._async_fetch_optional_insight_usage = AsyncMock(return_value=None)
    coordinator._fetch_month_insights = AsyncMock(return_value=None)
    coordinator.data = {}
    coordinator._store_month_insights = (
        FrankEnergieStatisticsCoordinator._store_month_insights.__get__(coordinator)
    )
    coordinator._build_statistics_data = (
        FrankEnergieStatisticsCoordinator._build_statistics_data.__get__(coordinator)
    )
    result = await FrankEnergieStatisticsCoordinator._async_update_data(coordinator)
    assert result[const.DATA_MONTH_INSIGHTS] is None
    assert result[const.DATA_USAGE] == "usage_result"
    assert result[const.DATA_MONTH_SUMMARY] is None


@pytest.mark.parametrize(
    ("local_now", "expected_month", "previous_day"),
    (
        ("2026-11-01T00:30:00+01:00", "2026-11", "2026-10-31"),
        ("2027-01-01T00:30:00+01:00", "2027-01", "2026-12-31"),
    ),
)
async def test_month_insights_fetch_uses_current_local_month_at_year_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    local_now: str,
    expected_month: str,
    previous_day: str,
) -> None:
    """Fetch MonthInsights for the Amsterdam month across calendar rollovers."""
    frozen_now = datetime.fromisoformat(local_now)
    monkeypatch.setattr(
        coordinator_module,
        "datetime",
        SimpleNamespace(now=lambda timezone: frozen_now.astimezone(timezone)),
    )
    coordinator = MagicMock()
    coordinator._should_skip_api_calls.return_value = False
    coordinator.site_reference = "synthetic"
    coordinator.settings_coordinator = SimpleNamespace(data={})
    coordinator.config_entry = SimpleNamespace(options={})
    coordinator.insight_period = previous_day
    coordinator.data = {}
    coordinator._fetch_month_summary = AsyncMock(return_value=None)
    coordinator._async_fetch_and_record_usage = AsyncMock(return_value=None)
    coordinator._fetch_month_insights = AsyncMock(
        return_value=_insights(period=expected_month)
    )
    coordinator._store_month_insights = (
        FrankEnergieStatisticsCoordinator._store_month_insights.__get__(coordinator)
    )
    coordinator._build_statistics_data = (
        FrankEnergieStatisticsCoordinator._build_statistics_data.__get__(coordinator)
    )
    coordinator._async_update_data = (
        FrankEnergieStatisticsCoordinator._async_update_data.__get__(coordinator)
    )

    result = await coordinator._async_update_data()

    coordinator._fetch_month_insights.assert_awaited_once_with(expected_month)
    assert result[const.DATA_MONTH_INSIGHTS_PERIOD] == expected_month
    assert result[const.DATA_MONTH_INSIGHTS]._id == f"synthetic|{expected_month}"


def test_store_month_insights_saves_fresh_value_and_timestamp(
    freezer: FrozenDateTimeFactory,
) -> None:
    """Store a successful MonthInsights response with its cache metadata."""
    freezer.move_to("2026-11-14T01:00:00Z")
    coordinator = MagicMock()
    coordinator.site_reference = "synthetic"
    coordinator.data = {}
    coordinator._month_insights_site_reference = None
    coordinator._month_insights_period = None
    coordinator._store_month_insights = (
        FrankEnergieStatisticsCoordinator._store_month_insights.__get__(coordinator)
    )
    result = {}
    insights = _insights()

    coordinator._store_month_insights(result, insights, "2026-11", "synthetic")

    assert result[const.DATA_MONTH_INSIGHTS] is insights
    assert result[const.DATA_MONTH_INSIGHTS_PERIOD] == "2026-11"
    fetched_at = result[const.DATA_MONTH_INSIGHTS_FETCHED_AT]
    assert isinstance(fetched_at, datetime)
    assert fetched_at.tzinfo is UTC
    assert coordinator._month_insights_site_reference == "synthetic"
    assert coordinator._month_insights_period == "2026-11"


def test_store_month_insights_retains_same_site_month_and_original_timestamp(
    freezer: FrozenDateTimeFactory,
) -> None:
    """Keep cached insights and their original timestamp after an empty read."""
    freezer.move_to("2026-11-20T01:00:00Z")
    insights = _insights()
    fetched_at = datetime(2026, 11, 19, 12, tzinfo=UTC)
    coordinator = MagicMock()
    coordinator.site_reference = "synthetic"
    coordinator.data = {
        const.DATA_MONTH_INSIGHTS: insights,
        const.DATA_MONTH_INSIGHTS_FETCHED_AT: fetched_at,
    }
    coordinator._month_insights_site_reference = "synthetic"
    coordinator._month_insights_period = "2026-11"
    coordinator._store_month_insights = (
        FrankEnergieStatisticsCoordinator._store_month_insights.__get__(coordinator)
    )
    result = {}

    coordinator._store_month_insights(result, None, "2026-11", "synthetic")

    assert result[const.DATA_MONTH_INSIGHTS] is insights
    assert result[const.DATA_MONTH_INSIGHTS_PERIOD] == "2026-11"
    assert result[const.DATA_MONTH_INSIGHTS_FETCHED_AT] is fetched_at
    export = _description("feed_in", "expected_costs")
    assert export.value_fn(result) == -8.25
    assert export.attr_fn(result)["is_retained"] is True
    assert export.attr_fn(result)["source_updated_at"] == fetched_at.isoformat()


@pytest.mark.parametrize(
    ("selected_site_reference", "cached_site_reference", "cached_period"),
    (
        ("other-site", "synthetic", "2026-11"),
        ("synthetic", "other-site", "2026-11"),
        ("synthetic", "synthetic", "2026-10"),
    ),
)
def test_store_month_insights_rejects_changed_site_or_month(
    selected_site_reference: str,
    cached_site_reference: str,
    cached_period: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Do not reuse a cache entry after its site or month no longer matches."""
    freezer.move_to("2026-11-20T01:00:00Z")
    coordinator = MagicMock()
    coordinator.site_reference = "synthetic"
    coordinator.data = {const.DATA_MONTH_INSIGHTS: _insights()}
    coordinator._month_insights_site_reference = cached_site_reference
    coordinator._month_insights_period = cached_period
    coordinator._store_month_insights = (
        FrankEnergieStatisticsCoordinator._store_month_insights.__get__(coordinator)
    )
    result = {}

    coordinator._store_month_insights(result, None, "2026-11", selected_site_reference)

    assert const.DATA_MONTH_INSIGHTS not in result


@pytest.mark.parametrize("fresh", [True, False], ids=["delayed-response", "timeout"])
@pytest.mark.parametrize(
    ("before", "after", "period"),
    [
        ("2026-07-31T21:59:59Z", "2026-07-31T22:00:00Z", "2026-07"),
        ("2026-12-31T22:59:59Z", "2026-12-31T23:00:00Z", "2026-12"),
    ],
)
def test_month_ends_before_publication(
    freezer: FrozenDateTimeFactory, before: str, after: str, period: str, fresh: bool
) -> None:
    """Reject an expired request and its fallback even before the next timer tick."""
    freezer.move_to(before)
    coordinator = MagicMock()
    coordinator.site_reference = "synthetic"
    coordinator.data = {}
    insights = _insights(period=period)
    store = FrankEnergieStatisticsCoordinator._store_month_insights.__get__(coordinator)
    store(coordinator.data, insights, period, "synthetic")
    sensor = FrankEnergieSensor(
        coordinator, _description("feed_in", "actual_usage"), MagicMock()
    )
    assert sensor.native_value == -20.0
    freezer.move_to(after)
    result = coordinator_module._empty_data()
    store(result, insights if fresh else None, period, "synthetic")
    assert result[const.DATA_MONTH_INSIGHTS] is None
    assert result[const.DATA_MONTH_INSIGHTS_FETCHED_AT] is None
    assert result[const.DATA_MONTH_INSIGHTS_PERIOD] is None
    assert not result[const.DATA_MONTH_INSIGHTS_RETAINED]
    assert not sensor.available
    assert sensor.native_unit_of_measurement is None
    assert sensor.extra_state_attributes == {}
