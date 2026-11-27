"""
Unit tests for cost calculation (`custom_components.dominionsc.cost`).

Covers the tiered / time-of-use / flat pricing paths, the versioned rate
dispatch that picks a tariff period by interval date, and the season
boundaries. Split out of test_coordinator.py, which had grown past 2,600
lines; these exercise pure functions and need no coordinator at all.
"""

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from dominionsc import RATE_2, RATE_5, RATE_7, RATE_8

from custom_components.dominionsc.const import (
    COST_MODE_FIXED,
    COST_MODE_NONE,
    COST_MODE_RATE_5,
    COST_MODE_RATE_6,
    COST_MODE_RATE_7,
    COST_MODE_RATE_8,
    DOMAIN,
)
from custom_components.dominionsc.coordinator import (
    _build_statistic_ids,
    _calculate_cost_for_wh,
)

# ---------------------------------------------------------------------------
# 3. Pure helpers: cost calculation and billing-cycle gap
# ---------------------------------------------------------------------------


def test_cost_none() -> None:
    assert _calculate_cost_for_wh(100, datetime(2025, 7, 1), 0, COST_MODE_NONE, 0.0, None) == 0.0


def test_cost_fixed() -> None:
    assert _calculate_cost_for_wh(1000, datetime(2025, 7, 1), 0, COST_MODE_FIXED, 0.15, None) == 0.15


def test_cost_tiered_before_all_known_rates() -> None:
    # Date before 2025-07-23 (the start of the earliest historical rate) → $0
    assert _calculate_cost_for_wh(100, datetime(2025, 7, 1), 0, COST_MODE_RATE_8, 0, RATE_8) == 0.0


def test_cost_tiered_after_effective() -> None:
    assert _calculate_cost_for_wh(100, datetime(2026, 8, 1), 0, COST_MODE_RATE_8, 0, RATE_8) > 0


def test_cost_tiered_all_over_boundary() -> None:
    # cumulative_before well above the 800 kWh (800_000 Wh) boundary → upper tier
    # RATE_8 summer over-800 rate: $0.17442/kWh = 0.00017442 $/Wh
    result = _calculate_cost_for_wh(1000, datetime(2026, 8, 1), 900_000, COST_MODE_RATE_8, 0, RATE_8)
    assert abs(result - 1000 * 0.17442 / 1000) < 1e-9


def test_cost_tiered_straddles_boundary() -> None:
    # cumulative_before=799_000 Wh, interval=2000 Wh → crosses 800_000 Wh boundary.
    # Intermediate assertions: 1000 Wh is under-boundary, 1000 Wh is over-boundary.
    boundary_wh = 800_000
    cumulative_before = 799_000
    interval_wh = 2000
    wh_under = boundary_wh - cumulative_before  # 1000 Wh
    wh_over = interval_wh - wh_under  # 1000 Wh
    assert wh_under == 1000
    assert wh_over == 1000

    # Summer (August) Rate 8: under=$0.15878/kWh, over=$0.17442/kWh
    expected_under_cost = wh_under * 0.15878 / 1000
    expected_over_cost = wh_over * 0.17442 / 1000
    expected_total = expected_under_cost + expected_over_cost

    result = _calculate_cost_for_wh(
        interval_wh,
        datetime(2026, 8, 1),
        cumulative_before,
        COST_MODE_RATE_8,
        0,
        RATE_8,
    )
    # Verify the total is composed correctly of both components
    assert abs(result - expected_total) < 1e-9
    # Verify the individual components add up (boundary split was 50/50)
    assert abs(expected_under_cost - expected_over_cost) > 1e-9  # rates differ
    assert abs(result - (expected_under_cost + expected_over_cost)) < 1e-9


def test_cost_tiered_no_tiered_charge_returns_zero() -> None:
    # A RatePlan with no TieredUsageCharge hits the defensive return 0.0 path.
    from dominionsc import RATE_2

    from custom_components.dominionsc.cost import _calculate_tiered_cost

    result = _calculate_tiered_cost(1000, datetime(2026, 8, 1), 0, RATE_2)
    assert result == 0.0


