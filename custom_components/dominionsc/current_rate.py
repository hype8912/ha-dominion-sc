"""
Pure "what is the rate right now?" helpers.

Given the selected plan, the current local time and the usage accumulated in
the billing cycle so far, :func:`resolve_current_rate` returns the price per
unit in effect. Like the interval pricing in :mod:`.cost`, every season,
tariff period and time-of-use decision comes from the ``dominionsc`` library;
this module only answers a point-in-time question instead of pricing
consumption. No Home Assistant dependency.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from dominionsc import (
    FlatUsageCharge,
    RatePlan,
    Season,
    TieredUsageCharge,
    TimeOfUseCharge,
    get_rate_plan_for_date,
    get_rate_plan_history,
    get_time_of_use_rate,
    season_for,
)

from .const import COST_MODE_FIXED, COST_MODE_NONE
from .cost import _utility_local_date

if TYPE_CHECKING:
    from collections.abc import Mapping


@dataclass(frozen=True)
class CurrentRate:
    """
    The price in effect at a moment in time.

    Attributes:
        price:      Dollars per unit (kWh for electric, therm for gas).
        attributes: Extra context for the sensor (plan name, season, tier or
                    TOU period) -- only keys that apply to the plan type.

    """

    price: float
    attributes: dict[str, Any] = field(default_factory=dict)


def _plan_in_effect(rate_plan: RatePlan, on: datetime) -> RatePlan | None:
    """Return the tariff period of *rate_plan* in effect on *on*'s local date."""
    day = _utility_local_date(on)
    if get_rate_plan_history(rate_plan.code):
        return get_rate_plan_for_date(rate_plan.code, day)
    return rate_plan if day >= rate_plan.effective_from else None


def resolve_current_rate(  # noqa: PLR0911 -- guard clauses read best as early returns
    cost_mode: str,
    fixed_rate: float,
    rate_plan: RatePlan | None,
    now: datetime,
    cycle_usage: float | None,
) -> CurrentRate | None:
    """
    Return the rate in effect at *now*, or ``None`` when there isn't one.

    Args:
        cost_mode:   The ``COST_MODE_*`` key selected in the options flow.
        fixed_rate:  User-entered $/kWh, used only for ``COST_MODE_FIXED``.
        rate_plan:   Library plan for *cost_mode* (``None`` for none/fixed).
        now:         Timezone-aware current time.
        cycle_usage: Usage so far this billing cycle, in the plan's unit
                     (kWh / therm). ``None`` when unknown; tiered plans then
                     report the first tier and flag ``tier_usage_known: False``.

    Returns:
        A :class:`CurrentRate`, or ``None`` for ``COST_MODE_NONE``, an unknown
        plan, or a date outside every known tariff period.

    """
    if cost_mode == COST_MODE_NONE:
        return None
    if cost_mode == COST_MODE_FIXED:
        return CurrentRate(fixed_rate, {"plan": "Fixed Rate"})
    if rate_plan is None:
        return None

    plan = _plan_in_effect(rate_plan, now)
    if plan is None:
        return None

    season = season_for(_utility_local_date(now))
    base: dict[str, Any] = {"plan": plan.name, "plan_code": plan.code, "season": season.value}

    for charge in plan.charges:
        if isinstance(charge, TieredUsageCharge):
            return _tiered(charge, season, cycle_usage, base)
        if isinstance(charge, TimeOfUseCharge):
            return _time_of_use(plan, now, base)
        if isinstance(charge, FlatUsageCharge):
            return CurrentRate(float(charge.price_per_unit), base)
    return None


def _tiered(
    charge: TieredUsageCharge,
    season: Season,
    cycle_usage: float | None,
    base: Mapping[str, Any],
) -> CurrentRate:
    tiers = charge.tiers_by_season[season]
    usage = cycle_usage or 0.0
    # Each tier's upper_bound is a cumulative threshold; the last is unbounded.
    chosen = next((t for t in tiers if t.upper_bound is None or usage < float(t.upper_bound)), tiers[-1])
    attrs = {
        **base,
        "tier": chosen.name,
        "tier_upper_bound": None if chosen.upper_bound is None else float(chosen.upper_bound),
        "tier_usage_known": cycle_usage is not None,
    }
    if cycle_usage is not None:
        attrs["cycle_usage"] = round(cycle_usage, 3)
    return CurrentRate(float(chosen.price_per_unit), attrs)


def _time_of_use(
    plan: RatePlan,
    now: datetime,
    base: Mapping[str, Any],
) -> CurrentRate | None:
    """Ask the library for the TOU period at *now*; ``None`` if it can't price it."""
    try:
        rate = get_time_of_use_rate(plan, now)
    except ValueError:
        return None
    return CurrentRate(float(rate.price_per_kwh), {**base, "period": rate.period})
