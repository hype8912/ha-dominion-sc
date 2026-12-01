"""
Unit tests for cost configuration and interval pricing (`custom_components.dominionsc.cost`).

Tariff pricing itself (tiers, seasons, time-of-use windows, tariff periods,
unit conversion) is tested in the dominion-sc-power library. These tests cover
what the integration owns: mapping options to a cost mode, choosing the meter
unit, and routing each mode through :class:`IntervalCostCalculator`. Pinned
prices per plan and tariff period are in test_rates.py.
"""

from datetime import date, datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from dominionsc import (
    DEFAULT_THERMS_PER_CCF,
    RATE_5,
    RATE_8,
    RATE_32S,
    RATE_32V,
    BillingCycle,
    MeterUnit,
    price_usage,
)

from custom_components.dominionsc.const import (
    CONF_COST_MODE,
    CONF_FIXED_RATE,
    CONF_GAS_COST_MODE,
    COST_MODE_FIXED,
    COST_MODE_NONE,
    COST_MODE_RATE_5,
    COST_MODE_RATE_8,
    COST_MODE_RATE_32S,
    COST_MODE_RATE_32V,
    DOMAIN,
)
from custom_components.dominionsc.coordinator import _build_statistic_ids
from custom_components.dominionsc.cost import (
    IntervalCostCalculator,
    _resolve_cost_config,
    _resolve_gas_cost_config,
    meter_unit_for,
)
from custom_components.dominionsc.rates import default_fixed_rate

_ET = ZoneInfo("America/New_York")
_WH = MeterUnit.WATT_HOUR


def _library_cost(when: datetime, quantity: float, before: float = 0) -> float:
    """Rate 8 cost straight from the library, for comparison."""
    cost = price_usage(RATE_8, when, quantity, _WH, cycle_usage_before=before)
    assert cost is not None
    return float(cost.amount)


# ---------------------------------------------------------------------------
# Options → cost config
# ---------------------------------------------------------------------------


def test_resolve_cost_config_fixed_rate_defaults_to_library_price() -> None:
    _, fixed_rate, _ = _resolve_cost_config({CONF_COST_MODE: COST_MODE_FIXED})
    assert fixed_rate == default_fixed_rate()


def test_resolve_cost_config_keeps_stored_fixed_rate() -> None:
    _, fixed_rate, _ = _resolve_cost_config({CONF_COST_MODE: COST_MODE_FIXED, CONF_FIXED_RATE: 0.0})
    assert fixed_rate == 0.0


def test_resolve_gas_cost_config_default_none() -> None:
    assert _resolve_gas_cost_config({}) == (COST_MODE_NONE, None)


@pytest.mark.parametrize(("mode", "plan"), [(COST_MODE_RATE_32S, RATE_32S), (COST_MODE_RATE_32V, RATE_32V)])
def test_resolve_gas_cost_config_plans(mode: str, plan: object) -> None:
    gas_mode, gas_plan = _resolve_gas_cost_config({CONF_GAS_COST_MODE: mode})
    assert gas_mode == mode
    assert gas_plan is plan


def test_gas_cost_statistic_id_distinct_from_electric() -> None:
    """Gas and electric cost IDs are distinct for the same service address."""
    _, electric_cost_id, _ = _build_statistic_ids("123 Main St", "ELECTRIC")
    _, gas_cost_id, _ = _build_statistic_ids("123 Main St", "GAS")
    assert gas_cost_id == f"{DOMAIN}:123_main_st_gas_energy_cost"
    assert electric_cost_id == f"{DOMAIN}:123_main_st_electric_energy_cost"


@pytest.mark.parametrize(
    ("account", "unit"),
    [("ELECTRIC", MeterUnit.WATT_HOUR), ("GAS", MeterUnit.CUBIC_FOOT)],
)
def test_meter_unit_for(account: str, unit: MeterUnit) -> None:
    assert meter_unit_for(account) is unit


# ---------------------------------------------------------------------------
# IntervalCostCalculator: cost modes
# ---------------------------------------------------------------------------


def test_none_mode_prices_zero_even_with_plan() -> None:
    calculator = IntervalCostCalculator(COST_MODE_NONE, 0.15, RATE_8, _WH)
    assert calculator.price(datetime(2026, 8, 1, tzinfo=_ET), 1000) == 0.0


