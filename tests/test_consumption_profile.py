"""Verify physical month coverage, normalized shares and forecast cutoffs."""

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from math import fsum

import pytest
from python_frank_energie.models import EnergyCategory, PeriodUsageAndCosts, UsageItem

from custom_components.frank_energie.consumption_profile import (
    AMSTERDAM,
    Volume,
    next_month,
    usage_profile,
    verified_volumes,
    verified_year,
)


def _annual_history(
    year: int, january: float, rest: float
) -> dict[date, dict[str, Volume]]:
    """Construct a complete measured reference year in kWh."""
    return {
        date(year, month, 1): {
            "electricity": Volume("kWh", january if month == 1 else rest)
        }
        for month in range(1, 13)
    }


def test_normalized_shares_and_contiguous_forecast() -> None:
    """Give differently sized years equal weight and stop before a gap."""
    history = _annual_history(2023, 11, 9) | _annual_history(2024, 220, 80)
    history.update(_annual_history(2022, 0, 0))
    history.update(_annual_history(2025, 800, 1))
    del history[date(2025, 6, 1)]
    history[date(2026, 1, 1)] = {"electricity": Volume("kWh", 150)}
    history[date(2026, 3, 1)] = {"electricity": Volume("kWh", 999)}
    profile = usage_profile(history, "electricity", date(2026, 4, 17))
    assert profile is not None
    assert profile.years == (2023, 2024)
    assert profile.excluded_years == 2
    assert fsum(profile.weights) == pytest.approx(1)
    assert profile.weights[0] == pytest.approx(0.15)
    assert profile.weights[3] == pytest.approx((0.9 / 11 + 0.8 / 11) / 2)
    forecast = profile.forecast
    assert forecast is not None
    assert forecast.through == date(2026, 1, 31)
    assert forecast.covered_weight == pytest.approx(0.15)
    assert forecast.actual == 150
    assert forecast.annual == pytest.approx(1000)
    assert forecast.current_month == pytest.approx(1000 * profile.weights[3])
    assert forecast.remaining == pytest.approx(850)


def test_zero_volumes_are_real_but_zero_denominators_are_not_forecasts() -> None:
    """Distinguish no history, zero share, no completed month and zero usage."""
    empty = _annual_history(2025, 0, 0)
    assert usage_profile(empty, "electricity", date(2026, 2, 1)) is None
    history = _annual_history(2025, 0, 10) | _annual_history(2026, 0, 0)
    for month in (1, 2):
        profile = usage_profile(history, "electricity", date(2026, month, 5))
        assert profile is not None
        assert profile.weights[0] == 0
        assert profile.forecast is None
    profile = usage_profile(history, "electricity", date(2026, 3, 5))
    assert profile is not None
    assert profile.forecast is not None
    assert profile.forecast.annual == profile.forecast.remaining == 0
    assert profile.forecast.through == date(2026, 2, 28)


def test_units_and_streams_never_mix() -> None:
    """A change of gas unit cannot borrow an incompatible reference year."""
    history = _annual_history(2025, 11, 9)
    for values in history.values():
        values.update(gas=Volume("m³", 1), feed_in=Volume("kWh", 2))
    period = date(2026, 2, 1)
    history[date(2026, 1, 1)] = {"gas": Volume("kWh", 5), "feed_in": Volume("kWh", 3)}
    assert usage_profile(history, "gas", period) is None
    feed_in = usage_profile(history, "feed_in", period)
    assert feed_in is not None
    assert feed_in.forecast is not None
    assert feed_in.forecast.annual == pytest.approx(36)
    electricity = usage_profile(history, "electricity", period)
    assert electricity is not None
    assert electricity.forecast is None


def monthly_usage(month: date, amount: float = 1) -> PeriodUsageAndCosts:
    """Parse synthetic daily volumes through the real SDK, ignoring varying costs."""
    rows = [
        {
            "date": month.replace(day=day).isoformat(),
            "from": "00:00",
            "till": "24:00",
            "usage": amount,
            "costs": day * 0.02,
            "unit": "kWh",
        }
        for day in range(1, (next_month(month) - month).days + 1)
    ]
    data = {
        "_id": "opaque",
        "electricity": {"unit": "kWh", "items": rows, "usageTotal": amount * len(rows)},
    }
    usage = PeriodUsageAndCosts.from_dict({"data": {"periodUsageAndCosts": data}})
    assert usage is not None
    return usage


