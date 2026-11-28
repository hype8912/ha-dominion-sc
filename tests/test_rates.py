"""Tests for dominionsc rates adapter."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from dominionsc import (
    DEFAULT_THERMS_PER_CCF,
    RATE_1,
    RATE_2,
    RATE_5,
    RATE_6,
    RATE_7,
    RATE_8,
    RATE_32S,
    RATE_32V,
    RESIDENTIAL_ELECTRIC_RATE_PLANS,
    RESIDENTIAL_GAS_RATE_PLANS,
    RatePlan,
    rate_at,
)

from custom_components.dominionsc.const import (
    COST_MODE_FIXED,
    COST_MODE_NONE,
    COST_MODE_RATE_1,
    COST_MODE_RATE_2,
    COST_MODE_RATE_5,
    COST_MODE_RATE_6,
    COST_MODE_RATE_7,
    COST_MODE_RATE_8,
    COST_MODE_RATE_32S,
    COST_MODE_RATE_32V,
)
from custom_components.dominionsc.rates import (
    GAS_RATE_PLAN_REGISTRY,
    RATE_PLAN_REGISTRY,
    build_cost_mode_choices,
    build_gas_cost_mode_choices,
    default_fixed_rate,
)

from ._builders import interval_cost


def test_rate_plan_registry_contains_rate_8() -> None:
    plan = RATE_PLAN_REGISTRY.get(COST_MODE_RATE_8)
    assert plan is not None
    assert isinstance(plan, RatePlan)
    assert plan is RATE_8


def test_rate_plan_registry_contains_rate_6() -> None:
    plan = RATE_PLAN_REGISTRY.get(COST_MODE_RATE_6)
    assert plan is not None
    assert isinstance(plan, RatePlan)
    assert plan is RATE_6


def test_rate_plan_registry_contains_rate_1() -> None:
    plan = RATE_PLAN_REGISTRY.get(COST_MODE_RATE_1)
    assert plan is not None
    assert plan is RATE_1


def test_rate_plan_registry_only_has_supported_modes() -> None:
    assert set(RATE_PLAN_REGISTRY.keys()) == {
        COST_MODE_RATE_8,
        COST_MODE_RATE_6,
        COST_MODE_RATE_5,
        COST_MODE_RATE_7,
        COST_MODE_RATE_2,
        COST_MODE_RATE_1,
    }


def test_build_cost_mode_choices_contains_expected_keys() -> None:
    choices = build_cost_mode_choices()
    assert COST_MODE_NONE in choices
    assert COST_MODE_FIXED in choices
    assert COST_MODE_RATE_8 in choices
    assert COST_MODE_RATE_6 in choices


def test_build_cost_mode_choices_ordering() -> None:
    choices = build_cost_mode_choices()
    keys = list(choices)
    assert keys[0] == COST_MODE_NONE
    assert keys[-1] == COST_MODE_FIXED


def test_build_cost_mode_choices_uses_library_plan_name() -> None:
    choices = build_cost_mode_choices()
    assert "Rate 8" in choices[COST_MODE_RATE_8]
    assert "Rate 6" in choices[COST_MODE_RATE_6]


def test_build_cost_mode_choices_labels_come_from_library_plan_names() -> None:
    """Labels are the library plan names, plus the closed-plan and Rate 7 notes."""
    choices = build_cost_mode_choices()
    assert choices[COST_MODE_NONE] == "None (no cost calculation)"
    assert choices[COST_MODE_RATE_8] == RATE_8.name
    assert choices[COST_MODE_RATE_6] == RATE_6.name
    assert choices[COST_MODE_RATE_5] == RATE_5.name
    assert choices[COST_MODE_RATE_2] == RATE_2.name
    assert choices[COST_MODE_RATE_7] == f"{RATE_7.name} (energy cost only)"
    assert choices[COST_MODE_RATE_1] == f"{RATE_1.name} (closed to new customers)"
    assert choices[COST_MODE_FIXED] == "Fixed Rate (custom $/kWh)"


def test_build_cost_mode_choices_plan_order() -> None:
    assert list(build_cost_mode_choices()) == [
        COST_MODE_NONE,
        COST_MODE_RATE_8,
        COST_MODE_RATE_6,
        COST_MODE_RATE_5,
        COST_MODE_RATE_7,
        COST_MODE_RATE_2,
        COST_MODE_RATE_1,
        COST_MODE_FIXED,
    ]


def test_registries_mirror_library_catalogs() -> None:
    assert dict(RESIDENTIAL_ELECTRIC_RATE_PLANS) == RATE_PLAN_REGISTRY
    assert dict(RESIDENTIAL_GAS_RATE_PLANS) == GAS_RATE_PLAN_REGISTRY


def test_closed_label_follows_library_eligibility() -> None:
    """Only plans the library marks closed to new customers carry the note."""
    choices = build_cost_mode_choices()
    for code, plan in RATE_PLAN_REGISTRY.items():
        assert choices[code].endswith(" (closed to new customers)") == plan.closed_to_new_customers, code


def test_default_fixed_rate_is_current_rate_6_first_tier() -> None:
    quote = rate_at(RATE_6, datetime.now(ZoneInfo("America/New_York")))
    assert quote is not None
    assert default_fixed_rate() == float(quote.price_per_unit)
    assert default_fixed_rate() != 0.14164  # the stale 2025 constant it replaced


def test_default_fixed_rate_zero_when_rate_6_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(RATE_PLAN_REGISTRY, COST_MODE_RATE_6)
    assert default_fixed_rate() == 0.0


# ---------------------------------------------------------------------------
# Superseded tariff periods (data lives in the dominion-sc-power library)
# ---------------------------------------------------------------------------

# (cost mode, current plan, summer under/over, winter under/over) in $/kWh for
# the 2025-07-23..2026-06-30 tariff period.
_PRIOR_PERIOD_RATES = [
    (COST_MODE_RATE_8, RATE_8, 0.14599, 0.15983, 0.14599, 0.14045),
    (COST_MODE_RATE_6, RATE_6, 0.14164, 0.15505, 0.14164, 0.13628),
    (COST_MODE_RATE_1, RATE_1, 0.14164, 0.15505, 0.14164, 0.13628),
]


@pytest.mark.parametrize(("mode", "plan", "s_under", "s_over", "w_under", "w_over"), _PRIOR_PERIOD_RATES)
def test_cost_engine_prices_prior_period_from_library_history(
    mode: str, plan: RatePlan, s_under: float, s_over: float, w_under: float, w_over: float
) -> None:
    """Intervals in the superseded period are priced with the library's archived plan."""
    boundary_wh = 800_000
    summer = datetime(2025, 8, 15)
    winter = datetime(2026, 1, 15)

    assert interval_cost(100, summer, 0, mode, 0, plan) == pytest.approx(100 * s_under / 1000)
    assert interval_cost(100, summer, boundary_wh, mode, 0, plan) == pytest.approx(100 * s_over / 1000)
    assert interval_cost(100, winter, 0, mode, 0, plan) == pytest.approx(100 * w_under / 1000)
    assert interval_cost(100, winter, boundary_wh, mode, 0, plan) == pytest.approx(100 * w_over / 1000)
    # An interval straddling the boundary is split across both tiers.
    straddle = interval_cost(100, summer, boundary_wh - 40, mode, 0, plan)
    assert straddle == pytest.approx((40 * s_under + 60 * s_over) / 1000)