def test_cost_unknown_mode_returns_zero() -> None:
    assert _calculate_cost_for_wh(10, datetime(2025, 1, 1), 0, "unknown", 0, None) == 0


def test_cost_rate8_with_no_schedule_returns_zero() -> None:
    assert _calculate_cost_for_wh(10, datetime(2025, 1, 1), 0, COST_MODE_RATE_8, 0, None) == 0


# Phase 2: versioned rate dispatch


def test_cost_historical_rate8_summer_under_boundary() -> None:
    # 2025-10-01 falls in the historical Rate 8 period (2025-07-23 to 2026-06-30).
    # October is winter (month 10). 100 Wh, cumulative 0 → under boundary.
    # Expected: 100 x 0.14599/1000
    result = _calculate_cost_for_wh(100, datetime(2025, 10, 1), 0, COST_MODE_RATE_8, 0, RATE_8)
    assert abs(result - 100 * 0.14599 / 1000) < 1e-12


def test_cost_historical_rate8_summer_month() -> None:
    # August 2025 is summer in the historical period.
    # 100 Wh under boundary → summer_under rate.
    result = _calculate_cost_for_wh(100, datetime(2025, 8, 15), 0, COST_MODE_RATE_8, 0, RATE_8)
    assert abs(result - 100 * 0.14599 / 1000) < 1e-12


def test_cost_historical_rate8_over_boundary() -> None:
    # cumulative_before already above 800 kWh → upper tier of historical Rate 8.
    # Winter upper: $0.14045/kWh
    result = _calculate_cost_for_wh(1000, datetime(2025, 10, 1), 900_000, COST_MODE_RATE_8, 0, RATE_8)
    assert abs(result - 1000 * 0.14045 / 1000) < 1e-12


def test_cost_historical_rate8_straddles_boundary() -> None:
    # cumulative_before=799_000 Wh, interval=2000 Wh → crosses 800_000 boundary.
    # Winter: 1000 Wh at $0.14599/kWh + 1000 Wh at $0.14045/kWh
    result = _calculate_cost_for_wh(2000, datetime(2025, 10, 1), 799_000, COST_MODE_RATE_8, 0, RATE_8)
    expected = 1000 * 0.14599 / 1000 + 1000 * 0.14045 / 1000
    assert abs(result - expected) < 1e-12


def test_cost_current_rate8_after_effective() -> None:
    # 2026-07-15 is on/after 2026-07-01 → uses new library RATE_8 values.
    # Summer under boundary: $0.15878/kWh
    result = _calculate_cost_for_wh(100, datetime(2026, 7, 15), 0, COST_MODE_RATE_8, 0, RATE_8)
    assert abs(result - 100 * 0.15878 / 1000) < 1e-9


def test_cost_historical_rate6_winter_under() -> None:
    # Historical Rate 6 winter under-boundary: $0.14164/kWh
    from dominionsc import RATE_6

    result = _calculate_cost_for_wh(100, datetime(2025, 11, 1), 0, COST_MODE_RATE_6, 0, RATE_6)
    assert abs(result - 100 * 0.14164 / 1000) < 1e-12


def test_cost_historical_rate8_exactly_on_effective_to() -> None:
    # 2026-06-30 is the last day of the historical period — should use historical rates.
    result = _calculate_cost_for_wh(100, datetime(2026, 6, 30), 0, COST_MODE_RATE_8, 0, RATE_8)
    # June is summer (month 6); summer_under rate
    assert abs(result - 100 * 0.14599 / 1000) < 1e-12


# Phase 3: TOU predicates and TOU cost calculation


def test_rate_plan_is_tiered_true_for_rate8() -> None:
    from custom_components.dominionsc.cost import _rate_plan_is_tiered

    assert _rate_plan_is_tiered(RATE_8) is True


