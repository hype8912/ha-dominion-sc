"""Full coordinator data snapshot."""

from dataclasses import dataclass
from datetime import datetime

from dominionsc import Forecast

from .account_data import DominionSCAccountData


@dataclass
class DominionSCData:
    """
    Full coordinator data snapshot, refreshed on every poll cycle.

    This is the object returned by
    :meth:`~.coordinator.DominionSCCoordinator._async_update_data` and stored
    in ``coordinator.data``. Sensor entities receive a reference to this via
    the ``CoordinatorEntity`` base class and read the fields they need.

    Attributes:
        accounts:               Mapping of account type → per-account data.
                                Keys are strings like ``"ELECTRIC"``, ``"GAS"``.
        forecast:               Current billing-cycle forecast from the Dominion
                                API (cost to date, projected cost, cycle dates).
                                ``None`` when the API call fails or the account
                                does not have forecast data.
        service_addr_account_no: The service-address / account number string from
                                the API. Used as the display name for the device
                                and to build stable statistic IDs.
        last_updated:           UTC timestamp of when this data was fetched.
                                Exposed as the ``last_updated`` diagnostic sensor.
        gas_cost_to_date:       Gas cost this billing cycle (USD), or ``None``.
        electric_cycle_kwh:     kWh of electric usage recorded in statistics since
                                the current billing cycle started, or ``None`` when
                                unavailable. Exposed as the cycle-usage sensor and
                                selects the tier for tiered plans; lags the meter
                                by the API's data delay.
        gas_cycle_usage:        Gas usage (ft³) recorded in statistics since the
                                current billing cycle started, or ``None``.

    """

    accounts: dict[str, DominionSCAccountData]
    forecast: Forecast | None
    service_addr_account_no: str
    last_updated: datetime
    gas_cost_to_date: float | None = None
    electric_cycle_kwh: float | None = None
    gas_cycle_usage: float | None = None