# (cost mode, current plan, prior $/kWh) for the flat electric plan's
# 2025-07-23..2026-06-30 tariff period.
_PRIOR_PERIOD_FLAT_RATES = [
    (COST_MODE_RATE_2, RATE_2, 0.12445),
]

# (cost mode, current plan, prior $/therm) for the gas plans'
# 2025-09-01..2026-06-30 tariff period.
_PRIOR_PERIOD_GAS_RATES = [
    (COST_MODE_RATE_32S, RATE_32S, 1.81026),
    (COST_MODE_RATE_32V, RATE_32V, 1.71886),
]

# (cost mode, current plan, interval date, on-peak/off-peak/super-off-peak $/kWh)
# for each superseded TOU period. Rate 5 has two.
# Weekdays: the superseded TOU tariffs apply on-peak Monday-Friday only, excluding holidays.
_PRIOR_PERIOD_TOU_RATES = [
    (COST_MODE_RATE_5, RATE_5, datetime(2024, 9, 16), 0.26139, 0.12940, 0.08303),
    (COST_MODE_RATE_5, RATE_5, datetime(2025, 8, 15), 0.26900, 0.13701, 0.09064),
    (COST_MODE_RATE_7, RATE_7, datetime(2025, 8, 15), 0.15983, 0.09161, 0.08372),
]