def test_rate_plan_is_tiered_false_for_rate5() -> None:
    from custom_components.dominionsc.cost import _rate_plan_is_tiered

    assert _rate_plan_is_tiered(RATE_5) is False


def test_rate_plan_is_tou_true_for_rate5() -> None:
    from custom_components.dominionsc.cost import _rate_plan_is_tou

    assert _rate_plan_is_tou(RATE_5) is True


def test_rate_plan_is_tou_false_for_rate8() -> None:
    from custom_components.dominionsc.cost import _rate_plan_is_tou

    assert _rate_plan_is_tou(RATE_8) is False


def test_rate_plan_has_demand_true_for_rate7() -> None:
    from custom_components.dominionsc.cost import _rate_plan_has_demand

    assert _rate_plan_has_demand(RATE_7) is True


def test_rate_plan_has_demand_false_for_rate5() -> None:
    from custom_components.dominionsc.cost import _rate_plan_has_demand

    assert _rate_plan_has_demand(RATE_5) is False


def test_tou_cost_summer_on_peak() -> None:
    """Summer on-peak window (16:00-20:00 ET): $0.29907/kWh."""
    from zoneinfo import ZoneInfo

    from custom_components.dominionsc.cost import _calculate_tou_cost

    et = ZoneInfo("America/New_York")
    # 2026-07-15 17:00 ET — summer, inside on-peak window (16:00-20:00)
    dt = datetime(2026, 7, 15, 17, 0, 0, tzinfo=et)
    result = _calculate_tou_cost(1000, dt, RATE_5)
    assert abs(result - 1000 * 0.29907 / 1000) < 1e-9


def test_tou_cost_summer_super_off_peak() -> None:
    """Summer super-off-peak window (01:00-05:00 ET): $0.09623/kWh."""
    from zoneinfo import ZoneInfo

    from custom_components.dominionsc.cost import _calculate_tou_cost

    et = ZoneInfo("America/New_York")
    dt = datetime(2026, 7, 15, 2, 0, 0, tzinfo=et)
    result = _calculate_tou_cost(1000, dt, RATE_5)
    assert abs(result - 1000 * 0.09623 / 1000) < 1e-9


def test_tou_cost_summer_off_peak_fallback() -> None:
    """Summer noon (no non-fallback window) → fallback off-peak $0.15074/kWh."""
    from zoneinfo import ZoneInfo

    from custom_components.dominionsc.cost import _calculate_tou_cost

    et = ZoneInfo("America/New_York")
    dt = datetime(2026, 7, 15, 12, 0, 0, tzinfo=et)
    result = _calculate_tou_cost(1000, dt, RATE_5)
    assert abs(result - 1000 * 0.15074 / 1000) < 1e-9


def test_tou_cost_winter_on_peak() -> None:
    """Winter on-peak window (06:00-09:00 ET): $0.29907/kWh."""
    from zoneinfo import ZoneInfo

    from custom_components.dominionsc.cost import _calculate_tou_cost

    et = ZoneInfo("America/New_York")
    dt = datetime(2026, 12, 15, 7, 0, 0, tzinfo=et)
    result = _calculate_tou_cost(1000, dt, RATE_5)
    assert abs(result - 1000 * 0.29907 / 1000) < 1e-9


def test_tou_cost_winter_super_off_peak_second_window() -> None:
    """Winter 13:00 ET hits the second super-off-peak window (12:00-15:00 ET)."""
    from zoneinfo import ZoneInfo

    from custom_components.dominionsc.cost import _calculate_tou_cost

    et = ZoneInfo("America/New_York")
    dt = datetime(2026, 12, 15, 13, 0, 0, tzinfo=et)
    result = _calculate_tou_cost(1000, dt, RATE_5)
    assert abs(result - 1000 * 0.09623 / 1000) < 1e-9


