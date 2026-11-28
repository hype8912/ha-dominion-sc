"""
Cost-configuration and interval-pricing helpers.

All tariff knowledge (tariff periods, seasons, tiers, time-of-use windows,
unit conversion and billing-cycle resets) lives in the ``dominion-sc-power``
library. This module only maps the integration's options onto it:

- :func:`_resolve_cost_config` / :func:`_resolve_gas_cost_config` unpack the
  config entry's options into typed values with safe defaults.
- :class:`IntervalCostCalculator` prices a chronological stream of meter reads
  under one cost mode: nothing for ``COST_MODE_NONE``, the user's $/kWh for
  ``COST_MODE_FIXED``, and :class:`dominionsc.UsagePricer` for a rate plan.

No Home Assistant dependency.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from dominionsc import BillingCycle, MeterUnit, RatePlan, UsagePricer

from .const import (
    CONF_COST_MODE,
    CONF_FIXED_RATE,
    CONF_GAS_COST_MODE,
    COST_MODE_FIXED,
    COST_MODE_NONE,
    COST_MODE_RATE_8,
)
from .rates import GAS_RATE_PLAN_REGISTRY, RATE_PLAN_REGISTRY, default_fixed_rate


def _resolve_cost_config(
    options: Mapping[str, Any],
) -> tuple[str, float, RatePlan | None]:
    """
    Unpack electric cost configuration from an options dict with safe defaults.

    Args:
        options: The config entry's ``options`` dict (``entry.options``).

    Returns:
        A 3-tuple:
        - ``cost_mode`` (str): one of the ``COST_MODE_*`` constants. Defaults
          to ``COST_MODE_RATE_8`` when no mode is stored (first-run behavior
          before the user has gone through the options flow).
        - ``fixed_rate`` (float): the user-supplied $/kWh rate. Defaults to
          :func:`~.rates.default_fixed_rate`. Only relevant when ``cost_mode``
          is ``COST_MODE_FIXED``.
        - ``rate_plan`` (:class:`dominionsc.RatePlan` | ``None``): the library
          rate plan, or ``None`` for ``COST_MODE_NONE``, ``COST_MODE_FIXED``
          and unknown keys (which then price at 0.0).

    """
    cost_mode = options.get(CONF_COST_MODE, COST_MODE_RATE_8)
    fixed_rate: float = options[CONF_FIXED_RATE] if CONF_FIXED_RATE in options else default_fixed_rate()
    rate_plan: RatePlan | None = RATE_PLAN_REGISTRY.get(cost_mode)
    return cost_mode, fixed_rate, rate_plan


def _resolve_gas_cost_config(
    options: Mapping[str, Any],
) -> tuple[str, RatePlan | None]:
    """
    Unpack gas cost configuration from an options dict with safe defaults.

    Args:
        options: The config entry's ``options`` dict (``entry.options``).

    Returns:
        A 2-tuple:
        - ``gas_cost_mode`` (str): one of ``COST_MODE_NONE`` or a gas plan key.
          Defaults to ``COST_MODE_NONE`` (no gas cost calculation).
        - ``gas_rate_plan`` (:class:`dominionsc.RatePlan` | ``None``): the
          library rate plan, or ``None`` for ``COST_MODE_NONE`` or an unknown key.

    """
    gas_cost_mode: Any = options.get(CONF_GAS_COST_MODE, COST_MODE_NONE)
    gas_rate_plan: RatePlan | None = GAS_RATE_PLAN_REGISTRY.get(gas_cost_mode)
    return gas_cost_mode, gas_rate_plan


def meter_unit_for(account: str) -> MeterUnit:
    """
    Return the unit the integration stores *account*'s consumption in.

    Electric statistics are in Wh and gas statistics in ft³. Rows re-read from
    the recorder carry no unit of their own, so the account type decides it.
    """
    return MeterUnit.CUBIC_FOOT if account == "GAS" else MeterUnit.WATT_HOUR


class IntervalCostCalculator:
    """
    Price a chronological stream of meter reads under one cost mode.

    Reads must be passed in time order, through either :meth:`observe` (count
    toward cycle-to-date usage without pricing, e.g. hours already recorded)
    or :meth:`price`. Billing-cycle tier resets, tariff-period selection and
    unit conversion are handled by :class:`dominionsc.UsagePricer`.
    """

    __slots__ = ("_fixed_rate_per_wh", "_pricer", "_unit")

    def __init__(
        self,
        cost_mode: str,
        fixed_rate: float,
        rate_plan: RatePlan | None,
        unit: MeterUnit,
        cycles: Sequence[BillingCycle] = (),
    ) -> None:
        """
        Create a calculator for one account's reads.

        Args:
            cost_mode:  The ``COST_MODE_*`` key selected in the options flow.
            fixed_rate: User-entered $/kWh, used only for ``COST_MODE_FIXED``.
            rate_plan:  Library plan for *cost_mode*, or ``None`` (none/fixed or
                        an unknown key, which prices at 0.0).
            unit:       Unit the quantities are in (see :func:`meter_unit_for`).
            cycles:     Billing cycles that reset cycle-to-date usage; only
                        tiered plans use them.

        """
        self._unit = unit
        self._fixed_rate_per_wh: float | None = fixed_rate / 1000 if cost_mode == COST_MODE_FIXED else None
        self._pricer: UsagePricer | None = (
            UsagePricer(rate_plan, cycles)
            if rate_plan is not None and cost_mode not in (COST_MODE_NONE, COST_MODE_FIXED)
            else None
        )

    def observe(self, when: datetime, quantity: float) -> None:
        """Count *quantity* toward cycle-to-date usage without pricing it."""
        if self._pricer is not None:
            self._pricer.observe(when, quantity, self._unit)

    def price(self, when: datetime, quantity: float) -> float:
        """
        Return the cost in dollars of *quantity* starting at *when*.

        Returns 0.0 for ``COST_MODE_NONE``, an unknown plan, or a moment the
        library cannot price (e.g. before the plan's earliest tariff period).
        """
        if self._fixed_rate_per_wh is not None:
            return quantity * self._fixed_rate_per_wh
        if self._pricer is None:
            return 0.0
        cost = self._pricer.price(when, quantity, self._unit)
        return 0.0 if cost is None else float(cost.amount)