# Earliest tariff period the library records per plan. Intervals before it cost $0.
_EARLIEST_PERIOD_START = [
    (COST_MODE_RATE_8, RATE_8, datetime(2025, 7, 23)),
    (COST_MODE_RATE_6, RATE_6, datetime(2025, 7, 23)),
    (COST_MODE_RATE_1, RATE_1, datetime(2025, 7, 23)),
    (COST_MODE_RATE_2, RATE_2, datetime(2025, 7, 23)),
    (COST_MODE_RATE_7, RATE_7, datetime(2025, 7, 23)),
    (COST_MODE_RATE_5, RATE_5, datetime(2024, 9, 1)),
    (COST_MODE_RATE_32S, RATE_32S, datetime(2025, 9, 1)),
    (COST_MODE_RATE_32V, RATE_32V, datetime(2025, 9, 1)),
]


@pytest.mark.parametrize(("mode", "plan", "prior_rate"), _PRIOR_PERIOD_FLAT_RATES)
def test_cost_engine_prices_prior_flat_period(mode: str, plan: RatePlan, prior_rate: float) -> None:
    """Flat electric intervals in the superseded period use the archived price."""
    result = interval_cost(1000, datetime(2025, 8, 15), 0, mode, 0, plan)
    assert result == pytest.approx(1000 * prior_rate / 1000)


@pytest.mark.parametrize(("mode", "plan", "prior_rate"), _PRIOR_PERIOD_GAS_RATES)
def test_cost_engine_prices_prior_gas_period(mode: str, plan: RatePlan, prior_rate: float) -> None:
    """Gas intervals in the superseded period use the archived price (100 ft³ = 1.036 therms)."""
    result = interval_cost(100.0, datetime(2025, 10, 15), 0, mode, 0, plan)
    assert result == pytest.approx(prior_rate * float(DEFAULT_THERMS_PER_CCF))


@pytest.mark.parametrize(("mode", "plan", "when", "on_peak", "off_peak", "super_off"), _PRIOR_PERIOD_TOU_RATES)
def test_cost_engine_prices_prior_tou_period(
    mode: str, plan: RatePlan, when: datetime, on_peak: float, off_peak: float, super_off: float
) -> None:
    """Each superseded TOU period prices its own on/off/super-off-peak hours."""
    et = ZoneInfo("America/New_York")
    # Summer windows: on-peak 4-8 PM, super-off-peak 1-5 AM, everything else off-peak.
    for hour, expected in ((17, on_peak), (10, off_peak), (2, super_off)):
        dt = when.replace(hour=hour, tzinfo=et)
        assert interval_cost(1000, dt, 0, mode, 0, plan) == pytest.approx(expected), (mode, hour)


@pytest.mark.parametrize(("mode", "plan", "earliest"), _EARLIEST_PERIOD_START)
def test_cost_engine_zero_before_earliest_period(mode: str, plan: RatePlan, earliest: datetime) -> None:
    """Cost is zero the day before the earliest recorded period and non-zero on it."""
    assert interval_cost(100, earliest - timedelta(days=1), 0, mode, 0, plan) == 0.0
    assert interval_cost(100, earliest, 0, mode, 0, plan) > 0.0


@pytest.mark.parametrize(("mode", "plan", "earliest"), _EARLIEST_PERIOD_START)
def test_cost_engine_period_boundaries(mode: str, plan: RatePlan, earliest: datetime) -> None:
    """Every plan switches off its superseded rates on 2026-07-01."""
    assert earliest < datetime(2026, 6, 30)
    prior = interval_cost(100, datetime(2026, 6, 30), 0, mode, 0, plan)
    current = interval_cost(100, datetime(2026, 7, 1), 0, mode, 0, plan)
    assert prior != current


# ---------------------------------------------------------------------------
# Phase 3: TOU and flat rate plan registry entries
# ---------------------------------------------------------------------------