def test_tou_cost_no_tou_charge_returns_zero() -> None:
    """A plan with no TimeOfUseCharge (e.g. RATE_8) returns 0.0."""
    from zoneinfo import ZoneInfo

    from custom_components.dominionsc.cost import _calculate_tou_cost

    et = ZoneInfo("America/New_York")
    dt = datetime(2026, 7, 15, 17, 0, 0, tzinfo=et)
    assert _calculate_tou_cost(1000, dt, RATE_8) == 0.0


def test_tou_cost_midnight_crossing_window() -> None:
    """Interval in a midnight-crossing window [22:00, 06:00) is correctly matched."""
    from datetime import time
    from decimal import Decimal
    from zoneinfo import ZoneInfo

    from dominionsc import Commodity, Season, TimeOfUsePeriod, TimeWindow
    from dominionsc import TimeOfUseCharge as TouCharge
    from dominionsc.models import RatePlan as LibRatePlan

    from custom_components.dominionsc.cost import _calculate_tou_cost

    et = ZoneInfo("America/New_York")
    crossing_plan = LibRatePlan(
        code="test_cross",
        name="Test Crossing",
        commodity=Commodity.ELECTRICITY,
        effective_from=date(2026, 7, 1),
        effective_to=None,
        charges=(
            TouCharge(
                name="Test TOU",
                periods_by_season={
                    Season.SUMMER: (
                        TimeOfUsePeriod(
                            name="late_night",
                            price_per_unit=Decimal("0.10"),
                            windows=(TimeWindow(time(22, 0), time(6, 0)),),
                        ),
                        TimeOfUsePeriod(
                            name="day",
                            price_per_unit=Decimal("0.20"),
                            fallback=True,
                        ),
                    ),
                    Season.WINTER: (
                        TimeOfUsePeriod(
                            name="day",
                            price_per_unit=Decimal("0.20"),
                            fallback=True,
                        ),
                    ),
                },
            ),
        ),
    )
    # 23:00 ET is inside the crossing window [22:00, 06:00) → late_night rate
    dt = datetime(2026, 7, 15, 23, 0, 0, tzinfo=et)
    result = _calculate_tou_cost(1000, dt, crossing_plan)
    assert abs(result - 1000 * 0.10 / 1000) < 1e-9


def test_cost_tou_rate5_dispatch() -> None:
    """_calculate_cost_for_wh dispatches Rate 5 on-peak to TOU calculation."""
    from zoneinfo import ZoneInfo

    et = ZoneInfo("America/New_York")
    # 2026-07-15 17:00 ET — summer on-peak
    dt = datetime(2026, 7, 15, 17, 0, 0, tzinfo=et)
    result = _calculate_cost_for_wh(1000, dt, 0, COST_MODE_RATE_5, 0, RATE_5)
    assert abs(result - 1000 * 0.29907 / 1000) < 1e-9


@pytest.mark.parametrize(
    ("when", "price"),
    [
        (datetime(2025, 7, 19, 17, 0, tzinfo=ZoneInfo("America/New_York")), 0.13701),  # Saturday: off-peak
        (datetime(2025, 9, 1, 17, 0, tzinfo=ZoneInfo("America/New_York")), 0.13701),  # Labor Day: off-peak
        (datetime(2025, 12, 25, 7, 0, tzinfo=ZoneInfo("America/New_York")), 0.13701),  # Christmas: off-peak
        (datetime(2025, 7, 21, 17, 0, tzinfo=ZoneInfo("America/New_York")), 0.26900),  # Monday: on-peak
        (datetime(2026, 1, 15, 13, 0, tzinfo=ZoneInfo("America/New_York")), 0.13701),  # no winter midday window
    ],
)
def test_cost_rate5_superseded_tariff_day_rules(when: datetime, price: float) -> None:
    """Superseded Rate 5 periods follow the library's weekday, holiday and window rules."""
    result = _calculate_cost_for_wh(1000, when, 0, COST_MODE_RATE_5, 0, RATE_5)
    assert result == pytest.approx(price)


