"""
Pure hourly-aggregation logic.

:func:`aggregate_hourly_data` is the core of the statistics-insertion pipeline.
It takes raw usage-read intervals from the Dominion API and produces two
dictionaries keyed by hour:

- ``hourly_consumption`` — consumption in each clock hour (Wh for electric,
  ft³ for gas).
- ``hourly_cost``        — USD cost for each clock hour (empty when the
  statistic has no cost series).

The function is a **pure function** — no Home Assistant dependency, no recorder
calls, no coordinator ``self``. Every input it needs is passed explicitly. This
makes it straightforward to unit-test with synthetic data.

Key behaviors
--------------
**Pricing**
    Each interval is priced by :class:`~.cost.IntervalCostCalculator`, which
    hands rate plans to the library's ``UsagePricer``. For a rate plan the
    billing cycles are estimated from the forecast with
    ``dominionsc.estimate_billing_cycles`` so tiered plans reset at each cycle.

**Skipping already-recorded hours**
    When called from the incremental-update path, ``existing_hours`` contains the
    set of hour timestamps already present in the HA recorder. Intervals whose
    hour bucket is in this set are not re-emitted, but they are still counted
    toward cycle-to-date usage so later tier splits stay correct.

**Cost start date gate**
    When the user enables extended consumption backfill but NOT extended cost
    backfill, ``cost_start_date`` is set to the start of the current billing
    cycle. Intervals before that date contribute to consumption statistics but
    produce no cost row.

The coordinator retains a thin ``_aggregate_hourly_data`` wrapper method that
resolves cost config from its options and delegates here.
"""

import logging
from datetime import date, datetime

from dominionsc import BillingCycle, Forecast, RatePlan, estimate_billing_cycles

from .cost import IntervalCostCalculator, meter_unit_for
from .models import DominionSCStatisticMetadata

_LOGGER = logging.getLogger(__name__)


def aggregate_hourly_data(
    usage_reads: list,
    metadata: DominionSCStatisticMetadata,
    forecast: Forecast | None,
    start_date: date,
    cost_mode: str,
    fixed_rate: float,
    rate_plan: RatePlan | None,
    cost_start_date: date | None = None,
    existing_hours: set[datetime] | None = None,
) -> tuple[dict[datetime, float], dict[datetime, float]]:
    """
    Aggregate usage-read intervals into hourly consumption and cost buckets.

    Args:
        usage_reads:    Raw interval objects from the Dominion API. Each must
                        have ``.start_time`` (datetime) and ``.consumption``
                        (float, Wh for electric or ft³ for gas). The list may be
                        unsorted; it is sorted by start_time internally.
        metadata:       Statistic metadata for this account/register: whether
                        a cost series exists and which account type this is.
        forecast:       Current billing-cycle forecast, the anchor for
                        billing-cycle estimation. Without it, tiered plans
                        never reset cycle-to-date usage.
        start_date:     The earliest date of the fetch window. Used as the
                        ``earliest`` bound when estimating billing cycles.
        cost_mode:      One of the ``COST_MODE_*`` constants.
        fixed_rate:     $/kWh rate for COST_MODE_FIXED. Ignored otherwise.
        rate_plan:      Library :class:`~dominionsc.RatePlan`, or ``None``.
        cost_start_date: When set, cost rows are only produced for intervals on
                        or after this date. ``None`` means no restriction.
        existing_hours: Hour starts already present in the HA recorder. They
                        are left out of the output to avoid duplicate inserts.
                        ``None`` means none are known (backfill path).

    Returns:
        A 2-tuple ``(hourly_consumption, hourly_cost)``, both keyed by
        hour-start datetime with float values.

    """
    calculator: IntervalCostCalculator | None = None
    if metadata.cost_id:
        cycles: tuple[BillingCycle, ...] = ()
        if rate_plan is not None and forecast is not None:
            cycles = estimate_billing_cycles(forecast, earliest=start_date, latest=date.today())
            _LOGGER.debug(
                "Estimated %d billing cycles from %s to %s for tier tracking",
                len(cycles),
                cycles[0].start,
                cycles[-1].end,
            )
        calculator = IntervalCostCalculator(cost_mode, fixed_rate, rate_plan, meter_unit_for(metadata.account), cycles)

    hourly_consumption: dict[datetime, float] = {}
    hourly_cost: dict[datetime, float] = {}

    # Chronological order is required by the pricer's cycle-to-date tracking.
    for usage_read in sorted(usage_reads, key=lambda i: i.start_time):
        when: datetime = usage_read.start_time
        consumption: float = usage_read.consumption
        # Truncate the sub-hour timestamp to the hour boundary for bucketing.
        hour_start = when.replace(minute=0, second=0, microsecond=0)

        # Already recorded: don't re-emit, but still count toward the cycle.
        if existing_hours and hour_start in existing_hours:
            if calculator is not None:
                calculator.observe(when, consumption)
            continue

        hourly_consumption[hour_start] = hourly_consumption.get(hour_start, 0.0) + consumption

        if calculator is None:
            continue
        # Consumption backfilled further than cost: count, don't price.
        if cost_start_date is not None and when.date() < cost_start_date:
            calculator.observe(when, consumption)
            continue
        hourly_cost[hour_start] = hourly_cost.get(hour_start, 0.0) + calculator.price(when, consumption)

    return hourly_consumption, hourly_cost
