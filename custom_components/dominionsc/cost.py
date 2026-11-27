"""
Pure cost-calculation helpers.

These functions compute per-interval cost from usage data and integration
options. They carry no Home Assistant dependency and are separated from the
coordinator so they can be reasoned about and tested in isolation.

Call chain
----------
:func:`_resolve_cost_config` is called once per statistics operation to
unpack the coordinator's options dict into typed values, avoiding repeated
``dict.get()`` calls with defaults scattered across the codebase.

:func:`_calculate_cost_for_wh` is then called once per usage interval inside
:func:`~.aggregation.aggregate_hourly_data` to compute the cost for that
single interval.

Backward compatibility: coordinator.py re-exports these names, so existing
imports of ``from ...coordinator import _calculate_cost_for_wh`` (etc.)
continue to resolve. See docs/REFACTOR_PLAN.md Phase 2.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from dominionsc import (
    Commodity,
    DemandCharge,
    FlatUsageCharge,
    RatePlan,
    TieredUsageCharge,
    TimeOfUseCharge,
    get_rate_plan_for_date,
    get_rate_plan_history,
    get_time_of_use_rate,
    season_for,
)
from dominionsc.time_of_use import LOCAL_TIMEZONE

from .const import (
    CONF_COST_MODE,
    CONF_FIXED_RATE,
    CONF_GAS_COST_MODE,
    COST_MODE_FIXED,
    COST_MODE_NONE,
    COST_MODE_RATE_8,
    DEFAULT_FIXED_RATE,
)
from .rates import GAS_RATE_PLAN_REGISTRY, RATE_PLAN_REGISTRY

_LOGGER = logging.getLogger(__name__)


def _utility_local_date(when: datetime) -> date:
    """
    Return *when*'s calendar date in the utility's timezone.

    Tariff dates and seasons are local to the service territory, which the
    library defines (``dominionsc.time_of_use.LOCAL_TIMEZONE``). A naive
    value is read as already local, matching ``get_time_of_use_rate``.
    """
    if when.tzinfo is None:
        return when.date()
    return when.astimezone(LOCAL_TIMEZONE).date()


def _resolve_cost_config(
    options: Mapping[str, Any],
) -> tuple[str, float, RatePlan | None]:
    """
    Unpack cost configuration from an options dict with safe defaults.

    Centralizes the options-→-typed-values conversion so every part of the
    codebase that needs cost config gets identical defaults.

    Args:
        options: The config entry's ``options`` dict (``entry.options``).

    Returns:
        A 3-tuple:
        - ``cost_mode`` (str): one of the ``COST_MODE_*`` constants. Defaults
          to ``COST_MODE_RATE_8`` when no mode is stored (first-run behavior
          before the user has gone through the options flow).
        - ``fixed_rate`` (float): the user-supplied $/kWh rate. Defaults to
          ``DEFAULT_FIXED_RATE``. Only relevant when ``cost_mode`` is
          ``COST_MODE_FIXED``.
        - ``rate_plan`` (:class:`dominionsc.RatePlan` | ``None``):
          the library rate plan for tiered/flat modes, or ``None`` for
          ``COST_MODE_NONE`` and ``COST_MODE_FIXED``. When ``None`` is returned
          for an unknown tiered mode key, ``_calculate_cost_for_wh`` will return
          0.0 for all intervals (safe fallback).

    """
    cost_mode = options.get(CONF_COST_MODE, COST_MODE_RATE_8)
    fixed_rate: float = options.get(CONF_FIXED_RATE, DEFAULT_FIXED_RATE)
    rate_plan: RatePlan | None = RATE_PLAN_REGISTRY.get(cost_mode)
    return cost_mode, fixed_rate, rate_plan


def _calculate_tiered_cost(
    interval_wh: float,
    interval_dt: datetime,
    cumulative_wh_before: float,
    rate_plan: RatePlan,
) -> float:
    """
    Calculate cost for a single Wh interval under a ``TieredUsageCharge``.

    Walks the rate plan's charges to find the ``TieredUsageCharge``, selects
    the correct season's tiers, and handles the case where cumulative usage
    straddles the tier boundary within this single interval.

    Args:
        interval_wh:       Wh consumed in this interval.
        interval_dt:       Start timestamp of the interval; its local date picks
                           the season via ``dominionsc.season_for``.
        cumulative_wh_before: Total Wh consumed before this interval in the
                           current billing cycle. Used for tier-boundary splits.
        rate_plan:         Library :class:`~dominionsc.RatePlan` containing the
                           ``TieredUsageCharge`` to apply.

    Returns:
        Cost in dollars, or 0.0 if no ``TieredUsageCharge`` is found.

    """
    for charge in rate_plan.charges:
        if not isinstance(charge, TieredUsageCharge):
            continue

        tiers = charge.tiers_by_season[season_for(_utility_local_date(interval_dt))]
        # tiers[0] is the lower tier (upper_bound is the boundary in kWh);
        # tiers[1] is the upper tier (upper_bound is None = unbounded).
        upper_bound: Decimal | None = tiers[0].upper_bound
        assert upper_bound is not None  # lower tier is always bounded
        boundary_wh = float(upper_bound) * 1000  # kWh → Wh
        rate_under = float(tiers[0].price_per_unit) / 1000  # $/kWh → $/Wh
        rate_over = float(tiers[1].price_per_unit) / 1000

        cumulative_after = cumulative_wh_before + interval_wh

        if cumulative_after <= boundary_wh:
            return interval_wh * rate_under
        if cumulative_wh_before >= boundary_wh:
            return interval_wh * rate_over

        # Interval straddles the boundary — split into two portions.
        wh_under = boundary_wh - cumulative_wh_before
        wh_over = interval_wh - wh_under
        return wh_under * rate_under + wh_over * rate_over

    return 0.0


def _rate_plan_is_tiered(rate_plan: RatePlan) -> bool:
    """Return True if *rate_plan* contains a ``TieredUsageCharge``."""
    return any(isinstance(c, TieredUsageCharge) for c in rate_plan.charges)


def _rate_plan_is_tou(rate_plan: RatePlan) -> bool:
    """Return True if *rate_plan* contains a ``TimeOfUseCharge``."""
    return any(isinstance(c, TimeOfUseCharge) for c in rate_plan.charges)


def _rate_plan_has_demand(rate_plan: RatePlan) -> bool:
    """Return True if *rate_plan* contains a ``DemandCharge``."""
    return any(isinstance(c, DemandCharge) for c in rate_plan.charges)


def _rate_plan_is_flat(rate_plan: RatePlan) -> bool:
    """Return True if *rate_plan* has a ``FlatUsageCharge`` (Rate 2 or gas plans)."""
    return any(isinstance(c, FlatUsageCharge) for c in rate_plan.charges)


def _calculate_flat_cost(
    interval_usage: float,
    rate_plan: RatePlan,
) -> float:
    """
    Calculate cost for a single interval under a ``FlatUsageCharge``.

    Handles both gas rates (Rate 32S, Rate 32V) and flat electric rates (Rate 2).
    The ``interval_usage`` argument is interpreted differently by commodity:

    - **Gas** (``Commodity.GAS``): ``interval_usage`` is in **ft³**. Converted to
      therms by dividing by 100 before multiplying by the $/therm charge.
    - **Electric** (``Commodity.ELECTRICITY``): ``interval_usage`` is in **Wh**.
      Converted to kWh by dividing by 1000 before multiplying by the $/kWh charge.

    Args:
        interval_usage: Wh consumed (electric) or ft³ consumed (gas) in this interval.
        rate_plan:      Library :class:`~dominionsc.RatePlan` containing the
                        ``FlatUsageCharge`` to apply.

    Returns:
        Cost in dollars, or 0.0 if no ``FlatUsageCharge`` is found.

    """
    for charge in rate_plan.charges:
        if not isinstance(charge, FlatUsageCharge):
            continue
        if rate_plan.commodity == Commodity.GAS:
            # interval_usage is in ft³; 1 therm = 100 ft³
            therms = interval_usage / 100.0
            return therms * float(charge.price_per_unit)
        # Electric flat rate (Rate 2): interval_usage is in Wh
        kwh = interval_usage / 1000.0
        return kwh * float(charge.price_per_unit)
    return 0.0


def _resolve_gas_cost_config(
    options: Mapping[str, Any],
) -> tuple[str, RatePlan | None]:
    """
    Unpack gas cost configuration from an options dict with safe defaults.

    Analogous to :func:`_resolve_cost_config` but for gas accounts.

    Args:
        options: The config entry's ``options`` dict (``entry.options``).

    Returns:
        A 2-tuple:
        - ``gas_cost_mode`` (str): one of ``COST_MODE_NONE``, ``COST_MODE_RATE_32S``,
          or ``COST_MODE_RATE_32V``. Defaults to ``COST_MODE_NONE`` when no mode
          is stored (no gas cost calculation by default).
        - ``gas_rate_plan`` (:class:`dominionsc.RatePlan` | ``None``):
          the library rate plan for the selected gas mode, or ``None`` for
          ``COST_MODE_NONE`` or an unrecognized key.

    """
    gas_cost_mode: Any = options.get(CONF_GAS_COST_MODE, COST_MODE_NONE)
    gas_rate_plan: RatePlan | None = GAS_RATE_PLAN_REGISTRY.get(gas_cost_mode)
    return gas_cost_mode, gas_rate_plan


def _calculate_tou_cost(
    interval_wh: float,
    interval_dt: datetime,
    rate_plan: RatePlan,
) -> float:
    """
    Calculate cost for a single Wh interval under a ``TimeOfUseCharge``.

    The period and price come from ``dominionsc.get_time_of_use_rate``, which
    owns the season, the clock windows, and each period's weekday and holiday
    rules. *rate_plan* must be the tariff period in effect at *interval_dt*.

    Demand charges (``DemandCharge``) on Rate 7 cannot be computed from
    per-interval data and are silently skipped. A DEBUG log is emitted once
    per call so that this omission is visible in trace-level logs.

    Args:
        interval_wh:  Wh consumed in this interval.
        interval_dt:  Start timestamp. Aware values are converted to the
                      utility's local time; naive values are read as local.
        rate_plan:    Library :class:`~dominionsc.RatePlan` containing the
                      ``TimeOfUseCharge`` to apply.

    Returns:
        Cost in dollars, or 0.0 when the library cannot price the moment
        (no ``TimeOfUseCharge``, no matching or fallback period, or outside
        the plan's effective dates).

    """
    if _rate_plan_has_demand(rate_plan):
        _LOGGER.debug(
            "Rate plan '%s' includes a demand charge that cannot be calculated from interval data — skipping demand component.",
            rate_plan.code,
        )

    try:
        rate = get_time_of_use_rate(rate_plan, interval_dt)
    except ValueError as err:
        _LOGGER.debug("No time-of-use rate for %s at %s: %s", rate_plan.code, interval_dt, err)
        return 0.0
    return interval_wh * float(rate.price_per_kwh) / 1000


def _calculate_plan_cost(
    interval_wh: float,
    interval_dt: datetime,
    cumulative_wh_before: float,
    rate_plan: RatePlan,
) -> float:
    """Dispatch to the tiered, TOU, or flat calculator for *rate_plan*."""
    if _rate_plan_is_tiered(rate_plan):
        return _calculate_tiered_cost(interval_wh, interval_dt, cumulative_wh_before, rate_plan)
    if _rate_plan_is_tou(rate_plan):
        return _calculate_tou_cost(interval_wh, interval_dt, rate_plan)
    if _rate_plan_is_flat(rate_plan):
        return _calculate_flat_cost(interval_wh, rate_plan)
    return 0.0


def _calculate_cost_for_wh(
    interval_wh: float,
    interval_dt: datetime,
    cumulative_wh_before: float,
    cost_mode: str,
    fixed_rate: float,
    rate_plan: RatePlan | None,
) -> float:
    """
    Calculate the cost for a single Wh interval under the given cost mode.

    This is the innermost cost calculation function. It is called once for
    every usage interval (typically 15 minutes) that is being inserted into
    statistics. The caller is responsible for maintaining the
    ``cumulative_wh_before`` counter, which is reset to 0 at each billing
    cycle boundary for tiered-rate modes.

    Decision tree:
        1. ``COST_MODE_NONE``  → always returns 0.0.
        2. ``COST_MODE_FIXED`` → flat multiplication: Wh x (rate_$/kWh / 1000).
        3. Known rate plan    → asks the library for the plan in effect on the
           interval's date (``dominionsc.get_rate_plan_for_date``), which may be
           a superseded tariff period, then dispatches to
           :func:`_calculate_tiered_cost` (tiered plans),
           :func:`_calculate_tou_cost` (TOU plans), or
           :func:`_calculate_flat_cost` (flat plans — Rate 2 electric, Rate 32S/32V
           gas). For gas plans ``interval_wh`` carries ft³, not Wh; the unit
           conversion is handled inside :func:`_calculate_flat_cost`.
           Intervals before all known rate periods return 0.0.
        4. Unknown mode (``rate_plan`` is ``None``) → 0.0 (safe fallback).

    Args:
        interval_wh:          Wh consumed in this single usage interval.
        interval_dt:          Start timestamp of the interval, used to:
                              (a) determine summer vs. winter season for tiered
                              rates, and (b) compare against the rate plan's
                              effective date.
        cumulative_wh_before: Total Wh consumed **before** this interval in
                              the current billing cycle. Required for correct
                              tier-boundary calculations. Pass 0.0 for
                              fixed-rate or no-cost modes (it is ignored).
        cost_mode:            One of the ``COST_MODE_*`` string constants from
                              :mod:`.const`.
        fixed_rate:           User-supplied rate in $/kWh. Only used when
                              ``cost_mode == COST_MODE_FIXED``.
        rate_plan:            :class:`~dominionsc.RatePlan` for tiered modes,
                              or ``None`` for fixed/none modes. Passing ``None``
                              for a tiered mode produces 0.0 cost.

    Returns:
        Cost in dollars for this interval. Always >= 0.0.

    """
    if cost_mode == COST_MODE_NONE:
        return 0.0

    if cost_mode == COST_MODE_FIXED:
        # Convert: Wh x ($/kWh ÷ 1000 Wh/kWh) = $
        return interval_wh * (fixed_rate / 1000)

    if rate_plan is not None:
        # The library knows every tariff period for this plan; pick the one in
        # effect on the interval's date (superseded periods included).
        interval_date = _utility_local_date(interval_dt)
        if get_rate_plan_history(rate_plan.code):
            plan_for_date: RatePlan | None = get_rate_plan_for_date(rate_plan.code, interval_date)
        else:
            # Plan is not in the library catalog: price it as given once in effect.
            plan_for_date: RatePlan | None = rate_plan if interval_date >= rate_plan.effective_from else None
        if plan_for_date is not None:
            return _calculate_plan_cost(interval_wh, interval_dt, cumulative_wh_before, plan_for_date)

    # Interval predates all known rate periods, or cost_mode/rate_plan is
    # unrecognized — produce no cost rather than raising.
    return 0.0