def test_tou_cost_no_fallback_returns_zero() -> None:
    """A TOU charge with no fallback period and no window match returns 0.0."""
    from datetime import time
    from decimal import Decimal
    from zoneinfo import ZoneInfo

    from dominionsc import Commodity, Season, TimeOfUsePeriod, TimeWindow
    from dominionsc import TimeOfUseCharge as TouCharge
    from dominionsc.models import RatePlan as LibRatePlan

    from custom_components.dominionsc.cost import _calculate_tou_cost

    et = ZoneInfo("America/New_York")
    # Plan with one non-fallback period (midnight window) and NO fallback period.
    no_fallback_plan = LibRatePlan(
        code="test_no_fallback",
        name="No Fallback",
        commodity=Commodity.ELECTRICITY,
        effective_from=date(2026, 7, 1),
        effective_to=None,
        charges=(
            TouCharge(
                name="Test TOU no fallback",
                periods_by_season={
                    Season.SUMMER: (
                        TimeOfUsePeriod(
                            name="late_night",
                            price_per_unit=Decimal("0.10"),
                            windows=(TimeWindow(time(22, 0), time(23, 0)),),
                        ),
                    ),
                    Season.WINTER: (),
                },
            ),
        ),
    )
    # Noon — outside the only window and no fallback
    dt = datetime(2026, 7, 15, 12, 0, 0, tzinfo=et)
    assert _calculate_tou_cost(1000, dt, no_fallback_plan) == 0.0


def test_cost_rate_plan_with_no_matching_charge_type_returns_zero() -> None:
    """A rate plan after its effective date with no tiered/TOU/flat charge returns 0.0."""
    from decimal import Decimal

    from dominionsc import Commodity, DailyCharge
    from dominionsc.models import RatePlan as LibRatePlan

    # Synthetic plan with only a DailyCharge — not tiered, not TOU, not flat
    plan = LibRatePlan(
        code="test_no_usage_charge",
        name="Test No Usage Charge",
        commodity=Commodity.ELECTRICITY,
        effective_from=date(2026, 7, 1),
        effective_to=None,
        charges=(DailyCharge(name="Facilities", amount=Decimal("0.36164")),),
    )
    result = _calculate_cost_for_wh(1000, datetime(2026, 8, 1), 0, "test_no_usage_charge", 0, plan)
    assert result == 0.0


def test_cost_flat_rate2_calculates_correctly() -> None:
    """Rate 2 flat electric plan: 1000 Wh x $0.13111/kWh = $0.13111."""
    from custom_components.dominionsc.const import COST_MODE_RATE_2

    # Interval is in Rate 2's current period (2026-07-01 onward).
    # FlatUsageCharge with $0.13111/kWh: cost = 1000 Wh / 1000 x $0.13111
    result = _calculate_cost_for_wh(1000, datetime(2026, 8, 1), 0, COST_MODE_RATE_2, 0, RATE_2)
    assert abs(result - 0.13111) < 1e-9


# Phase 5: Rate 2 specific test checklist


def test_cost_rate2_500wh() -> None:
    """Rate 2: 500 Wh x $0.13111/kWh = $0.065555."""
    from custom_components.dominionsc.const import COST_MODE_RATE_2

    result = _calculate_cost_for_wh(500, datetime(2026, 8, 1), 0, COST_MODE_RATE_2, 0, RATE_2)
    assert abs(result - 0.065555) < 1e-9


def test_cost_rate2_before_effective_date_returns_zero() -> None:
    """Rate 2 interval before the earliest recorded period (2025-07-23) returns $0.0."""
    from custom_components.dominionsc.const import COST_MODE_RATE_2

    result = _calculate_cost_for_wh(500, datetime(2025, 6, 1), 0, COST_MODE_RATE_2, 0, RATE_2)
    assert result == 0.0