def test_rate_plan_registry_contains_rate_5() -> None:
    plan = RATE_PLAN_REGISTRY.get(COST_MODE_RATE_5)
    assert plan is not None
    assert isinstance(plan, RatePlan)
    assert plan is RATE_5


def test_rate_plan_registry_contains_rate_7() -> None:
    plan = RATE_PLAN_REGISTRY.get(COST_MODE_RATE_7)
    assert plan is not None
    assert isinstance(plan, RatePlan)
    assert plan is RATE_7


def test_rate_plan_registry_contains_rate_2() -> None:
    plan = RATE_PLAN_REGISTRY.get(COST_MODE_RATE_2)
    assert plan is not None
    assert isinstance(plan, RatePlan)
    assert plan is RATE_2


def test_rate_plan_registry_has_all_six_modes() -> None:
    assert set(RATE_PLAN_REGISTRY.keys()) == {
        COST_MODE_RATE_8,
        COST_MODE_RATE_6,
        COST_MODE_RATE_5,
        COST_MODE_RATE_7,
        COST_MODE_RATE_2,
        COST_MODE_RATE_1,
    }


def test_build_cost_mode_choices_contains_new_rate_plans() -> None:
    choices = build_cost_mode_choices()
    assert COST_MODE_RATE_5 in choices
    assert COST_MODE_RATE_7 in choices
    assert COST_MODE_RATE_2 in choices


def test_build_cost_mode_choices_uses_library_name_for_new_plans() -> None:
    choices = build_cost_mode_choices()
    assert "Rate 5" in choices[COST_MODE_RATE_5]
    assert "Rate 7" in choices[COST_MODE_RATE_7]
    assert "Rate 2" in choices[COST_MODE_RATE_2]


# ---------------------------------------------------------------------------
# Phase 4: Gas rate plan registry and choices
# ---------------------------------------------------------------------------


def test_gas_rate_plan_registry_contains_rate_32s() -> None:
    plan = GAS_RATE_PLAN_REGISTRY.get(COST_MODE_RATE_32S)
    assert plan is not None
    assert isinstance(plan, RatePlan)
    assert plan is RATE_32S


def test_gas_rate_plan_registry_contains_rate_32v() -> None:
    plan = GAS_RATE_PLAN_REGISTRY.get(COST_MODE_RATE_32V)
    assert plan is not None
    assert isinstance(plan, RatePlan)
    assert plan is RATE_32V


def test_gas_rate_plan_registry_has_exactly_two_modes() -> None:
    assert set(GAS_RATE_PLAN_REGISTRY.keys()) == {
        COST_MODE_RATE_32S,
        COST_MODE_RATE_32V,
    }


def test_build_gas_cost_mode_choices_contains_expected_keys() -> None:
    choices = build_gas_cost_mode_choices()
    assert COST_MODE_NONE in choices
    assert COST_MODE_RATE_32S in choices
    assert COST_MODE_RATE_32V in choices


def test_build_gas_cost_mode_choices_none_is_first() -> None:
    choices = build_gas_cost_mode_choices()
    assert next(iter(choices)) == COST_MODE_NONE


def test_build_gas_cost_mode_choices_uses_library_plan_names() -> None:
    choices = build_gas_cost_mode_choices()
    assert "Rate 32S" in choices[COST_MODE_RATE_32S]
    assert "Rate 32V" in choices[COST_MODE_RATE_32V]


def test_build_gas_cost_mode_choices_excludes_electric_modes() -> None:
    """Gas choices must have EXACTLY 3 keys: none, rate_32s, rate_32v."""
    choices = build_gas_cost_mode_choices()
    assert set(choices.keys()) == {
        COST_MODE_NONE,
        COST_MODE_RATE_32S,
        COST_MODE_RATE_32V,
    }
    # Explicitly confirm electric-only modes are absent
    assert COST_MODE_RATE_8 not in choices
    assert COST_MODE_RATE_5 not in choices
    assert COST_MODE_FIXED not in choices


# ---------------------------------------------------------------------------
# Phase 6: build_cost_mode_choices explicit labels
# ---------------------------------------------------------------------------


def test_build_cost_mode_choices_has_eight_options() -> None:
    choices = build_cost_mode_choices()
    assert len(choices) == 8


def test_build_cost_mode_choices_rate7_has_energy_cost_only_note() -> None:
    choices = build_cost_mode_choices()
    assert "energy cost only" in choices[COST_MODE_RATE_7]


