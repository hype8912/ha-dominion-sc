"""
Time-of-use cost for solar (net-metered) electric accounts, the way the bills compute it.

Import and export are netted within each time-of-use period over a billing cycle. A period
that ends the cycle with surplus export is handled as observed on real bills:

- tariffs before July 2026: the surplus kWh carry over to the same period of the next cycle;
- from July 2026: the surplus is credited at the avoided-cost price.

Both rules are reverse-engineered from bills (the second from a single one). The basic and
other fixed charges are spread over the hours of the cycle.

No Home Assistant dependency.
"""

from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import date, datetime
from typing import Final

from dominionsc import BillingCycle, DailyCharge, MonthlyCharge, RatePlan, get_time_of_use_rate
from dominionsc.rates import resolve_plan_for

# Cycles ending on or after this date credit surplus export instead of carrying it over.
SURPLUS_CREDIT_FROM: Final = date(2026, 7, 1)
# "Solar Choice Excess Credit" price per kWh, from the November 2026 bill.
SURPLUS_CREDIT_PER_KWH: Final = 0.03511


def net_billing_costs(
    hours: Iterable[tuple[datetime, float]],
    plan: RatePlan,
    cycles: Sequence[BillingCycle],
) -> list[tuple[datetime, float]]:
    """
    Return the cost of each hour, which is negative when export earns money back.

    Args:
        hours:  ``(local hour start, net kWh)`` in time order; export is negative.
        plan:   A time-of-use plan. Each hour uses the tariff in effect on its date.
        cycles: Billing cycles covering every hour.

    Hours with no tariff or billing cycle are left out.

    """
    carried: dict[str, float] = {}
    net: defaultdict[str, float] = defaultdict(float)
    cycle: BillingCycle | None = None
    costs: list[tuple[datetime, float]] = []

    for when, kwh in hours:
        day = when.date()
        if cycle is None or not cycle.contains(day):
            if cycle is not None:
                keep = cycle.end < SURPLUS_CREDIT_FROM
                carried = {period: min(total, 0.0) for period, total in net.items()} if keep else {}
            cycle = next((c for c in cycles if c.contains(day)), None)
            net = defaultdict(float, carried)
        tariff = resolve_plan_for(plan, when)
        if cycle is None or tariff is None:
            continue

        rate = get_time_of_use_rate(tariff, when)
        before = net[rate.period]
        after = net[rate.period] = before + kwh
        credit = SURPLUS_CREDIT_PER_KWH if cycle.end >= SURPLUS_CREDIT_FROM else 0.0
        cost = (max(after, 0.0) - max(before, 0.0)) * float(rate.price_per_kwh)
        cost += (min(after, 0.0) - min(before, 0.0)) * credit

        days = (cycle.end - cycle.start).days + 1
        for charge in tariff.charges:
            if isinstance(charge, DailyCharge):
                cost += float(charge.amount) / 24
            elif isinstance(charge, MonthlyCharge):
                cost += float(charge.amount) / (days * 24)
        costs.append((when, cost))

    return costs