def test_fixed_mode_prices_wh_at_dollars_per_kwh() -> None:
    calculator = IntervalCostCalculator(COST_MODE_FIXED, 0.15, None, _WH)
    calculator.observe(datetime(2026, 8, 1, tzinfo=_ET), 900_000)  # no tiers: ignored
    assert calculator.price(datetime(2026, 8, 1, 1, tzinfo=_ET), 1000) == pytest.approx(0.15)


def test_plan_mode_without_plan_prices_zero() -> None:
    """An unknown cost-mode key resolves to no plan and prices nothing."""
    calculator = IntervalCostCalculator("no_such_rate", 0.0, None, _WH)
    calculator.observe(datetime(2026, 8, 1, tzinfo=_ET), 100)
    assert calculator.price(datetime(2026, 8, 1, 1, tzinfo=_ET), 100) == 0.0


def test_before_earliest_tariff_period_prices_zero() -> None:
    calculator = IntervalCostCalculator(COST_MODE_RATE_8, 0.0, RATE_8, _WH)
    assert calculator.price(datetime(2025, 7, 1, tzinfo=_ET), 100) == 0.0


def test_unpriceable_moment_prices_zero() -> None:
    calculator = IntervalCostCalculator(COST_MODE_RATE_5, 0.0, RATE_5, _WH)
    with patch("custom_components.dominionsc.cost.UsagePricer.price", return_value=None):
        assert calculator.price(datetime(2026, 8, 1, tzinfo=_ET), 100) == 0.0


# ---------------------------------------------------------------------------
# IntervalCostCalculator: delegation to the library
# ---------------------------------------------------------------------------


def test_tiered_straddle_matches_library() -> None:
    when = datetime(2026, 8, 1, 12, tzinfo=_ET)
    calculator = IntervalCostCalculator(COST_MODE_RATE_8, 0.0, RATE_8, _WH)
    calculator.observe(when, 799_000)
    assert calculator.price(when, 2000) == pytest.approx(_library_cost(when, 2000, before=799_000))


def test_observed_usage_moves_later_reads_to_upper_tier() -> None:
    when = datetime(2026, 8, 1, 12, tzinfo=_ET)
    calculator = IntervalCostCalculator(COST_MODE_RATE_8, 0.0, RATE_8, _WH)
    calculator.observe(when, 900_000)
    upper = calculator.price(when, 1000)
    assert upper == pytest.approx(1000 * 0.17442 / 1000)  # Rate 8 summer over-800 kWh
    assert upper != pytest.approx(_library_cost(when, 1000))


def test_new_billing_cycle_resets_tier_usage() -> None:
    cycles = (
        BillingCycle(date(2026, 7, 1), date(2026, 7, 31)),
        BillingCycle(date(2026, 8, 1), date(2026, 8, 31)),
    )
    calculator = IntervalCostCalculator(COST_MODE_RATE_8, 0.0, RATE_8, _WH, cycles)
    calculator.observe(datetime(2026, 7, 31, 12, tzinfo=_ET), 900_000)
    when = datetime(2026, 8, 1, 12, tzinfo=_ET)
    assert calculator.price(when, 1000) == pytest.approx(_library_cost(when, 1000))


def test_time_of_use_matches_library() -> None:
    when = datetime(2026, 7, 15, 17, tzinfo=_ET)  # summer weekday on-peak
    expected = price_usage(RATE_5, when, 1000, _WH)
    assert expected is not None
    calculator = IntervalCostCalculator(COST_MODE_RATE_5, 0.0, RATE_5, _WH)
    assert calculator.price(when, 1000) == pytest.approx(float(expected.amount))


def test_gas_converts_cubic_feet_with_library_heat_content() -> None:
    """100 ft³ is 1 CCF = 1.038 therms at the library's default heat content."""
    calculator = IntervalCostCalculator(COST_MODE_RATE_32S, 0.0, RATE_32S, MeterUnit.CUBIC_FOOT)
    result = calculator.price(datetime(2026, 9, 1, tzinfo=_ET), 100.0)
    assert result == pytest.approx(2.04149 * float(DEFAULT_THERMS_PER_CCF))