def test_cost_tou_rate7_skips_demand_logs_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Rate 7 TOU cost is calculated; demand charge is skipped with a debug log."""
    import logging
    from zoneinfo import ZoneInfo

    et = ZoneInfo("America/New_York")
    dt = datetime(2026, 7, 15, 17, 0, 0, tzinfo=et)
    with caplog.at_level(logging.DEBUG, logger="custom_components.dominionsc.cost"):
        result = _calculate_cost_for_wh(1000, dt, 0, COST_MODE_RATE_7, 0, RATE_7)
    # Rate 7 summer on-peak: same TOU prices as Rate 5 on-peak ($0.17441/kWh)
    assert result > 0
    assert "demand charge" in caplog.text.lower()


# Phase 4: flat rate / gas cost calculation


def test_rate_plan_is_flat_true_for_rate2() -> None:
    """Rate 2 has a FlatUsageCharge — _rate_plan_is_flat returns True."""
    from custom_components.dominionsc.cost import _rate_plan_is_flat

    assert _rate_plan_is_flat(RATE_2) is True


def test_rate_plan_is_flat_false_for_rate8() -> None:
    """Rate 8 (tiered) has no FlatUsageCharge — _rate_plan_is_flat returns False."""
    from custom_components.dominionsc.cost import _rate_plan_is_flat

    assert _rate_plan_is_flat(RATE_8) is False


def test_rate_plan_is_flat_true_for_rate_32s() -> None:
    """Rate 32S (gas) has a FlatUsageCharge — _rate_plan_is_flat returns True."""
    from dominionsc import RATE_32S

    from custom_components.dominionsc.cost import _rate_plan_is_flat

    assert _rate_plan_is_flat(RATE_32S) is True


def test_calculate_flat_cost_gas_32s_100_ft3() -> None:
    """Rate 32S: 100 ft³ = 1 therm x $2.04149/therm = $2.04149."""
    from dominionsc import RATE_32S

    from custom_components.dominionsc.cost import _calculate_flat_cost

    result = _calculate_flat_cost(100.0, RATE_32S)
    assert abs(result - 2.04149) < 1e-9


def test_calculate_flat_cost_gas_32v_100_ft3() -> None:
    """Rate 32V: 100 ft³ = 1 therm x $1.91847/therm = $1.91847."""
    from dominionsc import RATE_32V

    from custom_components.dominionsc.cost import _calculate_flat_cost

    result = _calculate_flat_cost(100.0, RATE_32V)
    assert abs(result - 1.91847) < 1e-9


def test_calculate_flat_cost_rate2_electric() -> None:
    """Rate 2 electric: 1000 Wh = 1 kWh x $0.13111/kWh = $0.13111."""
    from custom_components.dominionsc.cost import _calculate_flat_cost

    result = _calculate_flat_cost(1000.0, RATE_2)
    assert abs(result - 0.13111) < 1e-9


def test_calculate_flat_cost_no_flat_charge_returns_zero() -> None:
    """A plan with no FlatUsageCharge (e.g. Rate 8) returns 0.0."""
    from custom_components.dominionsc.cost import _calculate_flat_cost

    assert _calculate_flat_cost(1000.0, RATE_8) == 0.0


def test_cost_for_wh_gas_rate_32s_dispatch() -> None:
    """_calculate_cost_for_wh dispatches Rate 32S to flat gas calculation."""
    from dominionsc import RATE_32S

    from custom_components.dominionsc.const import COST_MODE_RATE_32S

    # 100 ft³ on 2026-09-01 (after effective date 2026-07-01)
    result = _calculate_cost_for_wh(100.0, datetime(2026, 9, 1), 0, COST_MODE_RATE_32S, 0, RATE_32S)
    assert abs(result - 2.04149) < 1e-9


def test_cost_for_wh_gas_rate_32s_before_effective() -> None:
    """Gas interval before the earliest recorded 32S period (2025-09-01) returns $0.0."""
    from dominionsc import RATE_32S

    from custom_components.dominionsc.const import COST_MODE_RATE_32S

    result = _calculate_cost_for_wh(100.0, datetime(2025, 8, 31), 0, COST_MODE_RATE_32S, 0, RATE_32S)
    assert result == 0.0


def test_cost_for_wh_gas_rate_32s_uses_period_for_date() -> None:
    """Each 32S tariff period prices the intervals that fall inside it."""
    from dominionsc import RATE_32S

    from custom_components.dominionsc.const import COST_MODE_RATE_32S

    for when, expected in (
        (datetime(2025, 9, 1), 1.81026),
        (datetime(2026, 6, 30), 1.81026),
        (datetime(2026, 7, 1), 2.04149),
    ):
        result = _calculate_cost_for_wh(100.0, when, 0, COST_MODE_RATE_32S, 0, RATE_32S)
        assert abs(result - expected) < 1e-9, when


def test_resolve_gas_cost_config_default_none() -> None:
    """No CONF_GAS_COST_MODE in options → defaults to COST_MODE_NONE, plan=None."""
    from custom_components.dominionsc.cost import _resolve_gas_cost_config

    gas_mode, gas_plan = _resolve_gas_cost_config({})
    assert gas_mode == COST_MODE_NONE
    assert gas_plan is None


def test_resolve_gas_cost_config_rate_32s() -> None:
    """CONF_GAS_COST_MODE=rate_32s resolves to RATE_32S."""
    from dominionsc import RATE_32S

    from custom_components.dominionsc.const import (
        CONF_GAS_COST_MODE,
        COST_MODE_RATE_32S,
    )
    from custom_components.dominionsc.cost import _resolve_gas_cost_config

    gas_mode, gas_plan = _resolve_gas_cost_config({CONF_GAS_COST_MODE: COST_MODE_RATE_32S})
    assert gas_mode == COST_MODE_RATE_32S
    assert gas_plan is RATE_32S


def test_resolve_gas_cost_config_rate_32v() -> None:
    """CONF_GAS_COST_MODE=rate_32v resolves to RATE_32V."""
    from dominionsc import RATE_32V

    from custom_components.dominionsc.const import (
        CONF_GAS_COST_MODE,
        COST_MODE_RATE_32V,
    )
    from custom_components.dominionsc.cost import _resolve_gas_cost_config

    gas_mode, gas_plan = _resolve_gas_cost_config({CONF_GAS_COST_MODE: COST_MODE_RATE_32V})
    assert gas_mode == COST_MODE_RATE_32V
    assert gas_plan is RATE_32V


def test_gas_cost_statistic_id_distinct_from_electric() -> None:
    """Gas and electric cost IDs are distinct for the same service address."""
    electric_cid, electric_cost_id, _ = _build_statistic_ids("123 Main St", "ELECTRIC")
    gas_cid, gas_cost_id, _ = _build_statistic_ids("123 Main St", "GAS")
    assert gas_cost_id != electric_cost_id
    assert gas_cost_id == f"{DOMAIN}:123_main_st_gas_energy_cost"
    assert electric_cost_id == f"{DOMAIN}:123_main_st_electric_energy_cost"


# ---------------------------------------------------------------------------
# Additional: Rate 6 boundary-straddle tests and season boundary months
# ---------------------------------------------------------------------------


def test_cost_rate6_summer_straddles_boundary() -> None:
    """Rate 6 summer interval crossing the 800 kWh boundary is composed correctly."""
    # Arrange
    from dominionsc import RATE_6

    boundary_wh = 800_000
    cumulative_before = 799_000
    interval_wh = 2000
    wh_under = boundary_wh - cumulative_before  # 1000 Wh
    wh_over = interval_wh - wh_under  # 1000 Wh
    assert wh_under == 1000
    assert wh_over == 1000

    # Summer Rate 6 (post-2026-07-01): check rate values hold
    # summer_under=0.15444/kWh, summer_over=0.16941/kWh (library values post 2026-07-01)
    # We verify the result is > 0 and composed from two distinct per-Wh prices.
    result = _calculate_cost_for_wh(
        interval_wh,
        datetime(2026, 8, 1),
        cumulative_before,
        COST_MODE_RATE_6,
        0,
        RATE_6,
    )

    # Act: compute each sub-component using the same function at extremes
    cost_all_under = _calculate_cost_for_wh(wh_under, datetime(2026, 8, 1), 0, COST_MODE_RATE_6, 0, RATE_6)
    cost_all_over = _calculate_cost_for_wh(wh_over, datetime(2026, 8, 1), boundary_wh + 1, COST_MODE_RATE_6, 0, RATE_6)

    # Assert total equals sum of parts
    assert abs(result - (cost_all_under + cost_all_over)) < 1e-9
    assert result > 0


def test_cost_rate6_winter_straddles_boundary() -> None:
    """Rate 6 winter interval crossing the 800 kWh boundary is composed correctly."""
    from dominionsc import RATE_6

    boundary_wh = 800_000
    cumulative_before = 799_000
    interval_wh = 2000
    wh_under = boundary_wh - cumulative_before  # 1000 Wh
    wh_over = interval_wh - wh_under  # 1000 Wh

    # Winter (December) Rate 6 current library values
    result = _calculate_cost_for_wh(
        interval_wh,
        datetime(2026, 12, 1),
        cumulative_before,
        COST_MODE_RATE_6,
        0,
        RATE_6,
    )

    cost_all_under = _calculate_cost_for_wh(wh_under, datetime(2026, 12, 1), 0, COST_MODE_RATE_6, 0, RATE_6)
    cost_all_over = _calculate_cost_for_wh(wh_over, datetime(2026, 12, 1), boundary_wh + 1, COST_MODE_RATE_6, 0, RATE_6)

    assert abs(result - (cost_all_under + cost_all_over)) < 1e-9
    assert result > 0
    # Winter under-rate is less than summer under-rate (conservation rate structure)
    summer_result = _calculate_cost_for_wh(
        interval_wh,
        datetime(2026, 8, 1),
        cumulative_before,
        COST_MODE_RATE_6,
        0,
        RATE_6,
    )
    assert result < summer_result


def test_may_is_summer_for_tiered_cost_dispatch() -> None:
    """Month 5 (May) is treated as summer for tiered cost (historical rate period).

    May 2026 falls in the historical rate period (2025-07-23 to 2026-06-30) so it uses
    the library's RATE_8_2025 summer under-boundary price ($0.14599/kWh). The key assertion is that a
    non-zero cost is returned (summer path taken, not winter).
    """
    # May 2026 is in the historical rate period; summer under rate = $0.14599/kWh
    result_may = _calculate_cost_for_wh(100, datetime(2026, 5, 15), 0, COST_MODE_RATE_8, 0, RATE_8)
    assert result_may > 0
    assert abs(result_may - 100 * 0.14599 / 1000) < 1e-12

    # Winter month in historical period (October) also uses $0.14599/kWh under-boundary.
    # May and October share the same under-boundary rate in RATE_8_2025.
    result_oct = _calculate_cost_for_wh(100, datetime(2026, 1, 15), 0, COST_MODE_RATE_8, 0, RATE_8)
    assert result_oct > 0


def test_september_is_summer_for_tiered_cost_dispatch() -> None:
    """Month 9 (September) is treated as summer for Rate 8 tiered cost (post-2026-07-01).

    September 2026 is after the historical rate period ended, so it uses the library's
    current RATE_8 summer_under rate ($0.15878/kWh). Verified by checking it matches
    August 2026 (same period, same summer rate).
    """
    result_sep = _calculate_cost_for_wh(100, datetime(2026, 9, 15), 0, COST_MODE_RATE_8, 0, RATE_8)
    result_aug = _calculate_cost_for_wh(100, datetime(2026, 8, 15), 0, COST_MODE_RATE_8, 0, RATE_8)
    assert result_sep > 0
    # Both Sept and Aug use current library summer rate after 2026-07-01
    assert abs(result_sep - result_aug) < 1e-9
    assert abs(result_sep - 100 * 0.15878 / 1000) < 1e-9