def test_build_cost_mode_choices_fixed_rate_label() -> None:
    choices = build_cost_mode_choices()
    assert "Fixed Rate" in choices[COST_MODE_FIXED]


def test_build_gas_cost_mode_choices_has_three_options() -> None:
    choices = build_gas_cost_mode_choices()
    assert len(choices) == 3


def test_build_gas_cost_mode_choices_exact_labels() -> None:
    """Gas labels are the library plan names."""
    choices = build_gas_cost_mode_choices()
    assert choices[COST_MODE_NONE] == "None (no cost calculation)"
    assert choices[COST_MODE_RATE_32S] == RATE_32S.name
    assert choices[COST_MODE_RATE_32V] == RATE_32V.name


def test_build_gas_cost_mode_choices_order() -> None:
    """Gas choices must appear in order: none, rate_32s, rate_32v."""
    choices = build_gas_cost_mode_choices()
    keys = list(choices)
    assert keys == [COST_MODE_NONE, COST_MODE_RATE_32S, COST_MODE_RATE_32V]


def test_build_cost_mode_choices_full_ordering() -> None:
    """Electric choices must appear in defined UI order: none, rate_8, rate_6, rate_5, rate_7, rate_2, rate_1, fixed."""
    choices = build_cost_mode_choices()
    keys = list(choices)
    assert keys == [
        COST_MODE_NONE,
        COST_MODE_RATE_8,
        COST_MODE_RATE_6,
        COST_MODE_RATE_5,
        COST_MODE_RATE_7,
        COST_MODE_RATE_2,
        COST_MODE_RATE_1,
        COST_MODE_FIXED,
    ]


# ---------------------------------------------------------------------------
# Season boundaries (tariff: "Summer (Billing Month May-September)")
# ---------------------------------------------------------------------------

# The published rate schedules for Rates 5, 6, 7 and 8 all print
# "Summer (Billing Month May-September)" / "Winter (Billing Month October-April)".
# Both seasons share the same first-800 kWh price, so a wrong month mapping is
# invisible below the boundary and only misprices usage above it -- which is
# why this is pinned explicitly rather than left to the tiered-cost tests.
_SUMMER_MONTHS = [5, 6, 7, 8, 9]
_WINTER_MONTHS = [1, 2, 3, 4, 10, 11, 12]

# RATE_8 current period (2026-07-01 onward), over-800 kWh tier.
_RATE_8_SUMMER_OVER = 0.17442
_RATE_8_WINTER_OVER = 0.15253


@pytest.mark.parametrize("month", _SUMMER_MONTHS)
def test_summer_months_use_summer_over_tier(month: int) -> None:
    """May through September price the over-800 tier at the summer rate."""
    # 2027 keeps every month inside RATE_8's current period.
    when = datetime(2027, month, 15)
    result = interval_cost(100, when, 800_000, COST_MODE_RATE_8, 0, RATE_8)
    assert result == pytest.approx(100 * _RATE_8_SUMMER_OVER / 1000), month


@pytest.mark.parametrize("month", _WINTER_MONTHS)
def test_winter_months_use_winter_over_tier(month: int) -> None:
    """October through April price the over-800 tier at the winter rate."""
    when = datetime(2027, month, 15)
    result = interval_cost(100, when, 800_000, COST_MODE_RATE_8, 0, RATE_8)
    assert result == pytest.approx(100 * _RATE_8_WINTER_OVER / 1000), month


def test_may_is_summer_not_winter() -> None:
    """Explicit guard on the contested boundary: May is summer, April is winter.

    The dominion-sc-power docs previously said summer began in June; the tariff
    PDFs say May. If someone "fixes" the month range to match the old docs, this
    fails rather than silently underpricing every May above 800 kWh.
    """
    may = interval_cost(100, datetime(2027, 5, 15), 800_000, COST_MODE_RATE_8, 0, RATE_8)
    april = interval_cost(100, datetime(2027, 4, 15), 800_000, COST_MODE_RATE_8, 0, RATE_8)
    assert may > april
    assert may == pytest.approx(100 * _RATE_8_SUMMER_OVER / 1000)
    assert april == pytest.approx(100 * _RATE_8_WINTER_OVER / 1000)
