"""Builders for test data shared across the coordinator test modules.

Plain functions rather than fixtures, so they can be called with arguments
inside a test. Fixtures live in conftest.py; this follows the same
convention as _fake_recorder.py.
"""

from datetime import date
from string import Template

from dominionsc import Forecast

from custom_components.dominionsc.coordinator import DominionSCStatisticMetadata


def make_forecast(start_date: date, end_date: date | None = None) -> Forecast:
    """Build a real Forecast; only the billing-cycle dates matter to these tests."""
    return Forecast(
        start_date=start_date,
        end_date=end_date or start_date,
        current_date=date.today(),
        cost_to_date=0.0,
        forecasted_cost=0.0,
        typical_cost=0.0,
    )


def metadata(account: str = "ELECTRIC", cost_id: str | None = "cost") -> DominionSCStatisticMetadata:
    """Build statistic metadata with a trivial name template."""
    return DominionSCStatisticMetadata(account, "consumption", cost_id, Template("$stat_type"), "energy", "Wh")
