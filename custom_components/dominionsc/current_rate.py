"""
Pure "what is the rate right now?" helpers.

Given the selected plan, the current time and the usage accumulated in the
billing cycle so far, :func:`resolve_current_rate` returns the price per unit
in effect. The tariff period, season, tier and time-of-use period all come
from :func:`dominionsc.rate_at`; this module only maps the library's
:class:`~dominionsc.RateQuote` onto sensor attributes. No Home Assistant
dependency.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from dominionsc import RatePlan, rate_at, season_for, utility_local_date

from .const import COST_MODE_FIXED, COST_MODE_NONE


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


def resolve_current_rate(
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
        plan, or a moment the library cannot price.

    """
    if cost_mode == COST_MODE_NONE:
        return None
    if cost_mode == COST_MODE_FIXED:
        return CurrentRate(fixed_rate, {"plan": "Fixed Rate"})
    if rate_plan is None:
        return None

    quote = rate_at(rate_plan, now, cycle_usage)
    if quote is None:
        return None

    # The season is a calendar fact, so it is reported for every plan, flat ones
    # included (the quote only carries it for plans whose price depends on it).
    season = quote.season if quote.season is not None else season_for(utility_local_date(now))
    attrs: dict[str, Any] = {"plan": quote.plan.name, "plan_code": quote.plan.code, "season": season.value}
    if quote.period is not None:
        attrs["period"] = quote.period
    if quote.tier is not None:
        attrs["tier"] = quote.tier
        attrs["tier_upper_bound"] = None if quote.tier_upper_bound is None else float(quote.tier_upper_bound)
        attrs["tier_usage_known"] = cycle_usage is not None
        if cycle_usage is not None:
            attrs["cycle_usage"] = round(cycle_usage, 3)
    return CurrentRate(float(quote.price_per_unit), attrs)