@pytest.mark.parametrize(("month", "hours"), [(2, 696), (3, 743), (10, 745), (12, 744)])
@pytest.mark.parametrize("minutes", [15, 60])
def test_local_month_on_the_utc_timeline(month: int, hours: int, minutes: int) -> None:
    """Handle both DST transitions, leap February and a new year at local midnight."""
    first = date(2024, month, 1)
    start = datetime.combine(first, time.min, AMSTERDAM).astimezone(UTC)
    step = timedelta(minutes=minutes)
    rows = [
        UsageItem(
            "",
            (start + step * i).isoformat(),
            (start + step * (i + 1)).isoformat(),
            1,
            -3,
            "m3",
        )
        for i in range(hours * 60 // minutes)
    ]
    usage = monthly_usage(first)
    usage.gas = EnergyCategory(None, None, "m³", [*reversed(rows), rows[0]])
    assert verified_volumes(usage, first) == {
        "electricity": Volume("kWh", (next_month(first) - first).days),
        "gas": Volume("m³", len(rows)),
    }
    usage.gas.items.append(replace(rows[0], usage=2))
    assert "gas" not in verified_volumes(usage, first)


@pytest.mark.parametrize("invalid", [None, "1", True, -0.5, float("nan"), float("inf")])
def test_bad_stream_does_not_invalidate_other_streams(invalid: object) -> None:
    """Reject invalid physical values independently of other measured volumes."""
    month = date(2026, 1, 1)
    usage = monthly_usage(month)
    assert usage.electricity is not None
    usage.feed_in = replace(usage.electricity, items=[*usage.electricity.items])
    usage.feed_in.items[0] = replace(usage.feed_in.items[0], usage=invalid)
    assert verified_volumes(usage, month) == {"electricity": Volume("kWh", 31)}


def test_incomplete_ambiguous_and_incompatible_usage_is_missing() -> None:
    """Require exact non-overlapping coverage and reconcile a supplied total."""
    month = date(2024, 10, 1)
    usage = monthly_usage(month)
    source = usage.electricity
    assert source is not None
    rows = source.items
    assert not verified_volumes(usage, date(2024, 9, 1))
    for items in (
        [],
        rows[1:],
        [*rows, replace(rows[0], till_time="01:00")],
        [replace(rows[0], unit="m³"), *rows[1:]],
        [replace(rows[0], till_time="00:00:00"), *rows[1:]],
        [replace(rows[0], date="invalid"), *rows[1:]],
        [*rows, replace(rows[26], from_time="02:00", till_time="03:00")],
    ):
        usage.electricity = replace(source, items=items, usage_total=None)
        assert not verified_volumes(usage, month)
    usage.electricity = replace(source, usage_total=10)
    assert not verified_volumes(usage, month)


def annual_usage(year: int, *, daily: bool = False) -> PeriodUsageAndCosts:
    """Parse an SDK response with explicit local month bounds or daily readings."""
    rows = []
    current = date(year, 1, 1)
    while current.year == year:
        end = current + timedelta(days=1) if daily else next_month(current)
        rows.append(
            {
                "date": current.isoformat(),
                "from": datetime.combine(current, time.min, AMSTERDAM).isoformat(),
                "till": datetime.combine(end, time.min, AMSTERDAM).isoformat(),
                "usage": (end - current).days,
                "costs": current.month * -0.5,
                "unit": "kWh",
            }
        )
        current = end
    category = {
        "unit": "kWh",
        "items": list(reversed(rows)),
        "usageTotal": (current - date(year, 1, 1)).days,
    }
    data = {"_id": "opaque", "electricity": category}
    usage = PeriodUsageAndCosts.from_dict({"data": {"periodUsageAndCosts": data}})
    assert usage is not None
    return usage


@pytest.mark.parametrize("daily", [False, True])
def test_annual_and_monthly_results_agree(daily: bool) -> None:
    """Keep leap day, DST and identical physical profiles despite different prices."""
    actual = verified_year(annual_usage(2024, daily=daily), 2024)
    expected = {}
    for number in range(1, 13):
        month = date(2024, number, 1)
        expected[month] = verified_volumes(monthly_usage(month), month)
    assert actual == expected
    period = date(2025, 2, 1)
    for history in (actual, expected):
        history[date(2025, 1, 1)] = {"electricity": Volume("kWh", 62)}
    profile = usage_profile(actual, "electricity", period)
    assert profile == usage_profile(expected, "electricity", period)
    assert profile is not None
    assert profile.forecast is not None
    assert profile.forecast.annual == pytest.approx(732)


def test_annual_gaps_are_local_and_totals_have_year_scope() -> None:
    """A missing or invalid row affects its month, a conflicting total its stream."""
    usage = annual_usage(2025)
    source = usage.electricity
    assert source
    rows = source.items
    usage.gas = replace(source, usage_total=999)
    usage.feed_in = replace(source, usage_total=0, items=[])
    usage.electricity = replace(source, items=[*rows[:-1], rows[1]])
    result = verified_year(usage, 2025)
    assert result == {
        date(2025, month, 1): {"electricity": Volume("kWh", amount)}
        for month, amount in enumerate(
            [28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31], start=2
        )
    }
    usage.electricity = replace(source, items=[*rows, replace(rows[-1], usage=99)])
    assert verified_year(usage, 2025) == result
    assert not verified_year(usage, 2024)


def test_annual_rows_require_unambiguous_calendar_coverage() -> None:
    """Twelve first-of-month readings or an annual total alone prove no months."""
    usage = annual_usage(2024)
    source = usage.electricity
    assert source
    usage.electricity = replace(
        source,
        items=[
            replace(row, from_time="00:00", till_time="24:00") for row in source.items
        ],
    )
    usage.gas = replace(source, items=[])
    assert not verified_year(usage, 2024)
